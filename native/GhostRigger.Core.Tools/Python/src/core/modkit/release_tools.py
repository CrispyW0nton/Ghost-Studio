"""Read-only mod-folder checks and source-preserving release actions."""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image
from pykotor.extract.capsule import Capsule
from pykotor.resource.formats.gff import GFFFieldType, read_gff
from pykotor.resource.formats.mdl import read_mdl
from pykotor.resource.formats.ncs import read_ncs
from pykotor.resource.formats.tpc import read_tpc
from pykotor.resource.type import ResourceType

from src.core.scripting.data_authoring import TalkTableDocument, TwoDADocument

from .project_store import CheckpointStore, Project, output_path, project_files


ARCHIVES = {".mod", ".rim", ".erf"}
# Loose project documents, installers and save archives are not mod resources.
_EXCLUDED = {"ini", "txt", "log", "sav", "bic", "key", "bif", "hak", "exe", "dll", "zip"}

def game_resource(kind: ResourceType) -> bool:
    return kind.is_valid() and kind.extension not in _EXCLUDED and (
        kind.is_gff() or kind.extension in {"tpc", "mp3"} or
        any(engine.value == "odyssey" for engine in kind.supported_engines)
    )


RESREF = re.compile(r"[A-Za-z0-9_+!-]{1,16}\Z")


@dataclass(frozen=True)
class Finding:
    severity: str
    file: str
    message: str
    fix: str = ""


@dataclass(frozen=True)
class Resource:
    name: str
    kind: ResourceType
    path: Path
    location: str
    member: Any = None

    @property
    def key(self) -> tuple[str, str]:
        return self.name.casefold(), self.kind.extension.casefold()

    @property
    def filename(self) -> str:
        return f"{self.name}.{self.kind.extension}"

    @property
    def size(self) -> int:
        return self.member.size() if self.member is not None else self.path.stat().st_size

    def data(self) -> bytes:
        return self.member.data() if self.member is not None else self.path.read_bytes()


def archive_resources(path: Path, location: str = "") -> list[Resource]:
    return [Resource(member.resname(), member.restype(), path,
                     f"{location or path.name}/{member.filename()}", member)
            for member in Capsule(path)]


def inventory(source: Path) -> tuple[list[Resource], list[Finding]]:
    """Index loose game resources and members of supported archives, not unrelated documents."""
    files = project_files(source) if source.is_dir() else [source]
    resources, findings = [], []
    for path in files:
        relative = path.relative_to(source).as_posix() if source.is_dir() else path.name
        kind = ResourceType.from_extension(path.suffix.lstrip(".").lower())
        if path.suffix.lower() in ARCHIVES:
            try:
                resources.extend(archive_resources(path, relative))
            except Exception as exc:
                findings.append(Finding("Error", relative, f"Cannot open archive: {exc}", "Rebuild the archive."))
        elif game_resource(kind):
            resources.append(Resource(path.stem, kind, path, relative))
    return resources, findings


def install_for(manager: Any, game: str) -> Any:
    return (manager.get_k1() if game == "K1" else manager.get_k2()) if manager else None


def retail(install: Any, resource: Resource) -> bytes | None:
    """Unshadowed KEY/BIF baseline, never an arbitrary installed Override."""
    return install.get_bif(resource.name, resource.kind.type_id) if install else None


def game_modules(install: Any) -> tuple[dict[tuple[str, str], list[Resource]], list[Finding]]:
    index: dict[tuple[str, str], list[Resource]] = defaultdict(list)
    findings = []
    directory = Path(install.game_dir)
    modules = next((p for p in directory.iterdir() if p.name.casefold() == "modules" and p.is_dir()), None)
    if modules:
        for path in sorted(modules.iterdir()):
            if path.suffix.lower() in ARCHIVES:
                try:
                    for resource in archive_resources(path):
                        index[resource.key].append(resource)
                except Exception as exc:
                    findings.append(Finding("Warning", path.name, f"Installed archive not indexed: {exc}",
                                            "Inspect this archive separately."))
    return index, findings


def gff_fields(struct: Any, prefix: str = ""):
    """Yield full patcher-style field paths, including list indices."""
    for label, kind, value in struct:
        name = prefix + label
        yield name, kind, value
        if kind == GFFFieldType.Struct:
            yield from gff_fields(value, name + "\\")
        elif kind == GFFFieldType.List:
            for index, item in enumerate(value):
                yield from gff_fields(item, f"{name}\\{index}\\")


def model_for(resource: Resource, resources: list[Resource], install: Any = None) -> Any:
    mdx = next((r for r in resources if r.key == (resource.key[0], "mdx") and
                (r.path == resource.path if resource.member is not None else
                 r.member is None and r.path.parent == resource.path.parent)), None)
    companion = mdx.data() if mdx else (install.get(resource.name, ResourceType.MDX.type_id) if install else None)
    return read_mdl(resource.data(), source_ext=companion, size_ext=len(companion or b""))


def _reference_type(path: str, extension: str) -> tuple[str, ...]:
    label = path.rsplit("\\", 1)[-1].casefold()
    if label == "conversation":
        return ("dlg",)
    if label.startswith(("script", "on")) or label in {"active", "active2", "conditional", "conditional2"}:
        return ("ncs",)
    if label == "templateresref":
        list_types = {"creature": "utc", "placeable": "utp", "door": "utd", "item": "uti",
                      "trigger": "utt", "waypoint": "utw", "encounter": "ute", "sound": "uts", "store": "utm"}
        for scope, kind in list_types.items():
            if scope in path.casefold():
                return (kind,)
        # Blueprint TemplateResRef is often its own name.
        return (extension,) if extension in list_types.values() else tuple(list_types.values())
    if "texture" in label or label in {"bitmap", "lightmap", "icon"}:
        return ("tpc", "tga")
    return ()


def validate(resources: list[Resource], install: Any, modules: dict | None = None, override: dict | None = None) -> list[Finding]:
    findings = []
    modules = modules or {}
    override = override or {}
    loose_keys = {r.key for r in resources if r.member is None}
    scoped_keys: dict[Path, set] = defaultdict(set)
    for r in resources:
        if r.member is not None:
            scoped_keys[r.path].add(r.key)
    seen: set[tuple[str, str, str]] = set()

    def exists(r: Resource, name: str, types: tuple[str, ...]) -> bool:
        own = loose_keys | scoped_keys.get(r.path, set())
        return any((name.casefold(), ext) in own or (name.casefold(), ext) in modules or
                   (name.casefold(), ext) in override or
                   (install is not None and install.has(name, ResourceType.from_extension(ext).type_id))
                   for ext in types)

    def reference(r: Resource, field: str, name: str, types: tuple[str, ...]) -> None:
        if not name or name.casefold() in {"null", "****"}:
            return
        if not RESREF.fullmatch(name):
            findings.append(Finding("Error", r.location, f"{field}: illegal ResRef {name!r}",
                                    "Use at most 16 ASCII letters, digits, underscores or legacy punctuation."))
        elif types and not exists(r, name, types):
            findings.append(Finding("Error" if install else "Warning", r.location,
                                    f"{field}: unresolved {name} ({'/'.join(types)})",
                                    "Include the dependency or verify it in the intended game's resources."))

    for r in resources:
        ext = r.key[1]
        if not RESREF.fullmatch(r.name):
            findings.append(Finding("Error", r.location, "Invalid resource name (maximum 16 legal ASCII characters).",
                                    "Rename the resource and update all references."))
        scope = str(r.path) if r.member is not None else "Override"
        identity = (*r.key, scope)
        if identity in seen:
            findings.append(Finding("Error", r.location, "Duplicate resource identity in the same destination.",
                                    "Keep only the intended version."))
        seen.add(identity)
        try:
            if r.kind.is_gff():
                for field, kind, value in gff_fields(read_gff(r.data()).root):
                    if kind == GFFFieldType.ResRef:
                        reference(r, field, str(value), _reference_type(field, ext))
            elif ext == "2da":
                doc = TwoDADocument.load(r.data())
                for issue in doc.validate():
                    findings.append(Finding("Error" if issue.severity in {"blocking", "error"} else "Warning",
                                            r.location, str(issue.message), "Correct the table."))
            elif ext == "tlk":
                TalkTableDocument.load(r.data())
            elif ext == "ncs":
                read_ncs(r.data())
            elif ext == "nss":
                if (r.key[0], "ncs") not in (loose_keys | scoped_keys.get(r.path, set())):
                    findings.append(Finding("Warning", r.location, "No compiled NCS accompanies this source.",
                                            "Compile the script for the target game."))
            elif ext == "tpc":
                read_tpc(r.data())
            elif ext == "mdl":
                model = model_for(r, resources, install)
                for name in sorted(set(model.all_textures()) | set(model.all_lightmaps())):
                    reference(r, "MDL texture", name, ("tpc", "tga"))
        except Exception as exc:
            findings.append(Finding("Error", r.location, f"Cannot open {ext.upper()}: {exc}",
                                    "Re-export or repair this resource before packaging."))
    if not resources:
        findings.append(Finding("Warning", "Project", "No recognized KOTOR resources found.", "Select a mod folder."))
    if install is None:
        findings.append(Finding("Warning", "Game", "Game reference checks are incomplete.",
                                "Configure the target installation."))
    return findings


def game_override(install: Any, game: str) -> dict[tuple[str, str], list[Resource]]:
    override = next((p for p in Path(install.game_dir).iterdir()
                     if p.name.casefold() == "override" and p.is_dir()), None)
    stock: dict[tuple[str, str], list[Resource]] = defaultdict(list)
    if override:
        paths = override.rglob("*") if game == "K2" else override.iterdir()
        for path in paths:
            if path.is_file() and not path.is_symlink():
                kind = ResourceType.from_extension(path.suffix.lower().lstrip("."))
                if game_resource(kind):
                    r = Resource(path.stem, kind, path, "Override/" + path.relative_to(override).as_posix())
                    stock[r.key].append(r)
    return stock


def conflicts(resources: list[Resource], install: Any, game: str, modules: dict | None = None, override: dict | None = None) -> list[Finding]:
    if install is None:
        return [Finding("Warning", "Game", "Installed conflicts not checked.", "Configure the target installation.")]
    if modules is None:
        modules, findings = game_modules(install)
    else:
        findings = []
    stock = game_override(install, game) if override is None else override
    if game == "K2":
        for matches in stock.values():
            if len(matches) > 1:
                findings.append(Finding("Warning", matches[0].location,
                                        "Duplicate K2 Override name: " + ", ".join(r.location for r in matches),
                                        "Review subfolder precedence; keep a single intended resource."))
    for r in resources:
        matches = stock.get(r.key, []) + modules.get(r.key, [])
        if not matches:
            continue
        data = r.data()
        digest = hashlib.sha256(data).digest()
        for other in matches:
            try:
                old = other.data()
                same = hashlib.sha256(old).digest() == digest
                findings.append(Finding("Info" if same else "Warning", r.location,
                    f"{'Identical' if same else 'Different'} resource in {other.location}",
                    "No byte conflict." if same else "Review the installed change and merge instead of overwriting."))
                if not same and r.key[1] == "2da":
                    a, b = TwoDADocument.load(old), TwoDADocument.load(data)
                    old_rows = {label: i for i, label in enumerate(a.labels)}
                    new_rows = {label: i for i, label in enumerate(b.labels)}
                    headers = set(a.headers) & set(b.headers)
                    collisions = [label for label, i in new_rows.items() if label in old_rows and
                                  any(a.cell(old_rows[label], h) != b.cell(i, h) for h in headers)]
                    collisions.extend(f"index {i} ({a.labels[i]} / {b.labels[i]})"
                                      for i in range(min(a.row_count, b.row_count))
                                      if a.labels[i] != b.labels[i])
                    if collisions:
                        findings.append(Finding("Warning", r.location,
                            f"{len(collisions)} differing shared 2DA rows in {other.location}: {', '.join(collisions[:12])}",
                            "Compare changed cells and use an additive patch."))
            except Exception as exc:
                findings.append(Finding("Warning", r.location, f"Could not compare {other.location}: {exc}",
                                        "Inspect the installed resource manually."))
    return findings


def texture_details(resource: Resource, data: bytes | None = None) -> tuple[int, int, int, bool, str, int]:
    """Width, height, mip count, alpha channel, embedded TXI, estimated GPU bytes."""
    data = resource.data() if data is None else data
    if resource.key[1] == "tpc":
        tpc = read_tpc(data)
        width, height = tpc.dimensions()
        levels = len(tpc.layers[0].mipmaps)
        alpha = tpc.format().name in {"RGBA", "BGRA", "DXT3", "DXT5"}
        estimate = sum(len(m.data) for layer in tpc.layers for m in layer.mipmaps)
        return width, height, levels, alpha, str(tpc.txi), estimate
    with Image.open(io.BytesIO(data)) as image:
        width, height = image.size
        image.load()
        return width, height, 1, "A" in image.getbands(), "", width * height * 4


def texture_health(resources: list[Resource], install: Any = None) -> list[Finding]:
    findings = []
    texture_names = {r.key[0] for r in resources if r.key[1] in {"tpc", "tga"}}
    hashes = {}
    txis = {(r.key[0], r.path if r.member else r.path.parent): r for r in resources if r.key[1] == "txi"}
    for r in resources:
        if r.key[1] not in {"tga", "tpc"}:
            continue
        try:
            data = r.data()
            width, height, mips, alpha, txi, _ = texture_details(r, data)
            sidecar = txis.get((r.key[0], r.path if r.member else r.path.parent))
            if sidecar:
                txi = sidecar.data().decode("ascii", errors="replace")
            if any(n <= 0 or n & (n - 1) for n in (width, height)):
                findings.append(Finding("Warning", r.location, f"Non-power-of-two texture: {width} × {height}",
                                        "Resize to power-of-two dimensions before compressing."))
            if max(width, height) > 2048:
                findings.append(Finding("Warning", r.location, f"Oversize texture: {width} × {height}",
                                        "Consider 2048 or smaller if visual quality permits."))
            if mips < max(width, height).bit_length() and not re.search(r"(?im)^mipmap\s+0\b", txi):
                findings.append(Finding("Warning", r.location, f"Only {mips} mip level(s).",
                                        "Generate a full mip chain for world textures."))
            if re.search(r"(?im)^\s*(?:envmaptexture|bumpmaptexture|alphatest)\s+", txi) and not alpha:
                findings.append(Finding("Warning", r.location, "TXI material settings may require a missing alpha channel.",
                                        "Check the masking or reflection intent and supply alpha if needed."))
            if "\ufffd" in txi or "\x00" in txi:
                findings.append(Finding("Warning", r.location, "TXI contains invalid text characters.", "Save TXI as plain ASCII."))
            for line in txi.splitlines():
                parts = line.split()
                if parts and parts[0].casefold() in {"envmaptexture", "bumpmaptexture", "blending", "mipmap"}:
                    directive = parts[0].casefold()
                    if len(parts) != 2:
                        findings.append(Finding("Warning", r.location, f"Incomplete TXI directive: {line}", "Correct the TXI directive."))
                    elif directive in {"envmaptexture", "bumpmaptexture"}:
                        name = parts[1].casefold()
                        if not RESREF.fullmatch(name):
                            findings.append(Finding("Warning", r.location, f"Illegal TXI texture reference: {parts[1]}", "Correct the referenced texture name."))
                        elif install and name not in texture_names and not any(
                            install.has(name, kind.type_id) for kind in (ResourceType.TPC, ResourceType.TGA)
                        ):
                            findings.append(Finding("Warning", r.location, f"TXI texture not found: {parts[1]}",
                                                    "Include the referenced environment or normal map."))
            digest = hashlib.sha256(data).digest()
            if digest in hashes:
                findings.append(Finding("Info", r.location, f"Identical texture bytes: {hashes[digest]}",
                                        "Reuse one texture if these names do not need separate identities."))
            else:
                hashes[digest] = r.location
        except Exception as exc:
            findings.append(Finding("Error", r.location, f"Texture could not be read: {exc}", "Repair the texture."))
    return findings


def compatibility(resources: list[Resource], install: Any, other: Any, game: str) -> list[Finding]:
    from pykotor.common.scriptdefs import KOTOR_FUNCTIONS, TSL_FUNCTIONS
    from pykotor.resource.formats.ncs.ncs_data import NCSInstructionType

    source, target = (KOTOR_FUNCTIONS, TSL_FUNCTIONS) if game == "K1" else (TSL_FUNCTIONS, KOTOR_FUNCTIONS)
    source_names = {f.name for f in source}
    target_names = {f.name for f in target}
    missing = source_names - target_names
    findings = []
    checked_types = set()
    if other is None:
        findings.append(Finding("Warning", "Game", "Cross-game resource and 2DA checks are incomplete.",
                                "Configure both game installations."))
    for r in resources:
        ext = r.key[1]
        try:
            if other and ext not in checked_types:
                checked_types.add(ext)
                # dialog.tlk lives outside the indexed KEY/Override resources.
                present = (Path(other.game_dir) / "dialog.tlk").is_file() if ext == "tlk" else bool(other.list_resrefs(r.kind.type_id))
                if not present:
                    findings.append(Finding("Warning", r.location, f"No stock {ext.upper()} resources in the other game's index.",
                                            "Verify this resource type is supported in the other game."))
            if ext == "2da" and other:
                baseline = retail(other, r)
                if baseline is not None:
                    a = TwoDADocument.load(r.data())
                    b = TwoDADocument.load(baseline)
                    absent = sorted(set(a.headers) - set(b.headers))
                    if absent:
                        findings.append(Finding("Warning", r.location, "Other game lacks columns: " + ", ".join(absent),
                                                "Adapt the table to that game's schema."))
            elif ext == "nss":
                content = re.sub(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"', "", r.data().decode("latin-1"), flags=re.S)
                used = missing.intersection(re.findall(r"\b([A-Za-z_]\w*)\s*\(", content))
                if used:
                    findings.append(Finding("Warning", r.location, "Other game lacks functions: " + ", ".join(sorted(used)),
                                            "Replace the unavailable functions before recompiling."))
            elif ext == "ncs":
                ids = {int(ins.args[0]) for ins in read_ncs(r.data()).instructions
                       if ins.ins_type == NCSInstructionType.ACTION and ins.args}
                names = []
                for i in sorted(ids):
                    if not 0 <= i < len(source):
                        names.append(f"invalid action {i}")
                    elif i >= len(target) or source[i].name != target[i].name:
                        names.append(source[i].name)
                if names:
                    findings.append(Finding("Warning", r.location, "Incompatible action indices: " + ", ".join(names),
                                            "Port and compile the source for the other game."))
        except Exception as exc:
            findings.append(Finding("Warning", r.location, f"Compatibility not checked: {exc}", "Repair or inspect this resource."))
    return findings


def checkpoint_changes(store: CheckpointStore) -> list[Finding]:
    differences = store.diff()
    if differences is None:
        return [Finding("Info", "Checkpoint", "No checkpoint to compare against.", "Create a checkpoint to track changes.")]
    return [Finding("Info", name, status, "Review the change before releasing.") for name, status in differences]


def run_checks(project: Project, manager: Any, store: CheckpointStore) -> dict[str, list[Finding]]:
    from .module_audit import module_budget

    resources, errors = inventory(project.folder)
    install = install_for(manager, project.game)
    modules, module_errors = game_modules(install) if install else ({}, [])
    override = game_override(install, project.game) if install else {}
    reports = {
        "Validate": errors + validate(resources, install, modules, override),
        "Conflicts": module_errors + conflicts(resources, install, project.game, modules, override),
        "Module size budget": module_budget(resources, install),
        "Texture health": texture_health(resources, install),
        "K1 / K2 compatibility": compatibility(resources, install, install_for(manager, "K1" if project.game == "K2" else "K2"), project.game),
        "What changed": checkpoint_changes(store),
    }
    health = [Finding(f.severity, f.file, f"{check}: {f.message}", f.fix)
              for check, findings in reports.items() for f in findings if f.severity in {"Error", "Warning"}]
    errors = sum(f.severity == "Error" for f in health)
    warnings = sum(f.severity == "Warning" for f in health)
    score = max(0, 100 - 10 * errors - 3 * warnings)
    reports["Health dashboard"] = [Finding("Info", "Score", f"Health score: {score}/100.", 
                                          "Each error costs 10 points; each warning costs 3. Includes automated checks."),
                                   Finding("Info", "Project", f"{len(resources)} resources indexed.",
                                           "Choose Compare to run the optional archive comparison."), *health]
    return reports


def _external_output(root: Path, destination: Path, games: tuple[Path, ...]) -> Path:
    path = output_path(destination, games)
    if path.is_relative_to(root.resolve()):
        raise ValueError("Choose an output outside the source project folder.")
    return path


def backup_project(root: Path, destination: Path, games: tuple[Path, ...] = ()) -> Path:
    destination = _external_output(root, destination, games)
    paths = project_files(root)
    with zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in paths:
            archive.write(path, path.relative_to(root).as_posix())
    return destination


def readme_text(project: Project) -> str:
    return (f"{project.title}\n{'=' * len(project.title)}\n"
            f"Version: {project.version or 'Unspecified'}\nAuthor: {project.author or 'Unspecified'}\n"
            f"Target: {project.game}\n\n{project.description or 'No description supplied.'}\n\n"
            "Installation: back up your game, then follow the included patch instructions.\n"
            "Review compatibility with other mods before changing installed resources.\n")


def write_readme(project: Project, destination: Path, games: tuple[Path, ...] = ()) -> Path:
    path = output_path(destination, games)
    with path.open("x", encoding="utf-8") as stream:
        stream.write(readme_text(project))
    return path


def compress_textures(root: Path, destination: Path, games: tuple[Path, ...] = ()) -> str:
    from src.core.graphics.tpc_dxt_writer import encode_tpc_dxt

    destination = _external_output(root, destination, games)
    paths = [p for p in project_files(root) if p.suffix.casefold() == ".tga"]
    if not paths:
        raise ValueError("No loose TGA files to compress.")
    destination.mkdir()
    failures = []
    count = 0
    for path in paths:
        try:
            target = (destination / path.relative_to(root)).with_suffix(".tpc")
            txi = path.with_suffix(".txi")
            with Image.open(path) as image:
                image.load()
                out = encode_tpc_dxt(image, alpha="A" in image.getbands(),
                                     txi=txi.read_bytes() if txi.is_file() else b"")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(out)
            count += 1
        except Exception as exc:
            failures.append(f"{path.name}: {exc}")
    if failures:
        raise ValueError(f"Wrote {count} new TPCs; {len(failures)} failed: " + "; ".join(failures[:5]))
    return f"Wrote {count} compressed TPCs to {destination}"
