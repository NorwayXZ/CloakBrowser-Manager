"""Zero-decrypt Google multi-account and session-binding inspection.

Reads ONLY cookie metadata columns (``host_key``, ``name``, ``path``) from a
profile's Chromium ``Default/Cookies`` SQLite database via a read-only ``file:``
URI. Cookie value/ciphertext columns are never selected or touched.

Because ``/api/profiles`` is polled frequently across potentially hundreds of
profiles, results are cached in-process keyed by
``(cookies_path, st_mtime_ns, wal_mtime_ns, st_size)`` so unchanged profiles
incur zero SQLite opens.
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

_GMAIL_HOSTS = ("mail.google.com", ".mail.google.com")
_GOOGLE_SESSION_HOSTS = ("accounts.google.com", ".google.com")
_GOOGLE_SESSION_COOKIE_NAMES = (
    "LSID",
    "__Host-1PLSID",
    "__Host-3PLSID",
    "ACCOUNT_CHOOSER",
    "__Host-GAPS",
    "SID",
    "__Secure-1PSID",
)
_GMAIL_SLOT_RE = re.compile(r"^/mail/u/([^/?#]+)")

_METADATA_SQL = """
SELECT host_key, name, path
FROM cookies
WHERE (
    host_key IN ('mail.google.com', '.mail.google.com')
    AND name = 'GMAIL_AT'
    AND path LIKE '/mail/u/%'
) OR (
    host_key IN ('accounts.google.com', '.google.com')
    AND name IN (
        'LSID',
        '__Host-1PLSID',
        '__Host-3PLSID',
        'ACCOUNT_CHOOSER',
        '__Host-GAPS',
        'SID',
        '__Secure-1PSID'
    )
)
"""

_PERSISTENT_EXISTS_SQL = """
SELECT 1
FROM cookies
WHERE is_persistent != 0 OR expires_utc > 0
LIMIT 1
"""

CacheKey = tuple[str, int, int, int]
IsolationResult = tuple[int, bool]

_CACHE_LOCK = threading.Lock()
_CACHE: dict[CacheKey, IsolationResult] = {}
_LAST_KEY_BY_PATH: dict[str, CacheKey] = {}


def clear_cache() -> None:
    """Clear the in-process metadata cache (primarily for tests)."""
    with _CACHE_LOCK:
        _CACHE.clear()
        _LAST_KEY_BY_PATH.clear()


def _readonly_uri(cookies_path: Path, *, immutable: bool = False) -> str:
    uri = cookies_path.resolve().as_uri()
    return f"{uri}?mode=ro&immutable=1" if immutable else f"{uri}?mode=ro"


def _query_readonly(cookies_path: Path, sql: str) -> list[tuple[str, ...]]:
    for immutable in (False, True):
        try:
            with closing(
                sqlite3.connect(_readonly_uri(cookies_path, immutable=immutable), uri=True, timeout=0.5)
            ) as conn:
                cursor = conn.execute(sql)
                return cursor.fetchall()
        except sqlite3.OperationalError:
            if immutable:
                raise
            continue
    return []


def inspect_google_cookies(user_data_dir: str | os.PathLike[str] | None) -> IsolationResult:
    """Return ``(google_account_count, has_google_session_binding)`` without reading values."""
    if not user_data_dir:
        return (0, False)

    cookies_path = Path(user_data_dir) / "Default" / "Cookies"
    try:
        st = cookies_path.stat()
    except OSError:
        return (0, False)

    if st.st_size <= 0:
        return (0, False)

    wal_path = Path(f"{os.fspath(cookies_path)}-wal")
    try:
        wal_mtime_ns = wal_path.stat().st_mtime_ns
    except OSError:
        wal_mtime_ns = 0

    path_key = os.fspath(cookies_path)
    cache_key: CacheKey = (path_key, st.st_mtime_ns, wal_mtime_ns, st.st_size)

    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
        if cached is not None:
            return cached

    try:
        rows = _query_readonly(cookies_path, _METADATA_SQL)
    except (sqlite3.Error, OSError, ValueError):
        return (0, False)

    slots: set[str] = set()
    has_binding_cookie = False

    for host_key, name, path in rows:
        host_str = str(host_key or "")
        name_str = str(name or "")
        path_str = str(path or "")
        if host_str in _GMAIL_HOSTS and name_str == "GMAIL_AT":
            match = _GMAIL_SLOT_RE.match(path_str)
            if match:
                slots.add(match.group(1))
        elif host_str in _GOOGLE_SESSION_HOSTS and name_str in _GOOGLE_SESSION_COOKIE_NAMES:
            has_binding_cookie = True

    account_count = len(slots)
    result: IsolationResult = (account_count, account_count > 0 or has_binding_cookie)

    with _CACHE_LOCK:
        previous_key = _LAST_KEY_BY_PATH.get(path_key)
        if previous_key is not None and previous_key != cache_key:
            _CACHE.pop(previous_key, None)
        _CACHE[cache_key] = result
        _LAST_KEY_BY_PATH[path_key] = cache_key

    return result


def has_persistent_cookies_on_disk(user_data_dir: str | os.PathLike[str] | None) -> bool:
    """Whether ``Default/Cookies`` exists on disk and holds at least one persistent row."""
    if not user_data_dir:
        return False
    cookies_path = Path(user_data_dir) / "Default" / "Cookies"
    try:
        st = cookies_path.stat()
    except OSError:
        return False
    if st.st_size <= 0:
        return False
    try:
        rows = _query_readonly(cookies_path, _PERSISTENT_EXISTS_SQL)
        return bool(rows)
    except (sqlite3.Error, OSError, ValueError):
        return False
