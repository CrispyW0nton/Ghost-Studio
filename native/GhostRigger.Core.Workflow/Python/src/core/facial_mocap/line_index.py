"""Game-wide, searchable index of every KOTOR dialogue line.

The index reads a K1 or K2 install (never writes to it) and records, for every
DLG entry and reply: the spoken text (TLK or embedded), speaker, module and
dialog resref, the voice-over resref and the file that holds it, and whether a
LIP with the same resref already exists.  Results go to a SQLite file with an
FTS5 table so the Facial MOCAP and LIP module can search tens of thousands of
lines instantly.

Only the standard library and PyKotor are imported so the module can run inside
GhostStudio or on its own (``python line_index.py build --game K2 ...``).
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator

SCHEMA_VERSION = 1
MODULE_SUFFIXES = {".mod", ".rim", ".erf"}
AUDIO_SUFFIXES = {".wav", ".mp3"}
# Retail K1 uses StreamWaves and K2 StreamVoice; modded installs may carry both.
VOICE_FOLDERS = ("StreamWaves", "StreamVoice")

ProgressCallback = Callable[[str, int, int], None]


@dataclass(frozen=True)
class DialogueLine:
    id: int
    game: str
    module: str
    dlg: str
    node_kind: str  # "entry" (NPC) or "reply" (player)
    node_index: int
    speaker: str
    listener: str
    text: str
    strref: int
    vo_resref: str
    vo_path: str
    has_lip: bool
    lip_source: str
    emotion_id: int
    facial_id: int

    @property
    def key(self) -> str:
        """Stable folder-safe identity used for takes."""

        if self.vo_resref:
            return _safe(self.vo_resref)
        return _safe(f"{self.module}_{self.dlg}_{self.node_kind}{self.node_index}")

    def to_dict(self) -> dict:
        return asdict(self)


def _safe(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", text.strip()).strip("_").lower() or "line"


def default_index_path(root: Path, game: str) -> Path:
    return Path(root) / f"line_index_{game.lower()}.sqlite"


# ── Install scanning ──────────────────────────────────────────────────────────

def _voice_map(game: str, game_dir: Path) -> dict[str, Path]:
    """Map voice-over resref -> file across every voice folder of the install."""

    found: dict[str, Path] = {}
    seen: set[str] = set()
    for name in VOICE_FOLDERS:
        folder = game_dir / name
        key = str(folder).lower()
        if key in seen or not folder.is_dir():
            continue
        seen.add(key)
        for path in folder.rglob("*"):
            if path.suffix.lower() in AUDIO_SUFFIXES and path.is_file():
                found.setdefault(path.stem.lower(), path)
    return found


def _iter_capsule(path: Path) -> Iterator[tuple[str, str, Callable[[], bytes]]]:
    """Yield (resname, extension, loader) for every resource in an archive."""

    from pykotor.extract.capsule import Capsule

    capsule = Capsule(path)
    for resource in capsule:
        restype = resource.restype()
        yield resource.resname(), str(getattr(restype, "extension", "")).lower(), resource.data


def _lip_sources(game_dir: Path) -> dict[str, str]:
    lips: dict[str, str] = {}
    override = game_dir / "Override"
    if override.is_dir():
        for path in override.glob("*.lip"):
            lips.setdefault(path.stem.lower(), "Override")
    lips_dir = game_dir / "lips"
    if lips_dir.is_dir():
        for path in sorted(lips_dir.iterdir()):
            if path.suffix.lower() not in MODULE_SUFFIXES or not path.is_file():
                continue
            try:
                for resname, ext, _ in _iter_capsule(path):
                    if ext == "lip":
                        lips.setdefault(resname.lower(), f"lips/{path.name}")
            except Exception:
                continue
    return lips


def _module_dialog_sources(game_dir: Path) -> list[tuple[str, Path]]:
    """Return (module root, archive) pairs; a module's .mod replaces its RIM/ERF set."""

    modules = game_dir / "modules"
    if not modules.is_dir():
        return []
    groups: dict[str, list[Path]] = {}
    for path in sorted(modules.iterdir()):
        if path.suffix.lower() not in MODULE_SUFFIXES or not path.is_file():
            continue
        root = path.stem.lower()
        for tail in ("_dlg", "_s", "_adx", "_a"):
            if root.endswith(tail):
                root = root[: -len(tail)]
                break
        groups.setdefault(root, []).append(path)
    sources: list[tuple[str, Path]] = []
    for root, paths in sorted(groups.items()):
        mods = [p for p in paths if p.suffix.lower() == ".mod" and p.stem.lower() == root]
        for path in mods or paths:
            sources.append((root, path))
    return sources


def _chitin_dialogs(game_dir: Path) -> list[tuple[str, Callable[[], bytes]]]:
    key = game_dir / "chitin.key"
    if not key.is_file():
        return []
    try:
        from pykotor.extract.chitin import Chitin
        from pykotor.resource.type import ResourceType

        chitin = Chitin(key, base_path=game_dir)
        result = []
        for resource in chitin:
            if resource.restype() == ResourceType.DLG:
                result.append((resource.resname(), resource.data))
        return result
    except Exception:
        return []


def _resolve_text(locstring, tlk) -> tuple[str, int]:
    strref = int(getattr(locstring, "stringref", -1) or -1)
    if strref >= 0 and tlk is not None:
        try:
            entry = tlk.get(strref)
            text = getattr(entry, "text", "") if entry is not None else ""
            if text:
                return str(text), strref
        except Exception:
            pass
    try:
        from pykotor.common.language import Gender, Language

        text = locstring.get(Language.ENGLISH, Gender.MALE) or ""
        if text:
            return str(text), strref
        for _language, _gender, value in locstring:
            if value:
                return str(value), strref
    except Exception:
        pass
    return "", strref


def _dialog_rows(game: str, module: str, dlg_name: str, data: bytes, tlk,
                 voices: dict[str, Path], lips: dict[str, str]) -> list[tuple]:
    from pykotor.resource.generics.dlg import read_dlg

    dialog = read_dlg(data)
    rows: list[tuple] = []
    for kind, nodes in (("entry", dialog.all_entries()), ("reply", dialog.all_replies())):
        for position, node in enumerate(nodes):
            text, strref = _resolve_text(node.text, tlk)
            vo = str(getattr(node, "vo_resref", "") or "").strip()
            if not vo:
                vo = str(getattr(node, "sound", "") or "").strip() if getattr(node, "sound_exists", False) else ""
            if not text.strip() and not vo:
                continue
            index = getattr(node, "list_index", -1)
            index = position if index is None or int(index) < 0 else int(index)
            vo_key = vo.lower()
            speaker = str(getattr(node, "speaker", "") or "") if kind == "entry" else "PLAYER"
            rows.append((
                game, module, dlg_name.lower(), kind, index,
                speaker, str(getattr(node, "listener", "") or ""),
                text.strip(), strref, vo,
                str(voices.get(vo_key, "")) if vo_key else "",
                1 if vo_key and vo_key in lips else 0,
                lips.get(vo_key, "") if vo_key else "",
                int(getattr(node, "emotion_id", 0) or 0),
                int(getattr(node, "facial_id", 0) or 0),
            ))
    return rows


def build_index(game: str, game_dir: Path | str, out_path: Path | str,
                progress: ProgressCallback | None = None) -> dict:
    """Scan one install and (re)write its line index.  Returns a summary."""

    from pykotor.resource.formats.tlk import read_tlk

    game = "K1" if str(game).upper() in {"K1", "1", "KOTOR1"} else "K2"
    game_dir = Path(game_dir)
    out_path = Path(out_path)
    report = progress or (lambda stage, done, total: None)
    started = time.time()
    if not (game_dir / "dialog.tlk").is_file():
        raise FileNotFoundError(f"No dialog.tlk in {game_dir}")

    report("Reading dialog.tlk", 0, 1)
    tlk = read_tlk(game_dir / "dialog.tlk")
    report("Finding voice files", 0, 1)
    voices = _voice_map(game, game_dir)
    report("Finding LIP files", 0, 1)
    lips = _lip_sources(game_dir)

    jobs: list[tuple[str, str, Callable[[], bytes]]] = []
    overridden: set[str] = set()
    override = game_dir / "Override"
    if override.is_dir():
        for path in sorted(override.glob("*.dlg")):
            overridden.add(path.stem.lower())
            jobs.append(("override", path.stem, path.read_bytes))
    module_sources = _module_dialog_sources(game_dir)
    for done, (module, archive) in enumerate(module_sources):
        report("Listing module dialogs", done, len(module_sources))
        try:
            for resname, ext, loader in _iter_capsule(archive):
                if ext == "dlg" and resname.lower() not in overridden:
                    jobs.append((module, resname, loader))
        except Exception:
            continue
    for resname, loader in _chitin_dialogs(game_dir):
        if resname.lower() not in overridden:
            jobs.append(("global", resname, loader))

    seen: set[tuple[str, str]] = set()
    rows: list[tuple] = []
    failures = 0
    for done, (module, resname, loader) in enumerate(jobs):
        if done % 25 == 0:
            report("Reading dialogs", done, len(jobs))
        identity = (module, resname.lower())
        if identity in seen:
            continue
        seen.add(identity)
        try:
            rows.extend(_dialog_rows(game, module, resname, loader(), tlk, voices, lips))
        except Exception:
            failures += 1
    report("Reading dialogs", len(jobs), len(jobs))

    report("Writing index", 0, 1)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temp = out_path.with_suffix(".building")
    if temp.exists():
        temp.unlink()
    connection = sqlite3.connect(temp)
    try:
        connection.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE lines (
                id INTEGER PRIMARY KEY, game TEXT, module TEXT, dlg TEXT,
                node_kind TEXT, node_index INTEGER, speaker TEXT, listener TEXT,
                text TEXT, strref INTEGER, vo_resref TEXT, vo_path TEXT,
                has_lip INTEGER, lip_source TEXT, emotion_id INTEGER, facial_id INTEGER
            );
            CREATE VIRTUAL TABLE lines_fts USING fts5(
                text, speaker, dlg, module, vo_resref, content='lines', content_rowid='id'
            );
            CREATE INDEX lines_vo ON lines(vo_resref);
            """
        )
        connection.executemany(
            "INSERT INTO lines (game, module, dlg, node_kind, node_index, speaker, listener, text,"
            " strref, vo_resref, vo_path, has_lip, lip_source, emotion_id, facial_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        connection.execute("INSERT INTO lines_fts(lines_fts) VALUES ('rebuild')")
        voiced = sum(1 for row in rows if row[9])
        summary = {
            "schemaVersion": SCHEMA_VERSION,
            "game": game,
            "gameDir": str(game_dir),
            "builtAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            "seconds": round(time.time() - started, 1),
            "lines": len(rows),
            "linesWithVoResref": voiced,
            "voicedLines": sum(1 for row in rows if row[10]),
            "voicedWithLip": sum(1 for row in rows if row[10] and row[11]),
            "dialogs": len(seen),
            "dialogFailures": failures,
            "voiceFiles": len(voices),
            "lipFiles": len(lips),
        }
        connection.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            [(key, json.dumps(value)) for key, value in summary.items()],
        )
        connection.commit()
    finally:
        connection.close()
    temp.replace(out_path)
    report("Done", 1, 1)
    return summary


# ── Searching ─────────────────────────────────────────────────────────────────

_COLUMNS = ("id, game, module, dlg, node_kind, node_index, speaker, listener, text, strref,"
            " vo_resref, vo_path, has_lip, lip_source, emotion_id, facial_id")


def index_info(index_path: Path | str) -> dict | None:
    path = Path(index_path)
    if not path.is_file():
        return None
    try:
        with sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True) as connection:
            return {key: json.loads(value) for key, value in connection.execute("SELECT key, value FROM meta")}
    except sqlite3.Error:
        return None


def _fts_query(text: str) -> str:
    tokens = re.findall(r"[\w']+", text, flags=re.UNICODE)
    return " ".join(f'"{token.replace(chr(34), "")}"*' for token in tokens)


def search(index_path: Path | str, query: str = "", *, voiced_only: bool = False,
           missing_lip_only: bool = False, speaker: str = "", limit: int = 500) -> list[DialogueLine]:
    """Full-text search; an empty query lists lines in index order."""

    path = Path(index_path)
    if not path.is_file():
        return []
    where: list[str] = []
    params: list = []
    match = _fts_query(query or "")
    if match:
        where.append("id IN (SELECT rowid FROM lines_fts WHERE lines_fts MATCH ?)")
        params.append(match)
    if voiced_only:
        where.append("vo_path != ''")
    if missing_lip_only:
        where.append("vo_path != '' AND has_lip = 0")
    if speaker.strip():
        where.append("speaker LIKE ?")
        params.append(f"%{speaker.strip()}%")
    sql = f"SELECT {_COLUMNS} FROM lines"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY module, dlg, node_kind, node_index LIMIT ?"
    params.append(int(limit))
    with sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True) as connection:
        rows = connection.execute(sql, params).fetchall()
    return [
        DialogueLine(*row[:12], bool(row[12]), *row[13:])
        for row in rows
    ]


def iter_voiced(index_path: Path | str) -> Iterable[DialogueLine]:
    return search(index_path, voiced_only=True, limit=10_000_000)


def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build")
    build.add_argument("--game", required=True)
    build.add_argument("--game-dir", required=True)
    build.add_argument("--out", required=True)
    find = sub.add_parser("search")
    find.add_argument("--index", required=True)
    find.add_argument("query", nargs="?", default="")
    find.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    if args.command == "build":
        def show(stage: str, done: int, total: int) -> None:
            print(f"PROGRESS\t{stage}\t{done}\t{total}", flush=True)

        print("DONE\t" + json.dumps(build_index(args.game, args.game_dir, args.out, show)), flush=True)
        return 0
    for line in search(args.index, args.query, limit=args.limit):
        print(f"{line.vo_resref or '-':<20} {line.speaker or '-':<16} {line.module}/{line.dlg}  {line.text[:90]}")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
