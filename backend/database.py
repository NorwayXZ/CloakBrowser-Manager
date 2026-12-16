"""SQLite database operations for browser profiles."""

from __future__ import annotations

import datetime
import json
import logging
import random
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .runtime import resolve_runtime
from .secrets_crypto import decrypt_value, encrypt_json, decrypt_json, encrypt_value

logger = logging.getLogger(__name__)

RUNTIME = resolve_runtime()
DATA_DIR = RUNTIME.data_dir
DB_PATH = DATA_DIR / "profiles.db"
CONFIGURATION_SCHEMA_VERSION = 1
# Version of the database layout this program writes. Migrations are still the
# idempotent ALTER TABLEs in init_db; this number only lets a program notice
# that the data was last written by a newer one (a downgrade), whose layout it
# cannot be sure to read. Raise it whenever a migration is added.
SCHEMA_VERSION = 4
SETTING_SCHEMA_VERSION = "db.schema_version"
CONFIGURATION_PROFILE_FIELDS = (
    "name", "browser_engine", "kernel_version", "device_profile", "fingerprint_seed", "proxy", "proxy_connection_mode", "relay_id", "proxy_id", "timezone", "locale", "platform",
    "user_agent", "screen_width", "screen_height", "gpu_vendor", "gpu_renderer", "hardware_concurrency",
    "device_memory", "humanize", "human_preset", "headless", "geoip", "clipboard_sync", "auto_launch",
    "color_scheme", "group_name", "account_platform", "cookies_json", "startup_urls", "launch_args",
    "fingerprint_options", "notes", "tags", "disposable",
    "warmup_enabled", "warmup_daily_max", "warmup_targets", "warmup_persona",
    "evolution_enabled", "evolution_interval_hours",
)


_WAL_INITIALIZED_PATHS: set[str] = set()


@contextmanager
def get_db():
    db_file = str(DB_PATH)
    conn = sqlite3.connect(db_file, timeout=15.0)
    conn.row_factory = sqlite3.Row
    if db_file not in _WAL_INITIALIZED_PATHS:
        conn.execute("PRAGMA journal_mode=WAL")
        _WAL_INITIALIZED_PATHS.add(db_file)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
    finally:
        conn.close()


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    _WAL_INITIALIZED_PATHS.discard(str(DB_PATH))
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS profiles (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                browser_engine TEXT DEFAULT 'auto',
                device_profile TEXT,
                fingerprint_seed INTEGER NOT NULL,
                proxy TEXT,
                timezone TEXT,
                locale TEXT,
                platform TEXT DEFAULT 'windows',
                user_agent TEXT,
                screen_width INTEGER DEFAULT 1920,
                screen_height INTEGER DEFAULT 1080,
                gpu_vendor TEXT,
                gpu_renderer TEXT,
                hardware_concurrency INTEGER,
                device_memory INTEGER,
                humanize BOOLEAN DEFAULT 1,
                human_preset TEXT DEFAULT 'default',
                headless BOOLEAN DEFAULT 0,
                geoip BOOLEAN DEFAULT 0,
                clipboard_sync BOOLEAN DEFAULT 1,
                auto_launch BOOLEAN DEFAULT 0,
                color_scheme TEXT,
                group_name TEXT DEFAULT '未分组',
                account_platform TEXT,
                cookies_json TEXT,
                startup_urls TEXT DEFAULT '[]',
                launch_args TEXT DEFAULT '[]',
                fingerprint_options_json TEXT,
                last_opened_at TEXT,
                last_edited_at TEXT,
                proxy_geo_json TEXT,
                deleted_at TEXT,
                notes TEXT,
                user_data_dir TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS profile_groups (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                color TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS relay_nodes (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                proxy TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS proxy_presets (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                proxy TEXT NOT NULL,
                mode TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS profile_tags (
                profile_id TEXT REFERENCES profiles(id) ON DELETE CASCADE,
                tag TEXT NOT NULL,
                color TEXT,
                PRIMARY KEY (profile_id, tag)
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS warmup_runs (
                id TEXT PRIMARY KEY,
                profile_id TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                duration_s REAL,
                pages_visited INTEGER DEFAULT 0,
                status TEXT NOT NULL,
                reason TEXT,
                detail_json TEXT
            );

            CREATE TABLE IF NOT EXISTS warmup_scripts (
                id TEXT PRIMARY KEY,
                profile_id TEXT NOT NULL,
                batch_id TEXT NOT NULL,
                position INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'llm',
                model TEXT,
                persona TEXT,
                theme TEXT,
                intents_json TEXT,
                steps_json TEXT,
                status TEXT NOT NULL DEFAULT 'draft'
            );

            CREATE TABLE IF NOT EXISTS evolution_proposals (
                id TEXT PRIMARY KEY,
                profile_id TEXT NOT NULL,
                profile_name TEXT,
                knob TEXT NOT NULL,
                label TEXT,
                from_value TEXT,
                to_value TEXT,
                targets_json TEXT,
                evidence_json TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                decided_at TEXT
            );

            CREATE TABLE IF NOT EXISTS evolution_logs (
                id TEXT PRIMARY KEY,
                profile_id TEXT,
                profile_name TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                trigger TEXT,
                outcome TEXT,
                summary TEXT,
                detail_json TEXT
            );

            CREATE TABLE IF NOT EXISTS mail_addresses (
                address TEXT PRIMARY KEY,
                profile_id TEXT,
                created_at TEXT NOT NULL,
                last_delivered_id INTEGER NOT NULL DEFAULT 0
            );

            -- Credentials an agent created for a sign-up (backend/vault.py). The password is
            -- encrypted and only ever leaves the Manager through the panel's explicit "reveal"
            -- or as a {{vault:<id>.password}} reference resolved while typing.
            CREATE TABLE IF NOT EXISTS vault_entries (
                id TEXT PRIMARY KEY,
                profile_id TEXT NOT NULL,
                site TEXT NOT NULL,
                username TEXT,
                email TEXT,
                password_enc TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new',
                notes TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_vault_profile ON vault_entries(profile_id);

            CREATE TABLE IF NOT EXISTS mcp_audit_log (
                id TEXT PRIMARY KEY,
                ts TEXT NOT NULL,
                client_name TEXT,
                client_version TEXT,
                tool TEXT NOT NULL,
                args_summary TEXT,
                ok INTEGER NOT NULL DEFAULT 0,
                reason TEXT,
                duration_ms INTEGER
            );
        """)
        conn.commit()

        # Migrations for existing databases
        cols = {row[1] for row in conn.execute("PRAGMA table_info(profiles)").fetchall()}
        if "clipboard_sync" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN clipboard_sync BOOLEAN DEFAULT 1")
            conn.commit()
        if "launch_args" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN launch_args TEXT DEFAULT '[]'")
            conn.commit()
        if "proxy_id" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN proxy_id TEXT")
            conn.commit()
        preset_cols = {row["name"] for row in conn.execute("PRAGMA table_info(proxy_presets)")}
        if "rotation_config" not in preset_cols:
            conn.execute("ALTER TABLE proxy_presets ADD COLUMN rotation_config TEXT")
            conn.commit()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS proxy_rotation_jobs (
                id TEXT PRIMARY KEY, proxy_id TEXT NOT NULL, profile_id TEXT,
                rotation_key TEXT NOT NULL, request_id TEXT NOT NULL,
                state TEXT NOT NULL, created_at REAL NOT NULL, attempted_at REAL,
                result_json TEXT NOT NULL DEFAULT '{}',
                UNIQUE(proxy_id, request_id)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS active_proxy_rotation ON proxy_rotation_jobs(rotation_key)
                WHERE state IN ('queued','running');
            CREATE TABLE IF NOT EXISTS proxy_rotation_requests (
                proxy_id TEXT NOT NULL, request_id TEXT NOT NULL, profile_id TEXT,
                job_id TEXT NOT NULL, PRIMARY KEY(proxy_id, request_id)
            );
        """)
        if "proxy_connection_mode" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN proxy_connection_mode TEXT NOT NULL DEFAULT 'direct'")
            conn.commit()
        if "relay_id" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN relay_id TEXT")
            conn.commit()
        if "auto_launch" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN auto_launch BOOLEAN DEFAULT 0")
            conn.commit()
        if "browser_engine" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN browser_engine TEXT DEFAULT 'auto'")
            conn.commit()
        if "device_profile" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN device_profile TEXT")
            conn.commit()
        if "group_name" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN group_name TEXT DEFAULT '未分组'")
            conn.commit()
        if "account_platform" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN account_platform TEXT")
            conn.commit()
        if "cookies_json" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN cookies_json TEXT")
            conn.commit()
        if "startup_urls" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN startup_urls TEXT DEFAULT '[]'")
            conn.commit()
        if "last_opened_at" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN last_opened_at TEXT")
            conn.commit()
        if "proxy_geo_json" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN proxy_geo_json TEXT")
            conn.commit()
        if "deleted_at" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN deleted_at TEXT")
            conn.commit()
        if "device_memory" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN device_memory INTEGER")
            conn.commit()
        if "last_exit_at" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN last_exit_at TEXT")
            conn.commit()
        if "last_exit_reason" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN last_exit_reason TEXT")
            conn.commit()
        if "fingerprint_options_json" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN fingerprint_options_json TEXT")
            conn.commit()
        if "disposable" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN disposable INTEGER DEFAULT 0")
            conn.commit()
        if "warmup_enabled" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN warmup_enabled INTEGER DEFAULT 0")
            conn.commit()
        if "warmup_daily_max" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN warmup_daily_max INTEGER DEFAULT 1")
            conn.commit()
        if "warmup_targets" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN warmup_targets TEXT DEFAULT '[]'")
            conn.commit()
        if "warmup_persona" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN warmup_persona TEXT")
            conn.commit()
        if "evolution_enabled" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN evolution_enabled INTEGER DEFAULT 0")
            conn.commit()
        if "evolution_interval_hours" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN evolution_interval_hours INTEGER DEFAULT 24")
            conn.commit()
        if "kernel_version" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN kernel_version TEXT")
            conn.commit()
        if "last_edited_at" not in cols:
            conn.execute("ALTER TABLE profiles ADD COLUMN last_edited_at TEXT")
            conn.execute(
                """
                UPDATE profiles
                SET last_edited_at = updated_at
                WHERE last_edited_at IS NULL
                  AND updated_at IS NOT NULL
                  AND updated_at != created_at
                  AND (last_exit_at IS NULL OR substr(updated_at, 1, 19) != substr(last_exit_at, 1, 19))
                  AND (last_opened_at IS NULL OR substr(updated_at, 1, 19) != substr(last_opened_at, 1, 19))
                """
            )
            conn.commit()

        # Backfill kernel_version for pre-existing CloakBrowser profiles from
        # Chromium's on-disk "Last Version" file so automatic kernel updates
        # only apply to newly created profiles while old profiles keep their
        # original kernel, TLS/UA fingerprint, and OS-encrypted Cookies.
        from .cloak_runtime import read_profile_last_version, resolve_cached_kernel_binary

        unpinned_rows = conn.execute(
            """SELECT id, user_data_dir FROM profiles
               WHERE kernel_version IS NULL
                 AND (browser_engine IS NULL OR browser_engine NOT IN ('system_chrome', 'webkit'))"""
        ).fetchall()
        backfilled = 0
        for row in unpinned_rows:
            last_ver = read_profile_last_version(row["user_data_dir"])
            if not last_ver:
                continue
            _, resolved_ver = resolve_cached_kernel_binary(last_ver)
            conn.execute(
                "UPDATE profiles SET kernel_version = ? WHERE id = ?",
                (resolved_ver or last_ver, row["id"]),
            )
            backfilled += 1
        if backfilled:
            conn.commit()

        # Older releases stored Retina panel pixels instead of the logical CSS
        # screen dimensions exposed by Chromium. Upgrade only known legacy
        # values so existing profiles keep their identity and user data.
        legacy_screen_migrations = (
            ("mbp_14_%", 3024, 1964, 1512, 982),
            ("mbp_16_%", 3456, 2234, 1728, 1117),
            ("mba_13_m1_%", 2560, 1600, 1440, 900),
            ("mba_13_%", 2560, 1664, 1470, 956),
            ("mba_15_%", 2880, 1864, 1710, 1107),
            ("imac_24_%", 4480, 2520, 2240, 1260),
        )
        for pattern, old_width, old_height, new_width, new_height in legacy_screen_migrations:
            conn.execute(
                """UPDATE profiles
                   SET screen_width = ?, screen_height = ?
                   WHERE device_profile LIKE ? AND screen_width = ? AND screen_height = ?""",
                (new_width, new_height, pattern, old_width, old_height),
            )
        conn.execute(
            """UPDATE profiles
               SET device_memory = 8
               WHERE device_memory IS NULL
                 AND browser_engine = 'cloakbrowser'
                 AND platform != 'ios'
                 AND device_profile IS NOT NULL
                 AND device_profile != 'native_macos'
                 AND device_profile != 'native_windows'"""
        )
        conn.commit()
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)
        ).isoformat()
        expired = conn.execute(
            "SELECT user_data_dir FROM profiles WHERE deleted_at IS NOT NULL AND deleted_at < ?",
            (cutoff,),
        ).fetchall()
        conn.execute("DELETE FROM profiles WHERE deleted_at IS NOT NULL AND deleted_at < ?", (cutoff,))
        conn.commit()
    _stamp_schema_version()
    for row in expired:
        shutil.rmtree(Path(row["user_data_dir"]), ignore_errors=True)


def stored_schema_version() -> int | None:
    """The layout version last written to this database, or None for data from before versions."""
    raw = get_setting(SETTING_SCHEMA_VERSION)
    try:
        return int(raw) if raw is not None else None
    except ValueError:
        return None


def data_is_newer_than_program() -> bool:
    stored = stored_schema_version()
    return stored is not None and stored > SCHEMA_VERSION


def _stamp_schema_version() -> None:
    """Record this program's layout version, never lowering one a newer program wrote."""
    stored = stored_schema_version()
    if stored is not None and stored > SCHEMA_VERSION:
        logger.warning(
            "Database layout version %s is newer than this program supports (%s); "
            "it was last used by a newer release. Update the app to avoid losing data.",
            stored, SCHEMA_VERSION,
        )
        return
    if stored != SCHEMA_VERSION:
        set_setting(SETTING_SCHEMA_VERSION, str(SCHEMA_VERSION))


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _load_json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


def _dump_json_dict(value: dict[str, Any] | None) -> str | None:
    return json.dumps(value) if value else None


def _load_json_dict(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def get_setting(key: str) -> str | None:
    with get_db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def get_settings_by_prefix(prefix: str) -> dict[str, str]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT key, value FROM settings WHERE key LIKE ?",
            (f"{prefix}%",),
        ).fetchall()
        return {str(row["key"]): str(row["value"]) for row in rows if row["value"] is not None}


def set_setting(key: str, value: str) -> None:
    now = _now()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (key, value, now),
        )
        conn.commit()


def delete_setting(key: str) -> None:
    with get_db() as conn:
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        conn.commit()


# ── MCP bridge audit ─────────────────────────────────────────────────────────
# One row per tool call the stdio MCP bridge dispatches. The bridge reports
# after each call; args arrive pre-summarised/redacted by the bridge (see
# backend/mcp_server.py summarize_args) and are stored verbatim as JSON.


def record_mcp_audit(
    *,
    client_name: str | None = None,
    client_version: str | None = None,
    tool: str,
    args_summary: dict[str, Any] | None = None,
    ok: bool = False,
    reason: str | None = None,
    duration_ms: int | None = None,
) -> str:
    audit_id = uuid.uuid4().hex
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO mcp_audit_log
                (id, ts, client_name, client_version, tool, args_summary, ok, reason, duration_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                audit_id,
                _now(),
                client_name,
                client_version,
                tool,
                json.dumps(args_summary, ensure_ascii=False) if args_summary else None,
                1 if ok else 0,
                reason,
                duration_ms,
            ),
        )
        conn.commit()
    return audit_id


def list_mcp_audit(limit: int = 100) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM mcp_audit_log ORDER BY ts DESC, rowid DESC LIMIT ?",
            (max(1, min(int(limit), 1000)),),
        ).fetchall()
    entries = []
    for row in rows:
        entry = dict(row)
        entry["args_summary"] = _load_json_dict(entry.pop("args_summary", None)) or {}
        entry["ok"] = bool(entry["ok"])
        entries.append(entry)
    return entries


# ── Credential vault ─────────────────────────────────────────────────────────


def _vault_row(row: sqlite3.Row, *, with_password: bool = False) -> dict[str, Any]:
    entry = dict(row)
    password = decrypt_value(entry.pop("password_enc", None))
    if with_password:
        entry["password"] = password
    return entry


def create_vault_entry(
    *, profile_id: str, site: str, username: str | None, email: str | None, password: str,
    notes: str | None = None,
) -> dict[str, Any]:
    entry_id = uuid.uuid4().hex[:16]
    now = _now()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO vault_entries
                (id, profile_id, site, username, email, password_enc, status, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'new', ?, ?, ?)
            """,
            (entry_id, profile_id, site, username, email, encrypt_value(password), notes, now, now),
        )
        conn.commit()
    return get_vault_entry(entry_id)  # type: ignore[return-value]


def get_vault_entry(entry_id: str, *, with_password: bool = False) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM vault_entries WHERE id = ?", (entry_id,)).fetchone()
    return _vault_row(row, with_password=with_password) if row else None


def list_vault_entries(profile_id: str | None = None, *, with_password: bool = False) -> list[dict[str, Any]]:
    with get_db() as conn:
        if profile_id is None:
            rows = conn.execute("SELECT * FROM vault_entries ORDER BY created_at DESC, rowid DESC").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM vault_entries WHERE profile_id = ? ORDER BY created_at DESC, rowid DESC", (profile_id,)
            ).fetchall()
    return [_vault_row(row, with_password=with_password) for row in rows]


def count_vault_entries_since(since_iso: str) -> int:
    with get_db() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM vault_entries WHERE created_at >= ?", (since_iso,)).fetchone()
    return int(row["n"])


def update_vault_entry(entry_id: str, *, status: str | None = None, notes: str | None = None) -> dict[str, Any] | None:
    fields, values = [], []
    if status is not None:
        fields.append("status = ?")
        values.append(status)
    if notes is not None:
        fields.append("notes = ?")
        values.append(notes)
    if fields:
        fields.append("updated_at = ?")
        values.append(_now())
        with get_db() as conn:
            conn.execute(f"UPDATE vault_entries SET {', '.join(fields)} WHERE id = ?", (*values, entry_id))
            conn.commit()
    return get_vault_entry(entry_id)


def delete_vault_entry(entry_id: str) -> bool:
    with get_db() as conn:
        cursor = conn.execute("DELETE FROM vault_entries WHERE id = ?", (entry_id,))
        conn.commit()
    return cursor.rowcount > 0


def export_configuration() -> dict[str, Any]:
    """Export portable Manager metadata without copying Chromium user-data files."""
    profiles = []
    for profile in [*list_profiles(), *list_deleted_profiles()]:
        item = {key: profile.get(key) for key in CONFIGURATION_PROFILE_FIELDS}
        item["source_id"] = profile.get("id")
        item["deleted"] = bool(profile.get("deleted_at"))
        profiles.append(item)
    return {
        "format": "cloakbrowser-manager-configuration",
        "schema_version": CONFIGURATION_SCHEMA_VERSION,
        "exported_at": _now(),
        "includes_browser_user_data": False,
        "profiles": profiles,
        "groups": list_groups(),
        "proxy_presets": [{**p, "rotation_settings": get_proxy_rotation_settings(p["id"])} for p in list_proxy_presets()],
        "relay_nodes": list_relay_nodes(),
    }


def import_configuration(payload: dict[str, Any]) -> dict[str, int]:
    """Import a configuration backup as new local records."""
    if payload.get("format") != "cloakbrowser-manager-configuration":
        raise ValueError("不是 CloakBrowser Manager 配置备份文件")
    if payload.get("schema_version") != CONFIGURATION_SCHEMA_VERSION:
        raise ValueError("配置备份版本不受支持")

    groups = payload.get("groups")
    presets = payload.get("proxy_presets")
    profiles = payload.get("profiles")
    if not isinstance(groups, list) or not isinstance(presets, list) or not isinstance(profiles, list):
        raise ValueError("配置备份内容不完整")

    relay_rows = payload.get("relay_nodes", [])
    if not isinstance(relay_rows, list):
        raise ValueError("中转服务器备份格式无效")
    relay_sources = {item.get("id"): item for item in relay_rows if isinstance(item, dict) and item.get("id")}
    from .xray_runtime import validate_relay_link, socks5_outbound
    for item in relay_sources.values():
        if not str(item.get("name", "")).strip():
            raise ValueError("中转服务器缺少名称")
        validate_relay_link(str(item.get("proxy", "")))
    for item in profiles:
        if isinstance(item, dict) and item.get("proxy_connection_mode") == "relay":
            if item.get("relay_id") not in relay_sources:
                raise ValueError("备份缺少环境使用的中转服务器，无法导入")
            socks5_outbound(str(item.get("proxy", "")))
    relay_ids = {}
    for old_id, item in relay_sources.items():
        relay_ids[old_id] = create_relay_node(str(item["name"]).strip(), str(item["proxy"]))["id"]

    existing_group_names = {item["name"] for item in list_groups()}
    imported_groups = 0
    for item in groups:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or name in existing_group_names:
            continue
        create_group(name, item.get("color"))
        existing_group_names.add(name)
        imported_groups += 1

    imported_presets = 0
    imported_proxy_ids = {}
    for item in presets:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        proxy = str(item.get("proxy") or "").strip()
        mode = str(item.get("mode") or "").strip()
        if not name or not proxy or not mode:
            continue
        preset = create_proxy_preset(name, proxy, mode)
        if item.get("id"): imported_proxy_ids[item["id"]] = preset["id"]
        if item.get("rotation_settings"): save_proxy_rotation_settings(preset["id"], item["rotation_settings"])
        imported_presets += 1

    imported_profiles = 0
    for item in profiles:
        if not isinstance(item, dict):
            continue
        values = {key: item.get(key) for key in CONFIGURATION_PROFILE_FIELDS if key in item}
        name = str(values.pop("name", "") or "").strip()
        if not name:
            continue
        seed = values.pop("fingerprint_seed", None)
        values["proxy_id"] = imported_proxy_ids.get(values.get("proxy_id"))
        if values.get("proxy_connection_mode") == "relay":
            values["relay_id"] = relay_ids[values["relay_id"]]
        created = create_profile(name=name, fingerprint_seed=seed, **values)
        if item.get("deleted"):
            delete_profile(created["id"])
        imported_profiles += 1

    return {
        "profiles": imported_profiles,
        "groups": imported_groups,
        "proxy_presets": imported_presets,
    }


def create_profile(
    name: str,
    fingerprint_seed: int | None = None,
    **fields: Any,
) -> dict[str, Any]:
    mode = fields.get("proxy_connection_mode", "direct")
    validate_profile_route(fields.get("proxy"), mode, fields.get("relay_id"))
    if mode == "direct":
        fields["relay_id"] = None
    fields["proxy_id"] = resolve_proxy_binding(fields.get("proxy"), fields.get("proxy_id"))
    profile_id = str(uuid.uuid4())
    seed = fingerprint_seed if fingerprint_seed is not None else random.randint(10000, 99999)
    user_data_dir = str(DATA_DIR / "profiles" / profile_id)
    now = _now()
    tags = fields.pop("tags", None) or []

    with get_db() as conn:
        conn.execute(
            """INSERT INTO profiles (
                id, name, browser_engine, kernel_version, device_profile, fingerprint_seed, proxy, proxy_connection_mode, relay_id, proxy_id, timezone, locale, platform,
                user_agent, screen_width, screen_height, gpu_vendor, gpu_renderer,
                hardware_concurrency, device_memory, humanize, human_preset, headless, geoip,
                clipboard_sync, auto_launch, color_scheme, group_name, account_platform,
                cookies_json, startup_urls, launch_args, fingerprint_options_json, notes, disposable,
                warmup_enabled, warmup_daily_max, warmup_targets, warmup_persona,
                evolution_enabled, evolution_interval_hours,
                user_data_dir, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                profile_id, name,
                fields.get("browser_engine", "auto"),
                fields.get("kernel_version"),
                fields.get("device_profile"),
                seed,
                encrypt_value(fields.get("proxy")),
                mode, fields.get("relay_id"), fields.get("proxy_id"),
                fields.get("timezone"),
                fields.get("locale"),
                fields.get("platform", "windows"),
                fields.get("user_agent"),
                fields.get("screen_width", 1920),
                fields.get("screen_height", 1080),
                fields.get("gpu_vendor"),
                fields.get("gpu_renderer"),
                fields.get("hardware_concurrency"),
                fields.get("device_memory"),
                fields.get("humanize", True),
                fields.get("human_preset", "default"),
                fields.get("headless", False),
                fields.get("geoip", False),
                fields.get("clipboard_sync", True),
                fields.get("auto_launch", False),
                fields.get("color_scheme"),
                (fields.get("group_name") or "").strip() or "未分组",
                fields.get("account_platform"),
                encrypt_value(fields.get("cookies_json")),
                json.dumps(fields.get("startup_urls") or []),
                json.dumps(fields.get("launch_args") or []),
                _dump_json_dict(fields.get("fingerprint_options")),
                fields.get("notes"),
                1 if fields.get("disposable") else 0,
                1 if fields.get("warmup_enabled") else 0,
                int(fields.get("warmup_daily_max") or 1),
                json.dumps(fields.get("warmup_targets") or []),
                fields.get("warmup_persona"),
                1 if fields.get("evolution_enabled") else 0,
                int(fields.get("evolution_interval_hours") or 24),
                user_data_dir, now, now,
            ),
        )
        for t in tags:
            conn.execute(
                "INSERT INTO profile_tags (profile_id, tag, color) VALUES (?, ?, ?)",
                (profile_id, t["tag"], t.get("color")),
            )
        conn.commit()

    return get_profile(profile_id)  # type: ignore[return-value]


def get_profile(profile_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        if not row:
            return None
        profile = dict(row)
        profile["startup_urls"] = _load_json_list(profile.get("startup_urls"))
        profile["launch_args"] = _load_json_list(profile.get("launch_args"))
        profile["proxy_geo"] = _load_json_dict(profile.get("proxy_geo_json"))
        profile["fingerprint_options"] = _load_json_dict(profile.get("fingerprint_options_json")) or {}
        profile["warmup_targets"] = _load_json_list(profile.get("warmup_targets"))
        profile["proxy"] = decrypt_value(profile.get("proxy"))
        profile["cookies_json"] = decrypt_value(profile.get("cookies_json"))
        tags = conn.execute(
            "SELECT tag, color FROM profile_tags WHERE profile_id = ?",
            (profile_id,),
        ).fetchall()
        profile["tags"] = [dict(t) for t in tags]
        return profile


def _hydrate_profile_dict(
    row: sqlite3.Row,
    *,
    tags: list[dict[str, Any]],
    relay_name: str | None,
) -> dict[str, Any]:
    profile = dict(row)
    profile["startup_urls"] = _load_json_list(profile.get("startup_urls"))
    profile["launch_args"] = _load_json_list(profile.get("launch_args"))
    profile["proxy_geo"] = _load_json_dict(profile.get("proxy_geo_json"))
    profile["fingerprint_options"] = _load_json_dict(profile.get("fingerprint_options_json")) or {}
    profile["warmup_targets"] = _load_json_list(profile.get("warmup_targets"))
    profile["proxy"] = decrypt_value(profile.get("proxy"))
    profile["cookies_json"] = decrypt_value(profile.get("cookies_json"))
    profile["relay_name"] = relay_name
    profile["tags"] = tags
    return profile


def _hydrate_profile(row: sqlite3.Row) -> dict[str, Any]:
    with get_db() as conn:
        tags = conn.execute(
            "SELECT tag, color FROM profile_tags WHERE profile_id = ?",
            (row["id"],),
        ).fetchall()
        relay = (
            conn.execute("SELECT name FROM relay_nodes WHERE id=?", (row["relay_id"],)).fetchone()
            if row["relay_id"]
            else None
        )
    return _hydrate_profile_dict(
        row,
        tags=[dict(t) for t in tags],
        relay_name=relay["name"] if relay else None,
    )


def _hydrate_profiles_batch(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    if not rows:
        return []
    tags_by_pid: dict[str, list[dict[str, Any]]] = {}
    for trow in conn.execute("SELECT profile_id, tag, color FROM profile_tags").fetchall():
        tags_by_pid.setdefault(trow["profile_id"], []).append(
            {"tag": trow["tag"], "color": trow["color"]}
        )
    relays_by_id: dict[str, str] = {}
    if any(row["relay_id"] for row in rows):
        for rrow in conn.execute("SELECT id, name FROM relay_nodes").fetchall():
            relays_by_id[rrow["id"]] = rrow["name"]
    return [
        _hydrate_profile_dict(
            row,
            tags=tags_by_pid.get(row["id"], []),
            relay_name=relays_by_id.get(row["relay_id"]) if row["relay_id"] else None,
        )
        for row in rows
    ]


def count_profiles() -> int:
    with get_db() as conn:
        row = conn.execute("SELECT COUNT(*) FROM profiles WHERE deleted_at IS NULL").fetchone()
        return int(row[0]) if row else 0


def list_profile_proxy_summaries() -> list[dict[str, Any]]:
    """Lightweight read of active profile proxy endpoints and saved exit GeoIP."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, proxy, proxy_geo_json FROM profiles WHERE deleted_at IS NULL"
        ).fetchall()
    return [
        {
            "id": row["id"],
            "proxy": decrypt_value(row["proxy"]),
            "proxy_geo": _load_json_dict(row["proxy_geo_json"]),
        }
        for row in rows
    ]


def list_profiles() -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM profiles WHERE deleted_at IS NULL ORDER BY created_at DESC"
        ).fetchall()
        return _hydrate_profiles_batch(conn, rows)


def list_deleted_profiles() -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM profiles WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC"
        ).fetchall()
        return _hydrate_profiles_batch(conn, rows)


def update_profile(profile_id: str, **fields: Any) -> dict[str, Any] | None:
    existing = get_profile(profile_id)
    if not existing:
        return None

    mode = fields.get("proxy_connection_mode", existing.get("proxy_connection_mode", "direct"))
    relay_id = fields.get("relay_id", existing.get("relay_id"))
    validate_profile_route(fields.get("proxy", existing.get("proxy")), mode, relay_id)
    if mode == "direct":
        fields["relay_id"] = None
    if "proxy" in fields or "proxy_id" in fields:
        binding = fields.get("proxy_id") if "proxy_id" in fields else (existing.get("proxy_id") if fields.get("proxy", existing["proxy"]) == existing["proxy"] else None)
        fields["proxy_id"] = resolve_proxy_binding(fields.get("proxy", existing["proxy"]), binding)
    tags = fields.pop("tags", None)

    # Only update fields that were explicitly provided
    update_cols = []
    update_vals = []
    # Pre-serialize list fields to JSON before the generic update loop
    if "startup_urls" in fields:
        fields["startup_urls"] = json.dumps(fields["startup_urls"] or [])
    if "launch_args" in fields:
        fields["launch_args"] = json.dumps(fields["launch_args"] or [])
    if "warmup_targets" in fields:
        fields["warmup_targets"] = json.dumps(fields["warmup_targets"] or [])
    if "warmup_enabled" in fields:
        fields["warmup_enabled"] = 1 if fields["warmup_enabled"] else 0
    if "evolution_enabled" in fields:
        fields["evolution_enabled"] = 1 if fields["evolution_enabled"] else 0
    if "fingerprint_options" in fields:
        fields["fingerprint_options_json"] = _dump_json_dict(fields.pop("fingerprint_options"))
    if "group_name" in fields:
        fields["group_name"] = (fields["group_name"] or "").strip() or "未分组"
    if fields.get("fingerprint_seed") is None:
        fields.pop("fingerprint_seed", None)

    if any(key in fields and fields[key] != existing.get(key)
           for key in ("proxy", "proxy_connection_mode", "relay_id")):
        update_cols.append("proxy_geo_json = ?")
        update_vals.append(None)

    for col in (
        "name", "browser_engine", "kernel_version", "device_profile", "fingerprint_seed", "proxy", "proxy_connection_mode", "relay_id", "proxy_id", "timezone", "locale", "platform",
        "user_agent", "screen_width", "screen_height", "gpu_vendor", "gpu_renderer",
        "hardware_concurrency", "device_memory", "humanize", "human_preset", "headless", "geoip",
        "clipboard_sync", "auto_launch", "color_scheme", "group_name", "account_platform", "cookies_json",
        "startup_urls", "launch_args", "fingerprint_options_json", "notes", "disposable",
        "warmup_enabled", "warmup_daily_max", "warmup_targets", "warmup_persona",
        "evolution_enabled", "evolution_interval_hours",
    ):
        if col in fields:
            value = fields[col]
            if col == "proxy" or col == "cookies_json":
                value = encrypt_value(value)
            update_cols.append(f"{col} = ?")
            update_vals.append(value)

    now = _now()
    if update_cols:
        update_cols.append("updated_at = ?")
        update_vals.append(now)
        update_cols.append("last_edited_at = ?")
        update_vals.append(now)
        update_vals.append(profile_id)
        with get_db() as conn:
            conn.execute(
                f"UPDATE profiles SET {', '.join(update_cols)} WHERE id = ?",
                update_vals,
            )
            conn.commit()

    if tags is not None:
        with get_db() as conn:
            conn.execute("DELETE FROM profile_tags WHERE profile_id = ?", (profile_id,))
            for t in tags:
                conn.execute(
                    "INSERT INTO profile_tags (profile_id, tag, color) VALUES (?, ?, ?)",
                    (profile_id, t["tag"], t.get("color")),
                )
            if not update_cols:
                conn.execute(
                    "UPDATE profiles SET updated_at = ?, last_edited_at = ? WHERE id = ?",
                    (now, now, profile_id),
                )
            conn.commit()

    return get_profile(profile_id)


def set_profile_proxy_geo(profile_id: str, proxy_geo: dict[str, Any] | None) -> None:
    """Update cached exit GeoIP without touching ``last_opened_at``."""
    now = _now()
    with get_db() as conn:
        conn.execute(
            """
            UPDATE profiles
            SET proxy_geo_json = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                json.dumps(proxy_geo, ensure_ascii=False) if proxy_geo else None,
                now,
                profile_id,
            ),
        )
        conn.commit()


def mark_profile_opened(profile_id: str, proxy_geo: dict[str, Any] | None = None) -> None:
    now = _now()
    with get_db() as conn:
        conn.execute(
            """
            UPDATE profiles
            SET last_opened_at = ?,
                proxy_geo_json = COALESCE(?, proxy_geo_json),
                updated_at = ?
            WHERE id = ?
            """,
            (
                now,
                json.dumps(proxy_geo, ensure_ascii=False) if proxy_geo else None,
                now,
                profile_id,
            ),
        )
        conn.commit()


def mark_profile_exit(profile_id: str, reason: str) -> None:
    now = _now()
    with get_db() as conn:
        conn.execute(
            "UPDATE profiles SET last_exit_at = ?, last_exit_reason = ?, updated_at = ? WHERE id = ?",
            (now, reason, now, profile_id),
        )
        conn.commit()


def delete_profile(profile_id: str) -> bool:
    now = _now()
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE profiles SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (now, now, profile_id),
        )
        conn.commit()
        return cursor.rowcount > 0


def restore_profile(profile_id: str) -> dict[str, Any] | None:
    now = _now()
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE profiles SET deleted_at = NULL, updated_at = ? WHERE id = ?",
            (now, profile_id),
        )
        conn.commit()
        if cursor.rowcount == 0:
            return None
    return get_profile(profile_id)


def purge_profile(profile_id: str) -> bool:
    clear_cookie_vault(profile_id)
    with get_db() as conn:
        cursor = conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
        conn.commit()
        return cursor.rowcount > 0


def _cookie_vault_key(profile_id: str) -> str:
    return f"cookie_vault:{profile_id}"


def save_cookie_vault(profile_id: str, cookies_json: str) -> None:
    """Persist an encrypted snapshot of a profile's live persistent cookies."""
    encrypted = encrypt_value(cookies_json)
    if encrypted:
        set_setting(_cookie_vault_key(profile_id), encrypted)


def get_cookie_vault(profile_id: str) -> str | None:
    """Read and decrypt the last autosaved persistent cookie snapshot, if any."""
    raw = get_setting(_cookie_vault_key(profile_id))
    return decrypt_value(raw) if raw else None


def clear_cookie_vault(profile_id: str) -> None:
    """Delete any autosaved cookie vault snapshot when resetting or purging."""
    delete_setting(_cookie_vault_key(profile_id))


def set_profile_kernel_version(profile_id: str, kernel_version: str | None) -> None:
    """Record the CloakBrowser kernel version a profile is bound to."""
    with get_db() as conn:
        conn.execute(
            "UPDATE profiles SET kernel_version = ?, updated_at = ? WHERE id = ?",
            (kernel_version, _now(), profile_id),
        )
        conn.commit()


def release_profile_bindings(profile_id: str, action: str) -> tuple[int, int]:
    """Mail addresses and vault entries of a profile being reset.

    "unbind" keeps them but detaches them (a vault entry's profile_id cannot
    be NULL, so it becomes ""), "delete" forgets them here, "keep" leaves them.
    Returns (mail addresses, vault entries) that belonged to the profile.
    """
    with get_db() as conn:
        mail = conn.execute("SELECT COUNT(*) FROM mail_addresses WHERE profile_id = ?", (profile_id,)).fetchone()[0]
        vault = conn.execute("SELECT COUNT(*) FROM vault_entries WHERE profile_id = ?", (profile_id,)).fetchone()[0]
        if action == "unbind":
            conn.execute("UPDATE mail_addresses SET profile_id = NULL WHERE profile_id = ?", (profile_id,))
            conn.execute(
                "UPDATE vault_entries SET profile_id = '', updated_at = ? WHERE profile_id = ?", (_now(), profile_id)
            )
        elif action == "delete":
            conn.execute("DELETE FROM mail_addresses WHERE profile_id = ?", (profile_id,))
            conn.execute("DELETE FROM vault_entries WHERE profile_id = ?", (profile_id,))
        conn.commit()
    return int(mail), int(vault)


def list_groups() -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM profile_groups ORDER BY created_at ASC").fetchall()
        return [dict(row) for row in rows]


def create_group(name: str, color: str | None = None) -> dict[str, Any]:
    group_id = str(uuid.uuid4())
    now = _now()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO profile_groups (id, name, color, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (group_id, name, color, now, now),
        )
        conn.commit()
    return {"id": group_id, "name": name, "color": color, "created_at": now, "updated_at": now}


def delete_group(group_id: str) -> bool:
    with get_db() as conn:
        row = conn.execute("SELECT name FROM profile_groups WHERE id = ?", (group_id,)).fetchone()
        if not row:
            return False
        conn.execute(
            "UPDATE profiles SET group_name = '未分组' WHERE group_name = ?",
            (row["name"],),
        )
        cursor = conn.execute("DELETE FROM profile_groups WHERE id = ?", (group_id,))
        conn.commit()
        return cursor.rowcount > 0


def list_proxy_presets() -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM proxy_presets ORDER BY created_at DESC").fetchall()
        presets = [dict(row) for row in rows]
    for preset in presets:
        preset["proxy"] = decrypt_value(preset.get("proxy"))
        preset["can_rotate_ip"] = bool(preset.pop("rotation_config", None))
    return presets


def create_proxy_preset(name: str, proxy: str, mode: str) -> dict[str, Any]:
    preset_id = str(uuid.uuid4())
    now = _now()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT id,proxy FROM proxy_presets WHERE name=?",(name,)).fetchone()
        if old and conn.execute("SELECT 1 FROM proxy_rotation_jobs WHERE proxy_id=? AND state IN ('queued','running')",(old[0],)).fetchone():
            raise ValueError("代理正在切换 IP，请稍后修改代理")
        conn.execute(
            """
            INSERT INTO proxy_presets (id, name, proxy, mode, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                proxy = excluded.proxy,
                mode = excluded.mode,
                updated_at = excluded.updated_at
            """,
            (preset_id, name, encrypt_value(proxy), mode, now, now),
        )
        if old and decrypt_value(old["proxy"]) != proxy:
            conn.execute("UPDATE proxy_presets SET rotation_config=NULL WHERE id=?",(old["id"],))
        conn.commit()
        row = conn.execute(
            "SELECT * FROM proxy_presets WHERE name = ?",
            (name,),
        ).fetchone()
        preset = dict(row)
    preset["proxy"] = decrypt_value(preset.get("proxy"))
    preset["can_rotate_ip"] = bool(preset.pop("rotation_config", None))
    return preset


def delete_proxy_preset(preset_id: str) -> bool:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        active = conn.execute("SELECT 1 FROM proxy_rotation_jobs WHERE proxy_id=? AND state IN ('queued','running')", (preset_id,)).fetchone()
        if active:
            raise ValueError("这个代理正在切换 IP，请等待本次操作结束")
        conn.execute("UPDATE profiles SET proxy_id=NULL WHERE proxy_id=?", (preset_id,))
        cursor = conn.execute("DELETE FROM proxy_presets WHERE id = ?", (preset_id,))
        conn.commit()
        return cursor.rowcount > 0


def get_proxy_preset(proxy_id: str) -> dict[str, Any] | None:
    return next((p for p in list_proxy_presets() if p["id"] == proxy_id), None)


def resolve_proxy_binding(proxy: str | None, proxy_id: str | None = None) -> str | None:
    presets = list_proxy_presets()
    if proxy_id:
        item = next((p for p in presets if p["id"] == proxy_id), None)
        if not item or item["proxy"] != proxy:
            raise ValueError("代理关联与环境地址不一致，请重新选择已保存的代理")
        return proxy_id
    matches = [p["id"] for p in presets if proxy and p["proxy"] == proxy]
    return matches[0] if len(matches) == 1 else None


def get_proxy_rotation_settings(proxy_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT rotation_config FROM proxy_presets WHERE id=?", (proxy_id,)).fetchone()
    return decrypt_json(row[0]) if row and row[0] else None


def save_proxy_rotation_settings(proxy_id: str, settings: dict[str, Any]) -> bool:
    from .proxy_rotation import validate_settings,rotation_key
    from .models import ProxyRotationSettings
    settings = ProxyRotationSettings.model_validate(settings).model_dump()
    validate_settings(settings)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT rotation_config FROM proxy_presets WHERE id=?",(proxy_id,)).fetchone()
        previous = decrypt_json(old[0]) if old and old[0] else None
        keys = [rotation_key(c) for c in (previous,settings) if c and c.get("url")]
        placeholders = ','.join('?' for _ in keys) or "NULL"
        if conn.execute(f"SELECT 1 FROM proxy_rotation_jobs WHERE (proxy_id=? OR rotation_key IN ({placeholders})) AND state IN ('queued','running')", (proxy_id,*keys)).fetchone():
            raise ValueError("代理正在切换 IP，请稍后修改切换设置")
        cursor = conn.execute("UPDATE proxy_presets SET rotation_config=?,updated_at=? WHERE id=?",
            (encrypt_json(settings) if settings.get("url") else None, _now(), proxy_id))
        conn.commit()
        return cursor.rowcount > 0


def get_rotation_job(job_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM proxy_rotation_jobs WHERE id=?", (job_id,)).fetchone()
    if not row: return None
    item = dict(row)
    result = json.loads(item.pop("result_json"))
    item.pop("rotation_key", None)
    return {**item, **result, "verification_proxy_id":item["proxy_id"], "verification_profile_id":item["profile_id"]}


def finish_rotation_job(job_id: str, state: str, result: dict[str, Any]) -> None:
    with get_db() as conn:
        conn.execute("UPDATE proxy_rotation_jobs SET state=?,result_json=? WHERE id=?", (state,json.dumps(result),job_id))
        conn.commit()


def get_relay_node(relay_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM relay_nodes WHERE id=?", (relay_id,)).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["proxy"] = decrypt_value(item["proxy"])
    return item


def list_relay_nodes() -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("""SELECT r.*, (SELECT COUNT(*) FROM profiles p
            WHERE p.relay_id=r.id AND p.proxy_connection_mode='relay') AS profile_count
            FROM relay_nodes r ORDER BY r.created_at DESC""").fetchall()
    items = [dict(row) for row in rows]
    for item in items:
        item["proxy"] = decrypt_value(item["proxy"])
    return items


def create_relay_node(name: str, proxy: str) -> dict[str, Any]:
    from .xray_runtime import validate_relay_link
    validate_relay_link(proxy)
    name = name.strip()
    if not name or len(name) > 64:
        raise ValueError("中转服务器名称需要 1 到 64 个字符")
    relay_id, now = str(uuid.uuid4()), _now()
    with get_db() as conn:
        # Importing into an existing installation must not overwrite a shared relay.
        actual_name, suffix = name, 2
        while conn.execute("SELECT 1 FROM relay_nodes WHERE name=?", (actual_name,)).fetchone():
            ending = f" ({suffix})"
            actual_name = name[:64-len(ending)] + ending
            suffix += 1
        conn.execute("INSERT INTO relay_nodes (id,name,proxy,created_at,updated_at) VALUES (?,?,?,?,?)",
                     (relay_id, actual_name, encrypt_value(proxy), now, now))
        conn.commit()
    return get_relay_node(relay_id)  # type: ignore[return-value]


def update_relay_node(relay_id: str, name: str, proxy: str) -> dict[str, Any] | None:
    from .xray_runtime import validate_relay_link
    validate_relay_link(proxy)
    name = name.strip()
    if not name or len(name) > 64:
        raise ValueError("中转服务器名称需要 1 到 64 个字符")
    with get_db() as conn:
        cursor = conn.execute("UPDATE relay_nodes SET name=?,proxy=?,updated_at=? WHERE id=?",
                              (name, encrypt_value(proxy), _now(), relay_id))
        if not cursor.rowcount:
            return None
        conn.execute("UPDATE profiles SET proxy_geo_json=NULL WHERE relay_id=?", (relay_id,))
        conn.commit()
    return get_relay_node(relay_id)


def delete_relay_node(relay_id: str) -> bool:
    with get_db() as conn:
        count = conn.execute("SELECT COUNT(*) FROM profiles WHERE relay_id=? AND proxy_connection_mode='relay'",
                             (relay_id,)).fetchone()[0]
        if count:
            raise ValueError(f"这个中转服务器仍被 {count} 个环境使用，请先修改这些环境的连接方式（包括回收站中的环境）")
        cursor = conn.execute("DELETE FROM relay_nodes WHERE id=?", (relay_id,))
        conn.commit()
        return cursor.rowcount > 0


def validate_profile_route(proxy: str | None, mode: str, relay_id: str | None) -> dict[str, Any] | None:
    if mode == "direct":
        return None
    if mode != "relay":
        raise ValueError("代理连接方式必须是 direct 或 relay")
    from .xray_runtime import socks5_outbound, validate_relay_link
    socks5_outbound(proxy or "")
    if not relay_id or not (relay := get_relay_node(relay_id)):
        raise ValueError("请选择有效的中转服务器；中转不可用时不会自动改为直连")
    validate_relay_link(relay["proxy"])
    return relay


# ── Mail addresses (邮箱) ──────────────────────────────────────────────────────


def list_mail_addresses(profile_id: str | None = None) -> list[dict[str, Any]]:
    """Newest first, with the profile's name when it still exists."""
    query = (
        "SELECT m.address, m.profile_id, m.created_at, m.last_delivered_id, p.name AS profile_name "
        "FROM mail_addresses m LEFT JOIN profiles p ON p.id = m.profile_id"
    )
    params: tuple[Any, ...] = ()
    if profile_id:
        query += " WHERE m.profile_id = ?"
        params = (profile_id,)
    with get_db() as conn:
        rows = conn.execute(query + " ORDER BY m.created_at DESC", params).fetchall()
    return [dict(row) for row in rows]


def get_mail_address(address: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT m.address, m.profile_id, m.created_at, m.last_delivered_id, p.name AS profile_name "
            "FROM mail_addresses m LEFT JOIN profiles p ON p.id = m.profile_id WHERE m.address = ?",
            (address.lower(),),
        ).fetchone()
    return dict(row) if row else None


def add_mail_address(address: str, profile_id: str | None) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO mail_addresses (address, profile_id, created_at) VALUES (?, ?, ?)",
            (address.lower(), profile_id, _now()),
        )
        conn.commit()
    return get_mail_address(address) or {}


def set_mail_delivered(address: str, message_id: int) -> None:
    """Remember the newest message handed to an agent, so the next wait skips it."""
    with get_db() as conn:
        conn.execute(
            "UPDATE mail_addresses SET last_delivered_id = MAX(last_delivered_id, ?) WHERE address = ?",
            (message_id, address.lower()),
        )
        conn.commit()


def delete_mail_address(address: str) -> bool:
    with get_db() as conn:
        cursor = conn.execute("DELETE FROM mail_addresses WHERE address = ?", (address.lower(),))
        conn.commit()
        return cursor.rowcount > 0


# ── Warm-up （养号） run history ──────────────────────────────────────────────


def record_warmup_run(
    profile_id: str,
    *,
    started_at: str,
    finished_at: str | None,
    duration_s: float | None,
    pages_visited: int,
    status: str,
    reason: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    run_id = str(uuid.uuid4())
    with get_db() as conn:
        conn.execute(
            """INSERT INTO warmup_runs (
                id, profile_id, started_at, finished_at, duration_s,
                pages_visited, status, reason, detail_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id, profile_id, started_at, finished_at, duration_s,
                pages_visited, status, reason,
                json.dumps(detail, ensure_ascii=False) if detail else None,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM warmup_runs WHERE id = ?", (run_id,)).fetchone()
    run = dict(row)
    run["detail"] = _load_json_dict(run.pop("detail_json", None))
    return run


def list_warmup_runs(profile_id: str, limit: int = 20) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM warmup_runs WHERE profile_id = ? ORDER BY started_at DESC LIMIT ?",
            (profile_id, int(limit)),
        ).fetchall()
    runs = []
    for row in rows:
        run = dict(row)
        run["detail"] = _load_json_dict(run.pop("detail_json", None))
        runs.append(run)
    return runs


def count_warmup_runs_since(profile_id: str, since_iso: str, *, status: str | None = None) -> int:
    query = "SELECT COUNT(*) FROM warmup_runs WHERE profile_id = ? AND started_at >= ?"
    params: list[Any] = [profile_id, since_iso]
    if status:
        query += " AND status = ?"
        params.append(status)
    with get_db() as conn:
        return int(conn.execute(query, params).fetchone()[0])


def warmup_stats(profile_id: str) -> dict[str, Any]:
    with get_db() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM warmup_runs WHERE profile_id = ?", (profile_id,)
        ).fetchone()[0]
        ok = conn.execute(
            "SELECT COUNT(*) FROM warmup_runs WHERE profile_id = ? AND status = 'ok'",
            (profile_id,),
        ).fetchone()[0]
        last = conn.execute(
            "SELECT MAX(started_at) FROM warmup_runs WHERE profile_id = ? AND status = 'ok'",
            (profile_id,),
        ).fetchone()[0]
    return {"total_runs": int(total), "ok_runs": int(ok), "last_run_at": last}


# ── AI warm-up scripts (AI 养号剧本） ─────────────────────────────────────────
#
# Scripts are generated offline by an LLM as *intents* and compiled by
# trusted code into ordinary session plans (see warmup_script.py). They are
# inert data until a human approves the batch; the runner only ever reads
# approved batches and falls back to the template pool otherwise.


def _hydrate_warmup_script(row: sqlite3.Row) -> dict[str, Any]:
    script = dict(row)
    script["intents"] = _load_json_value(script.pop("intents_json", None)) or []
    script["steps"] = _load_json_value(script.pop("steps_json", None)) or []
    return script


def create_warmup_script_batch(
    profile_id: str,
    *,
    batch_id: str,
    source: str = "llm",
    model: str | None,
    persona: str | None,
    scripts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Store one generated batch of scripts as drafts. Returns the rows.

    Each item is ``{"theme": str, "intents": [...], "steps": [...]}`` where
    ``steps`` is the already-compiled session plan.
    """
    now = _now()
    with get_db() as conn:
        for position, item in enumerate(scripts):
            conn.execute(
                """INSERT INTO warmup_scripts (
                    id, profile_id, batch_id, position, created_at, source,
                    model, persona, theme, intents_json, steps_json, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft')""",
                (
                    str(uuid.uuid4()), profile_id, batch_id, position, now,
                    source, model, persona, item.get("theme"),
                    json.dumps(item.get("intents") or [], ensure_ascii=False),
                    json.dumps(item.get("steps") or [], ensure_ascii=False),
                ),
            )
        conn.commit()
        rows = conn.execute(
            "SELECT * FROM warmup_scripts WHERE batch_id = ? ORDER BY position ASC",
            (batch_id,),
        ).fetchall()
    return [_hydrate_warmup_script(row) for row in rows]


def list_warmup_scripts(profile_id: str, limit: int = 100) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            """SELECT * FROM warmup_scripts WHERE profile_id = ?
               ORDER BY created_at DESC, position ASC LIMIT ?""",
            (profile_id, int(limit)),
        ).fetchall()
    return [_hydrate_warmup_script(row) for row in rows]


def get_approved_warmup_batch(profile_id: str) -> list[dict[str, Any]]:
    """Scripts of the newest approved batch for a profile (position order).

    Approving a batch archives the previously approved one, so at most one
    batch is approved at a time; the MAX(created_at) lookup is a belt-and-
    braces pick of the freshest if that invariant is ever violated.
    """
    with get_db() as conn:
        row = conn.execute(
            """SELECT batch_id FROM warmup_scripts
               WHERE profile_id = ? AND status = 'approved'
               ORDER BY created_at DESC, position ASC LIMIT 1""",
            (profile_id,),
        ).fetchone()
        if not row:
            return []
        rows = conn.execute(
            """SELECT * FROM warmup_scripts
               WHERE profile_id = ? AND batch_id = ? AND status = 'approved'
               ORDER BY position ASC""",
            (profile_id, row["batch_id"]),
        ).fetchall()
    return [_hydrate_warmup_script(r) for r in rows]


def set_warmup_batch_status(profile_id: str, batch_id: str, status: str) -> int:
    """Approve or reject a whole draft batch. Returns rows changed.

    Only draft rows transition, so re-deciding a decided batch is a no-op.
    Approving archives any other approved batch for the profile first —
    exactly one batch is ever live.
    """
    if status not in ("approved", "rejected"):
        raise ValueError(f"unsupported batch status: {status}")
    with get_db() as conn:
        if status == "approved":
            conn.execute(
                """UPDATE warmup_scripts SET status = 'archived'
                   WHERE profile_id = ? AND status = 'approved' AND batch_id != ?""",
                (profile_id, batch_id),
            )
        cursor = conn.execute(
            """UPDATE warmup_scripts SET status = ?
               WHERE profile_id = ? AND batch_id = ? AND status = 'draft'""",
            (status, profile_id, batch_id),
        )
        conn.commit()
        return cursor.rowcount


# ── Self-adversarial evolution: proposals + cycle log ────────────────────────


def _dump_json_value(value: Any) -> str | None:
    return json.dumps(value, ensure_ascii=False) if value is not None else None


def _load_json_value(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None


def _hydrate_proposal(row: sqlite3.Row) -> dict[str, Any]:
    proposal = dict(row)
    proposal["from_value"] = _load_json_value(proposal.pop("from_value", None))
    proposal["to_value"] = _load_json_value(proposal.pop("to_value", None))
    proposal["targets"] = _load_json_value(proposal.pop("targets_json", None)) or []
    proposal["evidence"] = _load_json_value(proposal.pop("evidence_json", None)) or {}
    return proposal


def create_evolution_proposal(
    profile_id: str,
    *,
    profile_name: str | None,
    knob: str,
    label: str | None,
    from_value: Any,
    to_value: Any,
    targets: list[str],
    evidence: dict[str, Any] | None,
) -> dict[str, Any]:
    proposal_id = str(uuid.uuid4())
    now = _now()
    with get_db() as conn:
        conn.execute(
            """INSERT INTO evolution_proposals (
                id, profile_id, profile_name, knob, label, from_value, to_value,
                targets_json, evidence_json, status, created_at, decided_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL)""",
            (
                proposal_id, profile_id, profile_name, knob, label,
                _dump_json_value(from_value), _dump_json_value(to_value),
                json.dumps(targets, ensure_ascii=False),
                json.dumps(evidence or {}, ensure_ascii=False),
                now,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM evolution_proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
    return _hydrate_proposal(row)


def get_evolution_proposal(proposal_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM evolution_proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
    return _hydrate_proposal(row) if row else None


def list_evolution_proposals(
    *,
    status: str | None = None,
    profile_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    query = "SELECT * FROM evolution_proposals WHERE 1 = 1"
    params: list[Any] = []
    if status:
        query += " AND status = ?"
        params.append(status)
    if profile_id:
        query += " AND profile_id = ?"
        params.append(profile_id)
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(int(limit))
    with get_db() as conn:
        rows = conn.execute(query, params).fetchall()
    return [_hydrate_proposal(row) for row in rows]


def decide_evolution_proposal(proposal_id: str, status: str) -> dict[str, Any] | None:
    """Mark a pending proposal applied/dismissed; None if it was not pending."""
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE evolution_proposals SET status = ?, decided_at = ? WHERE id = ? AND status = 'pending'",
            (status, _now(), proposal_id),
        )
        conn.commit()
        if cursor.rowcount == 0:
            return None
    return get_evolution_proposal(proposal_id)


def _hydrate_evolution_log(row: sqlite3.Row) -> dict[str, Any]:
    entry = dict(row)
    entry["detail"] = _load_json_value(entry.pop("detail_json", None)) or {}
    return entry


def record_evolution_log(
    *,
    profile_id: str | None,
    profile_name: str | None,
    started_at: str,
    finished_at: str | None,
    trigger: str,
    outcome: str,
    summary: str | None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    log_id = str(uuid.uuid4())
    with get_db() as conn:
        conn.execute(
            """INSERT INTO evolution_logs (
                id, profile_id, profile_name, started_at, finished_at,
                trigger, outcome, summary, detail_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                log_id, profile_id, profile_name, started_at, finished_at,
                trigger, outcome, summary,
                json.dumps(detail or {}, ensure_ascii=False),
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM evolution_logs WHERE id = ?", (log_id,)).fetchone()
    return _hydrate_evolution_log(row)


def update_evolution_log(log_id: str, **fields: Any) -> dict[str, Any] | None:
    allowed = {"finished_at", "outcome", "summary", "detail"}
    updates = {key: value for key, value in fields.items() if key in allowed}
    if not updates:
        return get_evolution_log(log_id)
    cols, vals = [], []
    for key, value in updates.items():
        if key == "detail":
            cols.append("detail_json = ?")
            vals.append(json.dumps(value or {}, ensure_ascii=False))
        else:
            cols.append(f"{key} = ?")
            vals.append(value)
    vals.append(log_id)
    with get_db() as conn:
        conn.execute(f"UPDATE evolution_logs SET {', '.join(cols)} WHERE id = ?", vals)
        conn.commit()
    return get_evolution_log(log_id)


def get_evolution_log(log_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM evolution_logs WHERE id = ?", (log_id,)).fetchone()
    return _hydrate_evolution_log(row) if row else None


def list_evolution_logs(
    *,
    profile_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    query = "SELECT * FROM evolution_logs"
    params: list[Any] = []
    if profile_id:
        query += " WHERE profile_id = ?"
        params.append(profile_id)
    query += " ORDER BY started_at DESC LIMIT ?"
    params.append(int(limit))
    with get_db() as conn:
        rows = conn.execute(query, params).fetchall()
    return [_hydrate_evolution_log(row) for row in rows]


def last_evolution_cycle_at(profile_id: str) -> str | None:
    """Start time of the newest non-deferred cycle (the cadence clock).

    Deferred cycles (seat busy / another automation running) never ran, so
    they must not push the next scheduled attempt a full interval out.
    """
    with get_db() as conn:
        row = conn.execute(
            "SELECT MAX(started_at) FROM evolution_logs WHERE profile_id = ? AND outcome != 'deferred'",
            (profile_id,),
        ).fetchone()
    return row[0] if row else None
