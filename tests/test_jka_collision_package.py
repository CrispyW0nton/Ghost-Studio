"""Game-file-free checks for planning and matching the staged digest contract."""
from pathlib import Path
import unittest

from src.core.validation import jka_collision_package as collision


class TestJkaCollisionPackage(unittest.TestCase):
    def setUp(self):
        root = Path(Path.cwd().anchor) / "_ghost_jka_plan_fixture"
        self.request = {"module_path": str(root / "inputs" / "test.mod"), "resref": "test",
                        "g8_brushes": 8000, "g8_bytes": 4 * 1024**2,
                        "kja_root": str(root / "kja"), "route_kit": str(root / "kit"),
                        "work_dir": str(root / "out"), "dispositions": str(root / "g7.json"),
                        "inputs": {"game_root": str(root / "game")}}
        self.root = root

    def test_routes(self):
        for route, operations in (("O", ["floor", "curtain", "build"]), ("I", ["build"])):
            with self.subTest(route=route):
                plan = collision.plan({**self.request, "route": route})
                self.assertEqual([stage["name"] for stage in plan["stages"]], list(collision.STAGES))
                commands = plan["stages"][1]["commands"]
                self.assertEqual([item["argv"][3] for item in commands], operations)
                for stage in plan["stages"]:
                    for command in stage["commands"]:
                        self.assertTrue(all(Path(path).is_relative_to(self.root / "out")
                                            for path in command["outputs"]))
                self.assertIn(self.request["module_path"], commands[-1]["argv"])
                self.assertIn(str(self.request["g8_bytes"]), plan["stages"][3]["commands"][0]["argv"])
                if route == "O":
                    self.assertIn(str(self.root / "out/floor/floor_pieces_v002.json.gz"),
                                  commands[-1]["inputs"])

    def test_package_replay_uses_pins(self):
        pinned = {key: str(self.root / "pins" / name) for key, name in (
            ("bsp", "sealed.bsp"), ("coll_dir", "coll"), ("qualification", "qualification.json"),
            ("readback", "readback.json"))}
        stages = collision.plan({**self.request, "route": "O", "pinned": pinned})["stages"]
        self.assertEqual([item["name"] for item in stages if item["skip"]], ["build", "wall50", "gates"])
        package = stages[-1]["commands"][0]
        self.assertIn(pinned["bsp"], package["inputs"])
        self.assertIn(pinned["qualification"], package["argv"])

    def test_compare_full_hashes_and_missing_artifacts(self):
        manifest = {"artifacts": {"pk3": {"sha256": "a" * 64, "path": "candidate.pk3"},
                                  "launcherRow": {"sha256": "b" * 64},
                                  "fingerprint": {"sha256": "c" * 64},
                                  "ini": {"sha256": "d" * 64}}}
        reference = {"r4": {"staged": {"pk3": "candidate.pk3 " + "a" * 64,
                                     "launcherRow": f"{'b' * 64} (fingerprint {'c' * 64})",
                                     "ini": "d" * 64}}}
        self.assertEqual(collision.compare(manifest, reference)["status"], "PASS")
        files = [{"path": "candidate.pk3", "sha256": "a" * 64},
                 {"path": "missing.ini", "sha256": "0" * 64},
                 {"path": "short.pk3", "sha256": "a" * 8}]
        result = collision.compare(manifest, files)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual([entry["status"] for entry in result["artifacts"].values()],
                         ["PASS", "FAIL", "FAIL"])

    def test_refuses_protected_output(self):
        with self.assertRaisesRegex(ValueError, "separate"):
            collision.plan({**self.request, "route": "I", "work_dir": str(self.root / "game" / "new")})


if __name__ == "__main__":
    unittest.main()
