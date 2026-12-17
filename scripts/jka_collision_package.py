"""Plan, run or compare Ghost's separately supplied KJA collision route."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
for rel in ("native/GhostRigger.Core.Validation/Python", ""):
    path = str(ROOT / rel)
    if path not in sys.path:
        sys.path.insert(0, path)

from src.core.validation import jka_collision_package as collision  # noqa: E402


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("plan").add_argument("request", type=Path)
    run = sub.add_parser("run")
    run.add_argument("request", type=Path)
    run.add_argument("--stages", nargs="+", choices=collision.STAGES)
    compare = sub.add_parser("compare")
    compare.add_argument("manifest", type=Path)
    compare.add_argument("reference", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "plan":
            result = collision.plan(read(args.request))
        elif args.action == "run":
            result = collision.run(read(args.request), args.stages)
        else:
            result = collision.compare(read(args.manifest), read(args.reference))
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(result, indent=2))
    return 0 if result.get("status", "PASS") == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
