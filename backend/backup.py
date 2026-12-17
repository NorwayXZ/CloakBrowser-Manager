"""Full data backups (database, encryption key, browser profiles) and restore.

A full backup is a zip with:

* ``manifest.json`` – format version, creation time, profile count
* ``profiles.db``   – consistent SQLite snapshot (sqlite3 backup API)
* ``.secret_key``   – Fernet key; without it saved proxies/cookies can't be decrypted
* ``profiles/<id>/`` – Chrome user data dirs (cookies, history, local storage, tabs)
  minus caches Chrome rebuilds on its own

Restoring never deletes anything: the current database, key and profile folders
are moved to ``backups/before-restore-<time>/`` first.

Startup also keeps rotating database snapshots in ``backups/auto/``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO

logger = logging.getLogger(__name__)

BACKUP_FORMAT = 1
MANIFEST_NAME = "manifest.json"
DB_NAME = "profiles.db"
KEY_NAME = ".secret_key"
PROFILES_DIR = "profiles"
AUTO_SNAPSHOTS_KEPT = 10

# Optional origin tag after the prefix: automatic backups and the backup taken
# right before a one-click update are pruned separately from manual ones.
FULL_BACKUP_RE = re.compile(r"^CloakBrowser-backup-(?:(auto|pre-update)-)?\d{8}-\d{6}(-\d+)?\.zip$")
BACKUP_ORIGINS = ("auto", "pre-update")
AUTO_SNAPSHOT_RE = re.compile(r"^profiles-\d{8}-\d{6}(-\d+)?\.db$")

# Directory names inside a browser user data dir that are pure rebuildable caches.
_SKIPPED_DIRS = frozenset({
    "Cache",
    "cache",
    "Cache_Data",
    "Code Cache",
    "Media Cache",
    "Application Cache",
    "CacheStorage",
    "ScriptCache",
    "NetworkCache",
    "GPUCache",
    "DawnCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "GraphiteDawnCache",
    "GrShaderCache",
    "ShaderCache",
    "GPUPersistentCache",
    "Safe Browsing",
    "WasmTtsEngine",
    "CertificateRevocation",
    "segmentation_platform",
    "blob_storage",
    "ActorSafetyLists",
    "BrowserMetrics",
    "component_crx_cache",
    "extensions_crx_cache",
    "Crashpad",
    "optimization_guide_model_store",
    "OptimizationHints",
    "OnDeviceHeadSuggestModel",
})
# Per-process lock files and ephemeral proxy logs; never archive them.
_SKIPPED_FILES = frozenset({
    "SingletonLock",
    "SingletonSocket",
    "SingletonCookie",
    "RunningChromeVersion",
    "lockfile",
    "LOCK",
    "xray.log",
})
_SKIPPED_FILE_PREFIXES = ("BrowserMetrics",)


class BackupError(RuntimeError):
    """A backup could not be created or restored safely."""


@dataclass(frozen=True)
class BackupFile:
    name: str
    kind: str  # "full" | "auto"
    size: int
    created_at: float


def backups_dir(data_dir: Path) -> Path:
    return data_dir / "backups"


def full_backups_dir(data_dir: Path) -> Path:
    return backups_dir(data_dir) / "full"


def auto_snapshots_dir(data_dir: Path) -> Path:
    return backups_dir(data_dir) / "auto"


def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _unique_path(directory: Path, stem: str, suffix: str) -> Path:
    candidate = directory / f"{stem}{suffix}"
    counter = 1
    while candidate.exists():
        candidate = directory / f"{stem}-{counter}{suffix}"
        counter += 1
    return candidate


_CRITICAL_PROFILE_FILES = frozenset({"Cookies", "Preferences", "Local State"})


def _sqlite_ro_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def _replace_with_retry(src: Path, dst: Path, *, attempts: int = 5, delay: float = 0.05) -> None:
    """Atomically replace ``dst`` with ``src``, tolerating brief Windows AV scan locks."""
    for attempt in range(attempts):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if attempt >= attempts - 1:
                raise
            time.sleep(delay)


def _write_archive_file(archive: zipfile.ZipFile, path: Path, arcname: str) -> None:
    """Write ``path`` into ``archive``, retrying or skipping transient Windows locks on non-core files."""
    for attempt in range(3):
        try:
            archive.write(path, arcname)
            return
        except FileNotFoundError:
            return
        except PermissionError as exc:
            if attempt < 2:
                time.sleep(0.05)
                continue
            if path.name in _CRITICAL_PROFILE_FILES:
                raise BackupError(
                    f"核心登录数据文件 {path.name} 仍被系统或浏览器占用，请关闭所有浏览器后重试。"
                ) from exc
            logger.warning("Skipping transiently locked profile file during backup: %s (%s)", path, exc)
            return


def _snapshot_sqlite(source: Path, target: Path) -> None:
    """Copy a live WAL database consistently into a standalone DELETE-journal snapshot."""
    src = sqlite3.connect(_sqlite_ro_uri(source), uri=True)
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()


def _should_skip(relative: PurePosixPath, is_dir: bool) -> bool:
    name = relative.name
    if is_dir:
        return name in _SKIPPED_DIRS or name.startswith(_SKIPPED_FILE_PREFIXES)
    return name in _SKIPPED_FILES or name.startswith(_SKIPPED_FILE_PREFIXES)


def _should_skip_archive_member(member: PurePosixPath) -> bool:
    """Whether an entry inside an existing full backup zip is a pure cache file."""
    if len(member.parts) < 3 or member.parts[0] != PROFILES_DIR:
        return False
    rel = PurePosixPath(*member.parts[2:])
    for dir_part in rel.parts[:-1]:
        if _should_skip(PurePosixPath(dir_part), True):
            return True
    return _should_skip(rel, False)


def slim_backup_archive(zip_path: Path) -> tuple[int, int]:
    """Losslessly strip pure browser cache entries from an existing full backup zip.

    Writes to a sibling ``.slim.partial`` archive, verifies that ``manifest.json``
    and ``profiles.db`` remain intact, preserves original modification time and
    ``0600`` permissions, then atomically replaces ``zip_path``.
    """
    before_size = zip_path.stat().st_size
    orig_stat = zip_path.stat()
    partial = zip_path.with_suffix(".zip.slim.partial")
    removed_entries = 0
    try:
        with zipfile.ZipFile(zip_path, "r") as src_zf:
            infos = src_zf.infolist()
            to_drop = [
                info for info in infos
                if not info.is_dir()
                and (m := _safe_member(info.filename)) is not None
                and _should_skip_archive_member(m)
            ]
            if not to_drop:
                return before_size, before_size
            with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as dst_zf:
                for info in infos:
                    if info.is_dir():
                        continue
                    member = _safe_member(info.filename)
                    if member is not None and _should_skip_archive_member(member):
                        removed_entries += 1
                        continue
                    data = src_zf.read(info.filename)
                    cloned = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                    cloned.compress_type = zipfile.ZIP_DEFLATED
                    cloned.external_attr = info.external_attr
                    dst_zf.writestr(cloned, data)
        if removed_entries == 0:
            partial.unlink(missing_ok=True)
            return before_size, before_size
        with zipfile.ZipFile(partial, "r") as verify_zf:
            names = set(verify_zf.namelist())
            if MANIFEST_NAME not in names or DB_NAME not in names:
                raise BackupError("瘦身校验未通过：缺少核心数据库或清单文件")
        with suppress(OSError):
            os.chmod(partial, 0o600)
        os.utime(partial, (orig_stat.st_atime, orig_stat.st_mtime))
        _replace_with_retry(partial, zip_path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return before_size, zip_path.stat().st_size


def _iter_profile_files(profiles_root: Path):
    for root, dirs, files in os.walk(profiles_root):
        root_path = Path(root)
        rel_root = PurePosixPath(root_path.relative_to(profiles_root).as_posix())
        dirs[:] = sorted(d for d in dirs if not _should_skip(rel_root / d, True))
        for filename in sorted(files):
            path = root_path / filename
            if path.is_symlink() or _should_skip(rel_root / filename, False):
                continue
            yield path, rel_root / filename


def _profile_ids(db_path: Path) -> list[str]:
    conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True)
    try:
        return [row[0] for row in conn.execute("SELECT id FROM profiles")]
    finally:
        conn.close()


def backup_origin(name: str) -> str:
    """"manual", "auto" or "pre-update" for a full backup file name."""
    match = FULL_BACKUP_RE.match(name)
    return (match.group(1) if match else None) or "manual"


def prune_backups(directory: Path, origin: str, keep: int) -> list[Path]:
    """Delete all but the newest ``keep`` backups of one origin; others are untouched."""
    if origin not in BACKUP_ORIGINS or not directory.is_dir():
        return []
    matching = sorted(
        (p for p in directory.iterdir() if p.is_file() and backup_origin(p.name) == origin and FULL_BACKUP_RE.match(p.name)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed = matching[max(keep, 1):]
    for old in removed:
        old.unlink(missing_ok=True)
    return removed


def create_full_backup(data_dir: Path, app_version: str | None = None, origin: str | None = None) -> Path:
    """Write a full backup zip into ``backups/full`` and return its path."""
    if origin is not None and origin not in BACKUP_ORIGINS:
        raise ValueError(f"unknown backup origin: {origin}")
    db_path = data_dir / DB_NAME
    if not db_path.is_file():
        raise BackupError("还没有画像数据库，暂时没有可以备份的数据。")

    target_dir = full_backups_dir(data_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    tag = f"{origin}-" if origin else ""
    target = _unique_path(target_dir, f"CloakBrowser-backup-{tag}{_timestamp()}", ".zip")
    partial = target.with_suffix(".zip.partial")

    with tempfile.TemporaryDirectory(prefix="cbm-backup-") as tmp:
        snapshot = Path(tmp) / DB_NAME
        _snapshot_sqlite(db_path, snapshot)
        profile_ids = _profile_ids(snapshot)
        manifest = {
            "format": BACKUP_FORMAT,
            "app": "CloakBrowser Manager",
            "app_version": app_version,
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "profiles": len(profile_ids),
        }
        try:
            with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                archive.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2))
                archive.write(snapshot, DB_NAME)
                key = data_dir / KEY_NAME
                if key.is_file():
                    archive.write(key, KEY_NAME)
                profiles_root = data_dir / PROFILES_DIR
                for profile_id in profile_ids:
                    profile_dir = profiles_root / profile_id
                    if not profile_dir.is_dir():
                        continue
                    for path, relative in _iter_profile_files(profile_dir):
                        _write_archive_file(archive, path, f"{PROFILES_DIR}/{profile_id}/{relative}")
            with suppress(OSError):
                os.chmod(partial, 0o600)
            _replace_with_retry(partial, target)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
    return target


def snapshot_database(data_dir: Path, keep: int = AUTO_SNAPSHOTS_KEPT) -> Path | None:
    """Keep a rotating copy of profiles.db; called on every Manager start."""
    db_path = data_dir / DB_NAME
    if not db_path.is_file():
        return None
    target_dir = auto_snapshots_dir(data_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = _unique_path(target_dir, f"profiles-{_timestamp()}", ".db")
    _snapshot_sqlite(db_path, target)
    os.chmod(target, 0o600)
    snapshots = sorted(
        (p for p in target_dir.iterdir() if AUTO_SNAPSHOT_RE.match(p.name)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in snapshots[keep:]:
        old.unlink(missing_ok=True)
        Path(f"{old}-wal").unlink(missing_ok=True)
        Path(f"{old}-shm").unlink(missing_ok=True)
    return target


def list_backups(data_dir: Path) -> list[BackupFile]:
    found: list[BackupFile] = []
    for kind, directory, pattern in (
        ("full", full_backups_dir(data_dir), FULL_BACKUP_RE),
        ("auto", auto_snapshots_dir(data_dir), AUTO_SNAPSHOT_RE),
    ):
        if not directory.is_dir():
            continue
        for path in directory.iterdir():
            if path.is_file() and pattern.match(path.name):
                stat = path.stat()
                found.append(BackupFile(path.name, kind, stat.st_size, stat.st_mtime))
    return sorted(found, key=lambda item: item.created_at, reverse=True)


def resolve_backup(data_dir: Path, kind: str, name: str) -> Path:
    """Map a listed backup name to its path, rejecting anything else."""
    if kind == "full" and FULL_BACKUP_RE.match(name):
        path = full_backups_dir(data_dir) / name
    elif kind == "auto" and AUTO_SNAPSHOT_RE.match(name):
        path = auto_snapshots_dir(data_dir) / name
    else:
        raise BackupError("备份文件名无效。")
    if not path.is_file():
        raise BackupError("找不到这个备份文件。")
    return path


def _validate_sqlite(path: Path) -> None:
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(path), uri=True)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            result = conn.execute("PRAGMA integrity_check").fetchone()
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise BackupError("备份里的数据库已损坏，无法恢复。") from exc
    if "profiles" not in tables or not result or result[0] != "ok":
        raise BackupError("备份里的数据库不完整，无法恢复。")


def _safe_member(name: str) -> PurePosixPath | None:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or not path.parts or "\\" in name:
        return None
    return path


def _set_profile_paths(db_path: Path, profiles_root: Path) -> None:
    """Point every profile at this machine's data directory."""
    conn = sqlite3.connect(str(db_path))
    try:
        ids = [row[0] for row in conn.execute("SELECT id FROM profiles")]
        for profile_id in ids:
            conn.execute(
                "UPDATE profiles SET user_data_dir = ? WHERE id = ?",
                (str(profiles_root / profile_id), profile_id),
            )
        conn.commit()
    finally:
        conn.close()


def _move_current_data_aside(data_dir: Path, *, include_profiles: bool) -> Path:
    holding = _unique_path(backups_dir(data_dir), f"before-restore-{_timestamp()}", "")
    holding.mkdir(parents=True)
    names = [DB_NAME, f"{DB_NAME}-wal", f"{DB_NAME}-shm", KEY_NAME]
    if include_profiles:
        names.append(PROFILES_DIR)
    for name in names:
        current = data_dir / name
        if current.exists():
            shutil.move(str(current), str(holding / name))
    return holding


def restore_full_backup(data_dir: Path, archive_file: Path | BinaryIO) -> dict:
    """Replace the current data with a full backup. Caller ensures no browser runs."""
    try:
        archive = zipfile.ZipFile(archive_file)
    except zipfile.BadZipFile as exc:
        raise BackupError("这不是有效的完整备份文件（.zip）。") from exc

    with archive, tempfile.TemporaryDirectory(prefix="cbm-restore-", dir=data_dir) as tmp:
        staging = Path(tmp)
        try:
            manifest = json.loads(archive.read(MANIFEST_NAME))
        except (KeyError, ValueError) as exc:
            raise BackupError("备份文件缺少说明信息，可能不是 CloakBrowser Manager 的完整备份。") from exc
        if manifest.get("format") != BACKUP_FORMAT:
            raise BackupError("备份文件版本不受支持，请升级 Manager 后再恢复。")

        for info in archive.infolist():
            member = _safe_member(info.filename)
            if member is None:
                raise BackupError(f"备份文件包含不安全的路径：{info.filename}")
            if info.is_dir():
                continue
            if member.parts[0] not in {MANIFEST_NAME, DB_NAME, KEY_NAME, PROFILES_DIR}:
                continue
            destination = staging.joinpath(*member.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as src, open(destination, "wb") as dst:
                shutil.copyfileobj(src, dst)

        staged_db = staging / DB_NAME
        if not staged_db.is_file():
            raise BackupError("备份文件里没有画像数据库。")
        _validate_sqlite(staged_db)
        _set_profile_paths(staged_db, data_dir / PROFILES_DIR)

        holding = _move_current_data_aside(data_dir, include_profiles=True)
        shutil.move(str(staged_db), str(data_dir / DB_NAME))
        if (staging / KEY_NAME).is_file():
            shutil.move(str(staging / KEY_NAME), str(data_dir / KEY_NAME))
            os.chmod(data_dir / KEY_NAME, 0o600)
        if (staging / PROFILES_DIR).is_dir():
            shutil.move(str(staging / PROFILES_DIR), str(data_dir / PROFILES_DIR))
        else:
            (data_dir / PROFILES_DIR).mkdir(exist_ok=True)

    return {
        "profiles": int(manifest.get("profiles") or 0),
        "created_at": manifest.get("created_at"),
        "previous_data": str(holding),
    }


def restore_database_snapshot(data_dir: Path, snapshot: Path) -> dict:
    """Roll profiles.db back to an automatic snapshot; profile folders stay as they are."""
    _validate_sqlite(snapshot)
    with tempfile.TemporaryDirectory(prefix="cbm-restore-", dir=data_dir) as tmp:
        staged = Path(tmp) / DB_NAME
        shutil.copy2(snapshot, staged)
        _set_profile_paths(staged, data_dir / PROFILES_DIR)
        holding = _move_current_data_aside(data_dir, include_profiles=False)
        key_backup = holding / KEY_NAME
        if key_backup.exists():
            # The snapshot was written with the same key; keep using it.
            shutil.copy2(key_backup, data_dir / KEY_NAME)
        shutil.move(str(staged), str(data_dir / DB_NAME))
    return {"previous_data": str(holding)}


def describe(item: BackupFile) -> dict:
    return {
        "name": item.name,
        "kind": item.kind,
        "origin": backup_origin(item.name) if item.kind == "full" else "snapshot",
        "size": item.size,
        "created_at": datetime.fromtimestamp(item.created_at).astimezone().isoformat(timespec="seconds"),
    }

