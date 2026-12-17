"""Plan and run the separately supplied KJA offline collision route."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic
from uuid import uuid4


STAGES = ("census", "build", "wall50", "gates", "package")
MIN_COMMIT = 22 * 2**30
SOURCE_ROOT = Path(__file__).resolve().parents[3]


def _path(value):
    return Path(value).resolve()


def _json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _file(path):
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return {"path": str(path), "sha256": digest, "bytes": os.fstat(stream.fileno()).st_size}


def _overlap(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def plan(request):
    """Return exact command lines and declared inputs/outputs without starting tools."""
    module = _path(request["module_path"])
    resref = request["resref"].lower()
    route = request["route"].upper()
    if not re.fullmatch(r"[a-z0-9_]{1,16}", resref) or route not in ("O", "I"):
        raise ValueError("Expected a KOTOR resref and route O or I")
    budgets = [request[key] for key in ("g8_brushes", "g8_bytes")]
    if any(type(value) is not int or value < 1 for value in budgets):
        raise ValueError("G8 budgets must be positive integers")
    kja_value = request.get("kja_root") or os.environ.get("GHOST_KJA_ROOT")
    kit_value = request.get("route_kit") or os.environ.get("GHOST_JKA_ROUTE_KIT")
    if not kja_value or not kit_value:
        raise ValueError("Set kja_root and route_kit or their GHOST_ environment variables")
    kja, kit, work = map(_path, (kja_value, kit_value, request["work_dir"]))
    python = request.get("python_executable") or sys.executable
    inputs = {key: _path(value) for key, value in request.get("inputs", {}).items()}
    pinned = {key: _path(value) for key, value in request.get("pinned", {}).items()}
    game = inputs.get("game_root")
    module_install = module.parent.parent if module.parent.name.lower() == "modules" else None
    if any(_overlap(work, root) for root in (kja, kit, SOURCE_ROOT, game, module_install) if root):
        raise ValueError("work_dir must be separate from Ghost, the game, KJA and the route kit")
    if any(work.is_relative_to(path) for path in (*inputs.values(), *pinned.values(), module)):
        raise ValueError("work_dir must be separate from read-only inputs")
    dispositions = _path(request["dispositions"])
    params = kit / "params_v003"
    name = "kja_" + resref
    build, wall, gates = (work / stage for stage in ("build", "wall50", "gates"))
    stock = build / resref / f"{name}.bsp"
    bsp = pinned.get("bsp", wall / f"{name}.bsp")
    coll = pinned.get("coll_dir", (build if "bsp" in pinned else wall / "coll") / resref)
    qualification = pinned.get("qualification", gates / "GATE_QUALIFICATION_v002.json")
    readback = pinned.get("readback", gates / "SERIALIZED_READBACK_CANDIDATE_v003.json")
    if ("qualification" in pinned) != ("readback" in pinned):
        raise ValueError("Pin qualification and serialized readback together")
    options = request.get("package_options", {})
    tag = options.get("tag", "v003")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", tag):
        raise ValueError("Invalid package tag")
    common = ["--module", str(module), "--resref", resref, "--route", route,
              "--kja-root", str(kja), "--route-kit", str(kit),
              "--g8-brushes", str(budgets[0]), "--g8-bytes", str(budgets[1])]
    if game:
        common += ["--game-root", str(game)]
    if request.get("module_sha256"):
        common += ["--module-sha256", request["module_sha256"]]
    stages = []

    def stage(label, commands, skip=False):
        stages.append({"name": label, "heavy": label != "package", "skip": skip, "commands": commands})

    def command(out, argv, paths, outputs):
        return {"argv": list(map(str, argv)), "cwd": str(out),
                "inputs": list(dict.fromkeys(map(str, paths))), "outputs": list(map(str, outputs))}

    def adapter(operation, out, files=(), outputs=(), arguments=()):
        script = params / ("stage_g7_package_v003.py" if operation == "package" else "collision_route_v003.py")
        return command(out, [python, "-B", script, operation, *common, "--out", out, *arguments],
                       [script, params / "route_support_v003.py", module, *files], outputs)

    census = work / "census"
    stage("census", [command(census, [python, "-B", "-m",
          "src.core.validation.jka_collision_package", str(module), resref,
          census / "jka_walk_readiness.json"], [module, Path(__file__),
          Path(__file__).with_name("jka_walk_readiness.py")], [census / "jka_walk_readiness.json"])])

    def config(keys):
        return [inputs[key] for key in keys if key in inputs]

    def input_flags(keys):
        return [part for key in keys if key in inputs for part in ("--" + key.replace("_", "-"), inputs[key])]

    # Route O can reuse explicitly pinned final floor and curtain bytes, as r4 did.
    floor, curtain = work / "floor", work / "curtain"
    floor_files = (floor / "floor_pieces_v002.json.gz", floor / "MEASUREMENTS_FLOOR_v002.json")
    curtain_file = curtain / "curtain_pieces_v004.json.gz"
    outdoor = []
    geometry_flags = []
    geometry_files = []
    if route == "O":
        floor_keys = ("floor", "floor_measurements", "floor_source_root", "geometry_module")
        curtain_keys = ("curtain", "curtain_source_root", "geometry_module")
        outdoor += [adapter("floor", floor, config(floor_keys), floor_files, input_flags(floor_keys)),
                    adapter("curtain", curtain, [*config(curtain_keys), *floor_files], [curtain_file],
                            [*input_flags(curtain_keys), "--prepared-floor", floor_files[0]])]
        geometry_flags = ["--floor", floor_files[0], "--floor-measurements", floor_files[1],
                          "--curtain", curtain_file]
        geometry_files = [*floor_files, curtain_file]
    support_keys = ("assembly_support", "rules", "ascii_ghost_root", "geometry_module")
    support_flags = input_flags(support_keys)
    coll01 = kit / "trial_v002r3/out/kja_collision_COLL01_v003_TRIAL_v002.py"
    stage("build", [*outdoor, adapter("build", build, [coll01, *geometry_files, *config(support_keys)],
          [stock, stock.with_suffix(".objects2"), stock.with_suffix(".objects"), stock.with_suffix(".probe"),
           stock.parent / "receipt_v003.json", stock.parent / "provenance_v003.json",
           stock.parent / "walk_TRIAL_v002.npz", stock.parent / "terrain_edges_TRIAL_v002.json"],
          [*geometry_flags, *support_flags])], "bsp" in pinned)
    wall_tools = kit / "build_v001/gates_v001/input/wall50"
    stage("wall50", [adapter("wall50", wall,
          [stock.parent, coll01, wall_tools / "edgewalls_v001.py", wall_tools / "patch_edgewalls_v001.py",
           *geometry_files, *config(support_keys)], [wall / f"{name}.bsp", wall / "coll",
           wall / "WALL50_CANDIDATE_v001/WALL50_CANDIDATE_v001.json"],
          ["--stock", stock, *geometry_flags, *support_flags])], "bsp" in pinned)
    gate_keys = ("gate_points", "g0_scanner", "g0_ini", "gate_driver", "p1_evaluator", "gap_diagnostics")
    stage("gates", [adapter("gates", gates, [bsp, coll, dispositions, coll01, *geometry_files,
          *config(support_keys + gate_keys), kit / "kja_tools_readonly/probekit_COLL01_v003.py",
          kit / "trial_v002r3/out/gates_driver_TRIAL_v002.py", kit / "trial_v002r3/out/rulings_TRIAL_v002.py",
          kit / "g7_r4_v002/compare_gates_v003.py"], [gates / qualification.name, gates / readback.name],
          ["--bsp", bsp, "--coll-dir", coll, "--dispositions", dispositions, *geometry_flags, *support_flags,
           *input_flags(gate_keys)])], "qualification" in pinned)
    package = work / "package"
    package_keys = ("landing_manifest", "override_dir", "catalog", "mount_base", "mount_home")
    package_args = ["--bsp", bsp, "--coll-dir", coll, "--qualification", qualification,
                    "--readback", readback, "--dispositions", dispositions,
                    "--options", json.dumps(options), *input_flags(package_keys)]
    if request.get("bsp_sha256"):
        package_args += ["--bsp-sha256", request["bsp_sha256"]]
    bsp_hash = request.get("bsp_sha256", "")
    package_pattern = bsp_hash[:8].lower() if re.fullmatch(r"[a-fA-F0-9]{64}", bsp_hash) else "*"
    stage("package", [adapter("package", package,
          [bsp, qualification, readback, dispositions, *config(package_keys),
           *[coll / f"{name}.{ext}" for ext in ("objects2", "objects", "probe")], coll / "receipt_v003.json"],
          [package / f"LAUNCHER_ROW_{resref}_{tag}.json", package / f"BRIDGE_{resref}_{tag}.ini",
           package / "PACKAGE_PROOF_v002.json", package / f"kja_mod_{resref}_{package_pattern}.pk3"], package_args)])
    return {"work_dir": str(work), "game_root": str(game) if game else None, "stages": stages}


def _free_commit():
    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
            (name, ctypes.c_uint64) for name in ("physical", "available_physical", "page_file",
            "available_page_file", "virtual", "available_virtual", "available_extended_virtual")]

    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    query = ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx
    query.argtypes = [ctypes.POINTER(MemoryStatus)]
    query.restype = ctypes.c_int
    if not query(ctypes.byref(status)):
        raise ctypes.WinError(ctypes.get_last_error())
    return status.available_page_file


def _files(paths, descend=False):
    found = {}
    for path in paths:
        for file in sorted(path.rglob("*")) if descend and path.is_dir() else [path]:
            if file.is_file():
                found[str(file)] = _file(file)
    return list(found.values())


def _validate_workspace(work):
    for parent in (work, *work.parents):
        if any((parent / marker).exists() for marker in ("chitin.key", "swkotor.exe", "swkotor2.exe")):
            raise ValueError("work_dir is inside a KOTOR installation")


def run(request, stages=None):
    """Run the selected stages in route order and seal a manifest for this invocation."""
    route = plan(request)
    if stages is not None and (not isinstance(stages, (tuple, list)) or not stages or
                               any(stage not in STAGES for stage in stages)):
        raise ValueError("Select one or more known stages")
    chosen = STAGES if stages is None else stages
    work = Path(route["work_dir"])
    _validate_workspace(work)
    if os.name != "nt":
        raise OSError("Collision route execution requires Windows commit accounting and process priority")
    work.mkdir(parents=True, exist_ok=True)
    manifest = {"schema": "ghost.jka_collision_package.v1", "status": "RUNNING",
                "work_dir": str(work), "stages": [], "artifacts": {}}
    receipt = work / f"manifest-{uuid4().hex}.json"
    manifest["manifest_path"] = str(receipt)
    lock = work / ".jka_collision.lock"
    with lock.open("x"):
        pass
    try:
        for stage in route["stages"]:
            if stage["name"] not in chosen:
                continue
            entry = {"name": stage["name"], "status": "SKIPPED_PINNED" if stage["skip"] else "RUNNING",
                     "commands": []}
            manifest["stages"].append(entry)
            if stage["skip"]:
                continue
            for step in stage["commands"]:
                execution = {**step, "exit_code": None, "seconds": 0.0}
                entry["commands"].append(execution)
                if stage["heavy"]:
                    execution["free_commit_bytes"] = _free_commit()
                    if execution["free_commit_bytes"] < MIN_COMMIT:
                        manifest["status"] = entry["status"] = "REFUSED_COMMIT"
                        return manifest
                if stage["name"] != "census" and not route["game_root"]:
                    raise ValueError("inputs.game_root is required for the KJA route")
                out = Path(step["cwd"])
                if out.resolve() != out or not out.is_relative_to(work):
                    raise ValueError("Stage output must stay inside work_dir")
                execution["input_files"] = _files(map(Path, step["inputs"]))
                out.mkdir(exist_ok=False)
                log = out / "process.log"
                env = os.environ.copy()
                python_paths = [str(SOURCE_ROOT), *(str(_path(path)) for path in sys.path if path)]
                env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(python_paths))
                env.update(PYTHONDONTWRITEBYTECODE="1", TEMP=str(out), TMP=str(out),
                           MPLCONFIGDIR=str(out / "mpl"), MPLBACKEND="Agg")
                for thread_pool in ("OPENBLAS", "OMP", "MKL", "NUMEXPR", "TBB", "BLIS"):
                    env[thread_pool + "_NUM_THREADS"] = "1"
                start = monotonic()
                try:
                    with log.open("xb") as stream:
                        result = subprocess.run(step["argv"], cwd=out, env=env, stdout=stream,
                                                stderr=subprocess.STDOUT, creationflags=0x4000)
                    execution["exit_code"] = result.returncode
                finally:
                    execution["seconds"] = round(monotonic() - start, 6)
                    execution["output_files"] = _files([out], descend=True)
                    read_files = out / "READ_FILES_v003.json"
                    if read_files.is_file():
                        known = {item["path"] for item in execution["input_files"]}
                        execution["input_files"].extend(_files(Path(p) for p in _json(read_files) if p not in known))
                    execution["children"] = [json.loads(line) for logpath in out.rglob("CHILDREN_v003.jsonl")
                                             for line in logpath.read_text(encoding="utf-8").splitlines()]
                if result.returncode == 75 and stage["heavy"]:
                    manifest["status"] = entry["status"] = "REFUSED_COMMIT"
                    return manifest
                if result.returncode:
                    raise RuntimeError(f"{stage['name']} exited {result.returncode}; see {log}")
                for output in map(Path, step["outputs"]):
                    if not list(output.parent.glob(output.name)):
                        raise ValueError(f"{stage['name']} omitted declared output {output}")
                if stage["name"] == "package":
                    proof = _json(out / "PACKAGE_PROOF_v002.json")
                    for key, item in proof["artifacts"].items():
                        manifest["artifacts"][key] = item
            entry["status"] = "PASS"
        manifest["status"] = "PASS"
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        manifest["status"] = "FAIL"
        manifest["error"] = str(error)
        if manifest["stages"] and entry["status"] == "RUNNING":
            entry["status"] = "FAIL"
    finally:
        try:
            with receipt.open("x", encoding="utf-8") as stream:
                json.dump(manifest, stream, indent=2)
                stream.write("\n")
        finally:
            lock.unlink()
    return manifest


def _hash(value):
    if isinstance(value, dict):
        value = value.get("sha256")
    return next(iter(re.findall(r"(?<![a-fA-F0-9])[a-fA-F0-9]{64}(?![a-fA-F0-9])",
                                value or "")), "").lower()


def _references(reference):
    if isinstance(reference, list):
        return {Path(item["path"]).name: _hash(item) for item in reference}
    if "r4" in reference:
        reference = reference["r4"]
    if "staged" in reference:
        staged = reference["staged"]
        result = {key: _hash(staged[key]) for key in ("pk3", "launcherRow", "ini")}
        row_hashes = re.findall(r"[a-fA-F0-9]{64}", staged["launcherRow"])
        result["fingerprint"] = row_hashes[1].lower() if len(row_hashes) == 2 else ""
        return result
    if "package_files" in reference:
        files = _references(reference["package_files"])
        if reference.get("fingerprint_sha256"):
            files["fingerprint"] = _hash(reference["fingerprint_sha256"])
        return files
    if isinstance(reference.get("files"), list):
        return _references(reference["files"])
    return {name: _hash(value) for name, value in reference.get("artifacts", reference).items()}


def compare(manifest, reference):
    """Compare full SHA-256 values by artifact key or staged filename."""
    actual = {}
    for name, item in manifest.get("artifacts", {}).items():
        actual[name] = _hash(item)
        if isinstance(item, dict) and item.get("path") and name != "fingerprint":
            actual[Path(item["path"]).name] = _hash(item)
    for stage in manifest.get("stages", []):
        for command in stage["commands"]:
            for item in command.get("output_files", []):
                actual.setdefault(Path(item["path"]).name, _hash(item))
    expected = _references(reference)
    artifacts = {}
    for name, digest in expected.items():
        found = actual.get(name)
        artifacts[name] = {"status": "PASS" if digest and found == digest else "FAIL",
                           "expected": digest or None, "actual": found}
    return {"status": "PASS" if artifacts and all(v["status"] == "PASS" for v in artifacts.values()) else "FAIL",
            "artifacts": artifacts}


def _census(module, resref, out):
    from pykotor.extract.capsule import Capsule

    from .jka_walk_readiness import JkaWalkReadinessRequest, validate_jka_walk_readiness

    resources = {(str(res.resname()).lower(), res.restype().extension.lower()): res.data()
                 for res in Capsule(module)}
    report = validate_jka_walk_readiness(JkaWalkReadinessRequest(resref, resources))
    with Path(out).open("x", encoding="utf-8") as stream:
        json.dump(report.to_dict(), stream, indent=2)


if __name__ == "__main__":
    _census(*sys.argv[1:])
