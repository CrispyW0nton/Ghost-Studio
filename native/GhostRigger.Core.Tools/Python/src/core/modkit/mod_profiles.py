"""Local mod libraries and hash-checked, reversible installation transactions.

Only loose files in Override and module archives in Modules are destinations.
No ZIP is extracted. Preview, backup and commit are separate operations.
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import copy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import stat
import tempfile
from typing import BinaryIO, Iterator
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from .project_store import _atomic_json, _file_hash, _is_link, project_files

_ARCHIVES = {".mod", ".rim", ".erf"}
_UNCHECKED = object()


def _game(game: str) -> str:
    if game not in ("K1", "K2"):
        raise ValueError("Choose K1 or K2.")
    return game


def _filename(name: str) -> str:
    if (not name or name in (".", "..") or name[-1] in " ." or
            any(c in name for c in '<>:"/\\|?*') or any(ord(c) < 32 for c in name) or
            (os.path.isreserved(name) if hasattr(os.path, "isreserved") else PureWindowsPath(name).is_reserved())):
        raise ValueError(f"Unsafe file name: {name!r}")
    return name.casefold()


def _key(relative: str) -> str:
    parts = relative.split("/")
    if len(parts) != 2 or parts[0].casefold() not in ("override", "modules"):
        raise ValueError(f"Unsupported destination: {relative}")
    folder, name = parts[0].casefold(), _filename(parts[1])
    if folder == "modules" and Path(name).suffix not in _ARCHIVES:
        raise ValueError(f"Not a module archive: {relative}")
    return f"{folder}/{name}"


def _mod_target(relative: str) -> str:
    parts = relative.split("/")
    for part in parts:
        _filename(part)
    if len(parts) == 1:
        folder = "modules" if Path(parts[-1]).suffix.casefold() == ".mod" else "override"
    elif len(parts) == 2 and parts[0].casefold() in ("override", "modules"):
        folder = parts[0].casefold()
    else:
        raise ValueError(f"Unsupported mod layout: {relative}. Use loose files, Override/ or Modules/.")
    if folder == "modules" and Path(parts[-1]).suffix.casefold() != ".mod":
        raise ValueError(f"Mod libraries support .mod files only in Modules/: {relative}")
    return _key(f"{folder}/{parts[-1]}")


def _regular(path: Path) -> None:
    info = path.lstat()
    if _is_link(info) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Not a regular, unlinked file: {path}")


def _root(directory: Path) -> Path:
    directory = Path(directory)
    if not directory.is_dir() or _is_link(directory.lstat()):
        raise ValueError(f"Choose an existing, unlinked installation: {directory}")
    return directory.resolve()


def _child(directory: Path, name: str) -> Path:
    """Windows resource names are case insensitive, even in scratch on POSIX."""
    if not directory.exists():
        return directory / name
    if _is_link(directory.lstat()) or not directory.is_dir():
        raise ValueError(f"Not a regular directory: {directory}")
    matches = [path for path in directory.iterdir() if path.name.casefold() == name.casefold()]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous case-insensitive path: {directory / name}")
    return matches[0] if matches else directory / name


def _target(directory: Path, relative: str) -> Path:
    folder, name = _key(relative).split("/")
    return _child(_child(directory, folder), name)


def _current(path: Path) -> str | None:
    if not path.exists() and not path.is_symlink():
        return None
    _regular(path)
    return _file_hash(path)


def _read_json(path: Path, default):
    if not path.exists():
        return default
    _regular(path)
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Payload:
    source: Path
    digest: str
    member: str | None = None

    @contextmanager
    def open(self) -> Iterator[BinaryIO]:
        _regular(self.source)
        if self.member is None:
            with self.source.open("rb") as stream:
                yield stream
        else:
            with ZipFile(self.source) as archive, archive.open(self.member) as stream:
                yield stream


def scan_mod(source: Path) -> dict[str, Payload]:
    """Inventory a folder or ZIP, with case-insensitive destination collisions rejected."""
    source = Path(source).absolute()
    files = {}

    def add(relative: str, digest: str, path: Path, member: str | None = None):
        target = _mod_target(relative)
        if target in files:
            raise ValueError(f"Duplicate destination within {source.name}: {target}")
        files[target] = Payload(path, digest, member)

    if source.is_dir():
        for path in project_files(source):
            add(path.relative_to(source).as_posix(), _file_hash(path), path)
    elif source.suffix.casefold() == ".zip":
        _regular(source)
        try:
            with ZipFile(source) as archive:
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    name = info.filename
                    if stat.S_ISLNK(info.external_attr >> 16):
                        raise ValueError(f"Linked archive entry: {name}")
                    _mod_target(name)  # Reject unsafe entries before reading.
                    with archive.open(info) as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    add(name, digest, source, name)
        except BadZipFile as exc:
            raise ValueError(f"Invalid ZIP: {source}") from exc
    else:
        raise ValueError("Choose an existing folder or ZIP archive.")
    if not files:
        raise ValueError(f"No loose mod files in {source.name}.")
    return files


def conflicts(order: list[str], manifests: dict[str, dict[str, Payload]]) -> dict[str, list[str]]:
    providers: dict[str, list[str]] = {}
    for source in order:
        for target in manifests.get(source, {}):
            providers.setdefault(target, []).append(source)
    return {target: mods for target, mods in providers.items() if len(mods) > 1}


def _copy_verified(payload: Payload, destination: Path, *, expected=_UNCHECKED) -> None:
    """Stream to a same-directory temporary file, then atomically replace."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if _is_link(destination.parent.lstat()):
        raise ValueError(f"Linked destination directory: {destination.parent}")
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            with payload.open() as source:
                shutil.copyfileobj(source, stream)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if _file_hash(temporary) != payload.digest:
                raise ValueError(f"Source changed since preview: {payload.source}")
            if _is_link(destination.parent.lstat()):
                raise ValueError(f"Linked destination directory: {destination.parent}")
            if expected is not _UNCHECKED and _current(destination) != expected:
                raise ValueError(f"Destination changed during copy: {destination}")
            os.replace(temporary, destination)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class Change:
    target: str
    before: str | None
    payload: Payload | None
    action: str

    @property
    def after(self) -> str | None:
        return self.payload.digest if self.payload else None


@dataclass
class Plan:
    game: str
    directory: Path
    kind: str
    profile: str | None
    old_ledger: dict
    changes: list[Change] = field(default_factory=list)
    next_entries: dict = field(default_factory=dict)
    blocked: list[str] = field(default_factory=list)
    recovery: Path | None = None

    @property
    def can_execute(self) -> bool:
        if self.recovery is not None:
            return True
        return (not self.blocked or self.kind == "remove") and (
            bool(self.changes) or (self.kind == "apply" and not self.blocked) or
            (self.kind == "remove" and not self.blocked and self.old_ledger["profile"] is not None)
        )

    def summary(self) -> str:
        counts = Counter(change.action for change in self.changes)
        actions = ", ".join(f"{count} {action.lower()}" for action, count in sorted(counts.items()))
        return f"{self.game} · {self.profile or self.kind.title()}\n{actions or 'No file changes'}" + (
            f" · {len(self.blocked)} blocked" if self.blocked else ""
        )

    def describe(self) -> str:
        lines = [self.summary(), str(self.directory), ""]
        lines += [f"{change.action.upper()}  {change.target}" for change in self.changes]
        if self.blocked:
            lines += ["", "Blocked — not touched:", *self.blocked]
        return "\n".join(lines)


@dataclass(frozen=True)
class ModuleEntry:
    name: str
    resources: int
    size: int
    error: str = ""


def list_modules(directory: Path) -> list[ModuleEntry]:
    from pykotor.resource.formats.erf import read_erf
    from pykotor.resource.formats.rim import read_rim

    modules = _child(_root(directory), "modules")
    if not modules.exists():
        return []
    if not modules.is_dir() or _is_link(modules.lstat()):
        raise ValueError("Modules directory is linked or invalid.")
    result = []
    for path in sorted(modules.iterdir(), key=lambda item: item.name.casefold()):
        suffix = path.suffix.casefold()
        if suffix not in _ARCHIVES:
            continue
        size = 0
        try:
            _regular(path)
            size = path.stat().st_size
            archive = read_rim(path) if suffix == ".rim" else read_erf(path)
            result.append(ModuleEntry(path.name, len(archive), size))
        except Exception as exc:
            result.append(ModuleEntry(path.name, 0, size, str(exc)))
    return result


@dataclass(frozen=True)
class ModuleBackup:
    game: str
    directory: str
    name: str
    created: str
    path: Path
    digest: str


class ProfileStore:
    """Metadata and backup data live outside the game; one active ledger per game."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory).absolute()

    def load(self, game: str) -> dict:
        return _read_json(self.directory / f"library-{_game(game)}.json", {"library": [], "profiles": {}})

    def save(self, game: str, state: dict) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        _atomic_json(self.directory / f"library-{_game(game)}.json", state)

    def _backup_root(self, game: str) -> Path:
        root = self.directory / "backups" / _game(game)
        for path in (self.directory, root.parent, root):
            if path.exists() and (_is_link(path.lstat()) or not path.is_dir()):
                raise ValueError(f"Not a regular backup directory: {path}")
        return root

    def _ledger_path(self, game: str) -> Path:
        return self.directory / f"active-{_game(game)}.json"

    def _ledger(self, game: str, directory: Path) -> dict:
        empty = {"version": 1, "directory": str(directory), "profile": None, "entries": {}}
        ledger = _read_json(self._ledger_path(game), empty)
        if ledger.get("version") != 1:
            raise ValueError("Unsupported profile ledger version.")
        if ledger["directory"] != str(directory):
            if ledger["entries"]:
                raise ValueError("The active ledger belongs to a different installation. Restore that installation first.")
            return empty
        for target in ledger["entries"]:
            if _key(target) != target:
                raise ValueError(f"Invalid ledger destination: {target}")
        return ledger

    def _original(self, game: str, record: dict) -> Payload | None:
        original = record["original"]
        if original is None:
            return None
        root = self._backup_root(game)
        relative = PurePosixPath(original["backup"])
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError("Invalid original backup path in ledger.")
        for part in relative.parts:
            _filename(part)
        path = root.joinpath(*relative.parts)
        if not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("Original backup is outside the backup directory.")
        if _current(path) != original["digest"]:
            raise ValueError(f"Missing or changed original backup: {path}")
        return Payload(path, original["digest"])

    def _check_store(self, directory: Path) -> None:
        if self.directory.exists() and _is_link(self.directory.lstat()):
            raise ValueError("Profile metadata must not use a linked directory.")
        saved = self.directory.resolve()
        if saved.is_relative_to(directory) or directory.is_relative_to(saved):
            raise ValueError("Profile metadata and backups must be outside the installation.")

    def plan(self, game: str, directory: Path, profile: str | None, sources: list[str]) -> Plan:
        directory = _root(directory)
        self._check_store(directory)
        if pending := self._recovery_plan(game, directory):
            return pending
        ledger = self._ledger(game, directory)
        remove = profile is None
        plan = Plan(game, directory, "remove" if remove else "apply", profile, ledger)
        old = ledger["entries"]
        desired = {}
        if not remove:
            for source in sources:
                desired.update(scan_mod(Path(source)))
        for target in sorted(old.keys() | desired.keys()):
            record = old.get(target)
            current = _current(_target(directory, target))
            if record is not None and current != record["written"]:
                plan.blocked.append(f"{target}: missing or changed since profile was applied")
                plan.next_entries[target] = copy.deepcopy(record)
                continue
            if target in desired:
                payload = desired[target]
                if record is not None:
                    try:
                        self._original(game, record)
                    except (ValueError, OSError) as exc:
                        plan.blocked.append(f"{target}: {exc}")
                        plan.next_entries[target] = copy.deepcopy(record)
                        continue
                if current == payload.digest:
                    if record:
                        plan.next_entries[target] = copy.deepcopy(record)
                    # Identical pre-existing files are not ours to remove.
                    continue
                plan.changes.append(Change(target, current, payload, "Add" if current is None else "Replace"))
                plan.next_entries[target] = {"written": payload.digest,
                                             "original": copy.deepcopy(record["original"]) if record else None}
            elif record:
                try:
                    backup = self._original(game, record)
                except (ValueError, OSError) as exc:
                    plan.blocked.append(f"{target}: {exc}")
                    plan.next_entries[target] = copy.deepcopy(record)
                    continue
                plan.changes.append(Change(target, current, backup, "Restore" if backup else "Remove"))
        return plan

    def _module_key(self, name: str) -> str:
        return _key(f"modules/{name}")

    def _new_transaction(self, game: str) -> Path:
        path = self._backup_root(game) / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid4().hex}"
        path.mkdir(parents=True, exist_ok=False)
        return path

    def _marker(self, game: str) -> Path:
        return self.directory / f"commit-{_game(game)}.lock"

    @contextmanager
    def _lock(self, game: str):
        self.directory.mkdir(parents=True, exist_ok=True)
        guard = self.directory / f"commit-{_game(game)}.guard"
        if guard.exists() or guard.is_symlink():
            _regular(guard)
        with guard.open("a+b") as stream:
            stream.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise ValueError("Another file transaction is active.") from exc
            yield

    def _recovery_plan(self, game: str, directory: Path) -> Plan | None:
        marker = self._marker(game)
        if not marker.exists():
            return None
        root = self._backup_root(game)
        try:
            name = _read_json(marker, {})["transaction"]
            _filename(name)
            tx = root / name
        except json.JSONDecodeError:
            # Earlier builds recorded a prepared journal but left a text lock.
            prepared = [path.parent for path in root.glob("*/ledger.json")
                        if (record := _read_json(path, {})).get("state") == "prepared"
                        and record.get("directory") == str(directory)]
            if len(prepared) != 1:
                raise ValueError(f"Cannot identify the interrupted transaction from {marker}.")
            tx = prepared[0]
        if not tx.is_dir() or _is_link(tx.lstat()):
            raise ValueError(f"Invalid recovery directory: {tx}")
        journal = _read_json(tx / "ledger.json", {})
        if journal.get("version") != 1 or journal.get("directory") != str(directory):
            raise ValueError("The interrupted transaction belongs to a different installation or has an invalid journal.")
        current_ledger = self._ledger(game, directory)
        plan = Plan(game, directory, "recover interrupted transaction", None, current_ledger, recovery=tx)
        if journal["state"] in {"committed", "rolled back"}:
            return plan
        if journal["state"] != "prepared":
            raise ValueError(f"Invalid recovery journal: {tx}")
        previous = journal["previous_ledger"]
        if journal["kind"] in {"apply", "remove"}:
            entries = journal["next_entries"]
            active = journal["profile"] if journal["kind"] == "apply" else (previous["profile"] if entries else None)
            committed = {**previous, "profile": active, "entries": entries}
            if current_ledger == committed and committed != previous:
                return plan
        if current_ledger != previous:
            raise ValueError("The active profile changed after the interrupted transaction.")
        for change in reversed(journal["changes"]):
            target, before, written = change["target"], change["before"], change["written"]
            current = _current(_target(directory, target))
            if current == before:
                continue
            if current != written:
                plan.blocked.append(f"{target}: changed after the interrupted transaction")
                continue
            backup = tx / "before" / _key(target)
            if before is not None and _current(backup) != before:
                raise ValueError(f"Missing or changed recovery backup: {backup}")
            plan.changes.append(Change(target, current, Payload(backup, before) if before else None,
                                       "Restore" if before else "Remove"))
        return plan

    def execute(self, plan: Plan) -> str:
        """Commit only the reviewed plan, with preflight, verified backups and rollback."""
        if not plan.can_execute:
            raise ValueError("This preview contains no safe changes.")
        game, directory = _game(plan.game), _root(plan.directory)
        self._check_store(directory)
        with self._lock(game):
            lock = self._marker(game)
            pending = self._recovery_plan(game, directory)
            if pending is not None or plan.recovery is not None:
                if pending is None or plan != pending:
                    raise ValueError("An interrupted transaction needs a fresh preview before continuing.")
                for change in pending.changes:
                    self._write_change(directory, change, change.payload)
                lock.unlink()
                kept = f" Kept {', '.join(pending.blocked)}." if pending.blocked else ""
                return f"Interrupted transaction recovered. {len(pending.changes)} file changes reversed.{kept}"
            try:
                if self._ledger(game, directory) != plan.old_ledger:
                    raise ValueError("The active ledger changed. Preview again.")
                tx = self._new_transaction(game)
                entries = copy.deepcopy(plan.next_entries)
                changes = plan.changes
                journal = {"version": 1, "kind": plan.kind, "directory": str(directory),
                           "profile": plan.profile, "state": "preparing", "changes": []}
                for change in changes:
                    target = _target(directory, change.target)
                    if _current(target) != change.before:
                        raise ValueError(f"{change.target} changed after preview.")
                    if change.before is not None:
                        backup = tx / "before" / change.target
                        _copy_verified(Payload(target, change.before), backup)
                        if plan.kind == "apply" and change.target in entries and change.target not in plan.old_ledger["entries"]:
                            entries[change.target]["original"] = {
                                "backup": backup.relative_to(self._backup_root(game)).as_posix(),
                                "digest": change.before,
                            }
                    if change.payload:
                        _copy_verified(change.payload, tx / "after" / change.target)
                    journal["changes"].append({"target": change.target, "before": change.before,
                                               "written": change.after, "action": change.action})
                # Recheck the complete staged plan, including retained ownership rows.
                for change in changes:
                    if _current(_target(directory, change.target)) != change.before:
                        raise ValueError(f"{change.target} changed while backing up.")
                changed = {change.target for change in changes}
                for target, record in entries.items():
                    if target not in changed and plan.kind == "apply":
                        if _current(_target(directory, target)) != record["written"]:
                            raise ValueError(f"{target} changed while backing up.")
                journal["state"] = "prepared"
                journal["previous_ledger"] = plan.old_ledger
                journal["next_entries"] = entries
                _atomic_json(tx / "ledger.json", journal)
                _atomic_json(lock, {"transaction": tx.name})
            except Exception:
                lock.unlink(missing_ok=True)
                raise

            completed: list[Change] = []
            try:
                for change in changes:
                    payload = Payload(tx / "after" / change.target, change.after) if change.payload else None
                    self._write_change(directory, change, payload)
                    completed.append(change)
                if plan.kind in ("apply", "remove"):
                    active = plan.profile if plan.kind == "apply" else (
                        plan.old_ledger["profile"] if entries else None
                    )
                    _atomic_json(self._ledger_path(game), {"version": 1, "directory": str(directory),
                                                          "profile": active, "entries": entries})
                elif plan.kind == "module":
                    # A restore's previous archive is also available as a versioned backup.
                    change = changes[0]
                    if change.before:
                        self._record_module(tx, game, directory, change.target.split("/")[1],
                                            tx / "before" / change.target, change.before)
            except Exception as exc:
                try:
                    for change in reversed(completed):
                        target = _target(directory, change.target)
                        if _current(target) != change.after:
                            raise ValueError(f"{change.target} changed during rollback.")
                        if change.before is None:
                            target.unlink()
                        else:
                            _copy_verified(Payload(tx / "before" / change.target, change.before), target, expected=change.after)
                    journal["state"] = "rolled back"
                    _atomic_json(tx / "ledger.json", journal)
                except Exception as rollback:
                    raise RuntimeError(f"Commit and rollback failed. Recovery data: {tx}. {rollback}") from exc
                lock.unlink(missing_ok=True)
                raise

            journal["state"] = "committed"
            _atomic_json(tx / "ledger.json", journal)
            lock.unlink()
        return f"{len(plan.changes)} file changes completed; {len(plan.blocked)} left untouched. Backup: {tx.name}"

    @staticmethod
    def _write_change(directory: Path, change: Change, payload: Payload | None) -> None:
        target = _target(directory, change.target)
        if _current(target) != change.before:
            raise ValueError(f"{change.target} changed during commit.")
        if payload is None:
            target.unlink()
        else:
            _copy_verified(payload, target, expected=change.before)

    def _record_module(self, tx: Path, game: str, directory: Path, name: str,
                       path: Path, digest: str) -> ModuleBackup:
        created = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        data = {"game": game, "directory": str(directory), "name": name, "created": created,
                "file": path.relative_to(tx).as_posix(), "digest": digest}
        _atomic_json(tx / "module.json", data)
        return ModuleBackup(game, str(directory), name, created, path, digest)

    def backup_module(self, game: str, directory: Path, name: str) -> ModuleBackup:
        directory = _root(directory)
        self._check_store(directory)
        key = self._module_key(name)
        source = _target(directory, key)
        digest = _current(source)
        if digest is None:
            raise ValueError(f"Module no longer exists: {name}")
        tx = self._new_transaction(game)
        path = tx / "module.bin"
        _copy_verified(Payload(source, digest), path)
        return self._record_module(tx, game, directory, source.name, path, digest)

    def module_backups(self, game: str, directory: Path, name: str) -> list[ModuleBackup]:
        directory = _root(directory)
        key = self._module_key(name)
        backups = []
        for meta in sorted(self._backup_root(game).glob("*/module.json"), reverse=True):
            if _is_link(meta.parent.lstat()):
                continue
            data = _read_json(meta, {})
            if (data["game"] == game and data["directory"] == str(directory) and
                    self._module_key(data["name"]) == key):
                path = meta.parent / data["file"]
                if path.resolve().is_relative_to(meta.parent.resolve()):
                    backups.append(ModuleBackup(game, str(directory), data["name"], data["created"],
                                                path, data["digest"]))
        return backups

    def plan_restore_module(self, game: str, directory: Path, backup: ModuleBackup) -> Plan:
        directory = _root(directory)
        self._check_store(directory)
        if pending := self._recovery_plan(game, directory):
            return pending
        if backup.game != game or backup.directory != str(directory):
            raise ValueError("That backup belongs to another installation.")
        if backup not in self.module_backups(game, directory, backup.name):
            raise ValueError("Unknown module backup.")
        ledger = self._ledger(game, directory)
        target = self._module_key(backup.name)
        plan = Plan(game, directory, "module", None, ledger)
        if target in ledger["entries"]:
            plan.blocked.append(f"{target}: owned by the active profile. Remove that profile first.")
        elif _current(backup.path) != backup.digest:
            plan.blocked.append(f"{target}: backup is missing or changed.")
        else:
            previous = _current(_target(directory, target))
            if previous != backup.digest:
                plan.changes.append(Change(target, previous, Payload(backup.path, backup.digest),
                                           "Restore" if previous else "Add"))
        return plan
