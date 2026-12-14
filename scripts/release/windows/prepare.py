"""Assemble a clean offline Windows distribution from a staged 6.1.1 build.

Run with Python 3.13 on Windows. Never edit the input tree or a user's installation.
"""
import argparse
import csv
from email.parser import BytesParser
from email.policy import default
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil

HERE = Path(__file__).resolve().parent
SITE = 'python/Lib/site-packages/'
MODULES = frozenset('Core Concurrent Gui Widgets OpenGL OpenGLWidgets Network PrintSupport '
                    'Multimedia MultimediaWidgets Svg SvgWidgets Test Xml Sql'.split())
PLUGINS = {
    'platforms': {'qwindows', 'qoffscreen', 'qminimal'},
    'styles': {'qmodernwindowsstyle'}, 'iconengines': {'qsvgicon'},
    'imageformats': {'qgif', 'qico', 'qjpeg', 'qsvg', 'qtga', 'qtiff', 'qwbmp', 'qwebp'},
    'multimedia': {'windowsmediaplugin', 'ffmpegmediaplugin'},
    'networkinformation': {'qnetworklistmanager'}, 'tls': {'qschannelbackend', 'qcertonlybackend'},
}
QT_RUNTIME = {'pyside6.abi3.dll', 'opengl32sw.dll', 'avcodec-61.dll', 'avformat-61.dll',
              'avutil-59.dll', 'swresample-5.dll', 'swscale-8.dll'}
QT_RUNTIME.update('Qt6' + m + '.dll' for m in MODULES)
QT_RUNTIME.update('Qt' + m + '.pyd' for m in MODULES)
QT_RUNTIME.update('plugins/' + folder + '/' + name + '.dll'
                  for folder, names in PLUGINS.items() for name in names)
FORBIDDEN = {'.otf', '.fbx', '.pdb', '.pyc', '.blend', '.blend1', '.log', '.dmp'}
RUNTIME_CRT = re.compile(r'(?:vcruntime|msvcp|concrt|vcomp|vccorlib|vcamp)140(?:_\w+)?\.dll', re.I)


def include(rel):
    path = Path(rel)
    if path.suffix.lower() in FORBIDDEN or '__pycache__' in path.parts:
        return False
    if rel in {'README-FIRST.txt', 'GhostRiggerPythonPayload/settings.json'}:
        return False
    if any(name.lower() in ('logs', '.git', '.env', 'tests', 'examples') for name in path.parts):
        return False
    if rel.startswith(SITE + 'PySide6/'):
        name = rel.removeprefix(SITE + 'PySide6/')
        return (name in QT_RUNTIME or bool(RUNTIME_CRT.fullmatch(name))
                or name in {'__init__.py', '_config.py', '_git_pyside_version.py'}
                or name.startswith('support/') and name.endswith('.py'))
    if rel.startswith(SITE):
        sub = rel.removeprefix(SITE)
        if sub.startswith(('pythonwin/', 'isapi/', 'OpenGL/DLLS/', 'OpenGL/DLLs/')):
            return False
        if sub.lower().endswith(('/humor-sans.ttf', '/pythonservice.exe')):
            return False
    return True


def digest(f):
    h = sha256()
    with f.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def package_index(dest):
    site = dest / SITE
    lock = json.loads((HERE / 'sources.json').read_text('utf8'))
    rows = []
    for folder in sorted(site.glob('*.dist-info')):
        meta = BytesParser(policy=default).parsebytes((folder / 'METADATA').read_bytes(), headersonly=True)
        name, version = str(meta['Name']), str(meta['Version'])
        if name not in lock or lock[name][0] != version:
            raise ValueError(f'Review changed component before packaging: {name} {version}')
        _, url, checksum = lock[name]
        notices = sorted(f.relative_to(dest).as_posix() for f in folder.rglob('*') if f.is_file()
                         and re.search(r'licen[sc]e|notice|copying|copyright', f.name, re.I))
        if name == 'ply':
            notices.append(SITE + 'ply/lex.py')
        if name == 'PyOpenGL':
            notices.append('Licenses/PyOpenGL.txt')
        if name.startswith(('PySide6', 'shiboken6')):
            notices.extend(['Licenses/LGPL-3.0.txt', 'Licenses/GPL-3.0.txt', 'Licenses/Qt-notices.txt'])
        if not notices or not url or any(not (dest / n).is_file() for n in notices):
            raise ValueError(f'License evidence or source missing for {name}')
        label = (meta['License-Expression'] or meta['License']
                 or next((s.split(' :: ')[-1] for s in meta.get_all('Classifier', [])
                          if s.startswith('License ::')), 'See notice'))
        label = str(label).splitlines()[0]
        if len(label)>100 or label.startswith(('Copyright','NOTE:')):
            label = 'See notice'
        rows.append([name, version, label, ' | '.join(notices), url, checksum])
    if len(rows) != len(lock) or set(lock) != {r[0] for r in rows}:
        raise ValueError('Unexpected or missing packages')
    with (dest / 'Dependencies.csv').open('w', encoding='utf-8-sig', newline='') as report:
        writer = csv.writer(report)
        writer.writerow(['Name', 'Version', 'Metadata license (see notices)', 'Installed notices', 'Source', 'Source SHA-256 if published'])
        writer.writerows(rows)
    print(f'Indexed {len(rows)} distributions')


def prepare(stage, dest):
    stage, dest = stage.resolve(), dest.resolve()
    if dest.exists() or dest.is_relative_to(stage):
        raise ValueError('Use a new output directory outside the stage')
    lock = json.loads((HERE / 'runtime-hashes.json').read_text('utf8'))
    for rel, expected in lock.items():
        if digest(stage / rel) != expected:
            raise ValueError('Review changed runtime binary: ' + rel)
    for filename in ('python3.dll', 'python313.dll'):
        if digest(stage / filename) != lock['python/' + filename]:
            raise ValueError('Mismatched host runtime: ' + filename)
    for f in stage.rglob('*'):
        if not f.is_file():
            continue
        rel = f.relative_to(stage).as_posix()
        if not include(rel):
            continue
        if rel.startswith('python/') and f.suffix.lower() in {'.exe','.dll','.pyd'} and rel not in lock:
            raise ValueError('Unreviewed binary: ' + rel)
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(f, dest / rel)
    shutil.copytree(HERE / 'Licenses', dest / 'Licenses')
    for name in ('Inno-Setup-License.txt', 'Start Here.txt', 'SOURCE.txt', 'sources.json'):
        shutil.copyfile(HERE / name, dest / name)
    for name in ('NOTICE','LICENSE'):
        shutil.copyfile(HERE.parents[2] / name, dest / name)
    brand = dest / 'GhostRiggerPythonPayload/assets/icons/icon_256x256.png'
    brand.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(HERE / 'small.png', brand)
    package_index(dest)
    for name in ('GhostStudio.exe','python/python.exe','python313.dll',SITE+'PySide6/QtWidgets.pyd',
                 SITE+'PySide6/plugins/platforms/qwindows.dll', SITE+'PySide6/plugins/multimedia/ffmpegmediaplugin.dll',
                 SITE+'pykotor/__init__.py', 'Licenses/GPL-3.0.txt','Licenses/LGPL-3.0.txt',
                 'mcp/scripts/mcp/start_kotormcp_stdio.py'):
        if not (dest/name).is_file():
            raise ValueError('Missing ' + name)
    all_files = sorted(f for f in dest.rglob('*') if f.is_file())
    with (dest/'SHA256SUMS.txt').open('w',encoding='utf8',newline='\n') as out:
        for f in all_files:
            out.write(digest(f) + '  ' + f.relative_to(dest).as_posix() + '\n')
    print(f'Prepared {len(all_files)} files plus manifest')


def verify(dest):
    """Require an exact, complete staged tree before archiving."""
    manifest = dest / 'SHA256SUMS.txt'
    entries = {}
    for line in manifest.read_text('utf8').splitlines():
        checksum, name = line.split('  ', 1)
        if name in entries:
            raise ValueError('Duplicate manifest entry: ' + name)
        entries[name] = checksum
    actual = {f.relative_to(dest).as_posix() for f in dest.rglob('*') if f.is_file() and f != manifest}
    if not actual or actual != entries.keys():
        raise ValueError('File set differs from the manifest')
    for name in sorted(actual):
        if not include(name) or digest(dest / name) != entries[name]:
            raise ValueError('Excluded or altered file: ' + name)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', type=Path)
    parser.add_argument('dest', type=Path)
    args = parser.parse_args()
    prepare(args.stage, args.dest)
    verify(args.dest)
