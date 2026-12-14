"""Run with python -B scripts/release/windows/test_prepare.py."""
from pathlib import Path
import json
import tempfile
import unittest

if __package__:
    from . import prepare
else:
    import prepare


class PackagingTests(unittest.TestCase):
    def test_modules(self):
        for name in ("Qt6Widgets.dll", "QtCore.pyd", "plugins/platforms/qwindows.dll"):
            self.assertTrue(prepare.include(prepare.SITE + "PySide6/" + name))
        for name in ("Qt6Charts.dll", "Qt6Graphs.dll", "Qt6WebEngineCore.dll",
                     "QtCharts.pyd", "plugins/platforms/unreviewed.dll"):
            self.assertFalse(prepare.include(prepare.SITE + "PySide6/" + name))

    def test_personal_files_and_optional_assets(self):
        for name in ("a.FBX", "a.otf", "app.log", "logs/out.txt", "cache/test.pyc",
                     "GhostRiggerPythonPayload/settings.json", ".git/config"):
            self.assertFalse(prepare.include(name))
        self.assertTrue(prepare.include("python/Lib/site-packages/pkg.dist-info/licenses/LICENSE"))

    def test_sources_and_binary_filter_agree(self):
        sources = json.loads((prepare.HERE / "sources.json").read_text("utf8"))
        for version, url, checksum in sources.values():
            self.assertTrue(version and url.startswith("https://"))
            if checksum:
                self.assertRegex(checksum, "^[a-f0-9]{64}$")
        lock = json.loads((prepare.HERE / "runtime-hashes.json").read_text("utf8"))
        for name, checksum in lock.items():
            self.assertTrue(prepare.include(name), name)
            self.assertRegex(checksum, "^[a-f0-9]{64}$")

    def test_manifest(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sample = root / "Test file.txt"
            sample.write_bytes(b"original")
            (root / "SHA256SUMS.txt").write_text(prepare.digest(sample) + "  Test file.txt\n")
            prepare.verify(root)
            sample.write_bytes(b"edited")
            with self.assertRaises(ValueError):
                prepare.verify(root)
            sample.unlink()
            with self.assertRaises(ValueError):
                prepare.verify(root)

    def test_distinct_directories(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for dest in (root, root / "nested"):
                with self.assertRaises(ValueError):
                    prepare.prepare(root, dest)


if __name__ == "__main__":
    unittest.main()
