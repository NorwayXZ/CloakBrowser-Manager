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

import math
import os
import re
import sqlite3
import struct
import threading
from contextlib import closing
from pathlib import Path

_GMAIL_HOSTS = ("mail.google.com", ".mail.google.com")
_GOOGLE_SESSION_HOSTS = ("accounts.google.com", ".accounts.google.com", ".google.com", "google.com")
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

_BINARYCOOKIES_MAGIC = b"cook"
_BINARYCOOKIES_PAGE_HEADER = b"\x00\x00\x01\x00"
_MAC_ABSOLUTE_EPOCH_OFFSET = 978_307_200.0
_MAX_BINARYCOOKIES_BYTES = 32 * 1024 * 1024
_WEBKIT_COOKIES_REL = ("webkit-data", "cookie.db")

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


def _read_cstring(data: bytes, base: int, rel_offset: int, limit: int) -> str:
    if rel_offset < 0:
        return ""
    start = base + rel_offset
    if start >= limit:
        return ""
    nul = data.find(b"\x00", start, limit)
    end = nul if nul != -1 else limit
    return data[start:end].decode("utf-8", errors="replace")


def parse_binarycookies_metadata(data: bytes) -> list[tuple[str, str, str, float]]:
    """Parse ``(domain, name, path, expires_unix)`` from Apple ``binarycookies`` bytes.

    Cookie secret values at ``value_offset`` are never read or decoded.
    """
    if len(data) < 8 or len(data) > _MAX_BINARYCOOKIES_BYTES or data[:4] != _BINARYCOOKIES_MAGIC:
        return []
    try:
        (num_pages,) = struct.unpack_from(">I", data, 4)
        if num_pages <= 0 or num_pages > 65536 or 8 + 4 * num_pages > len(data):
            return []
        page_sizes = struct.unpack_from(f">{num_pages}I", data, 8)
    except struct.error:
        return []

    rows: list[tuple[str, str, str, float]] = []
    cursor = 8 + 4 * num_pages
    for page_size in page_sizes:
        if page_size < 12 or cursor + page_size > len(data):
            break
        page_start = cursor
        page_end = cursor + page_size
        cursor = page_end
        if data[page_start : page_start + 4] != _BINARYCOOKIES_PAGE_HEADER:
            continue
        try:
            (num_cookies,) = struct.unpack_from("<I", data, page_start + 4)
            if num_cookies <= 0 or 8 + 4 * num_cookies > page_size:
                continue
            cookie_offsets = struct.unpack_from(f"<{num_cookies}I", data, page_start + 8)
        except struct.error:
            continue

        for rel_off in cookie_offsets:
            if rel_off < 12 or rel_off + 56 > page_size:
                continue
            c_start = page_start + rel_off
            try:
                (
                    cookie_size,
                    _version,
                    _flags,
                    _has_port,
                    url_off,
                    name_off,
                    path_off,
                    _val_off,
                ) = struct.unpack_from("<8I", data, c_start)
                (exp_mac,) = struct.unpack_from("<d", data, c_start + 40)
            except struct.error:
                continue

            c_end = (
                min(page_end, c_start + cookie_size)
                if cookie_size >= 56
                else page_end
            )
            domain = _read_cstring(data, c_start, url_off, c_end)
            name = _read_cstring(data, c_start, name_off, c_end)
            path = _read_cstring(data, c_start, path_off, c_end)
            exp_unix = (
                exp_mac + _MAC_ABSOLUTE_EPOCH_OFFSET
                if math.isfinite(exp_mac) and exp_mac > 0
                else 0.0
            )
            if domain and name:
                rows.append((domain, name, path or "/", exp_unix))
    return rows


def _summarize_google_rows(rows: list[tuple[str, ...]]) -> IsolationResult:
    slots: set[str] = set()
    has_binding_cookie = False
    for row in rows:
        host_str = str(row[0] or "")
        name_str = str(row[1] or "")
        path_str = str(row[2] or "")
        if host_str in _GMAIL_HOSTS and name_str == "GMAIL_AT":
            match = _GMAIL_SLOT_RE.match(path_str)
            if match:
                slots.add(match.group(1))
        elif host_str in _GOOGLE_SESSION_HOSTS and name_str in _GOOGLE_SESSION_COOKIE_NAMES:
            has_binding_cookie = True
    account_count = len(slots)
    return (account_count, account_count > 0 or has_binding_cookie)


def _store_cache(path_key: str, cache_key: CacheKey, result: IsolationResult) -> IsolationResult:
    with _CACHE_LOCK:
        previous_key = _LAST_KEY_BY_PATH.get(path_key)
        if previous_key is not None and previous_key != cache_key:
            _CACHE.pop(previous_key, None)
        _CACHE[cache_key] = result
        _LAST_KEY_BY_PATH[path_key] = cache_key
    return result


def _inspect_webkit_binarycookies(base_dir: Path) -> IsolationResult:
    webkit_cookies = base_dir.joinpath(*_WEBKIT_COOKIES_REL)
    try:
        st = webkit_cookies.stat()
    except OSError:
        return (0, False)
    if st.st_size < 8 or st.st_size > _MAX_BINARYCOOKIES_BYTES:
        return (0, False)

    path_key = os.fspath(webkit_cookies)
    cache_key: CacheKey = (path_key, st.st_mtime_ns, 0, st.st_size)
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
        if cached is not None:
            return cached

    try:
        raw = webkit_cookies.read_bytes()
    except OSError:
        return (0, False)
    parsed = parse_binarycookies_metadata(raw)
    result = _summarize_google_rows([(host, name, path) for host, name, path, _ in parsed])
    return _store_cache(path_key, cache_key, result)


def inspect_google_cookies(user_data_dir: str | os.PathLike[str] | None) -> IsolationResult:
    """Return ``(google_account_count, has_google_session_binding)`` without reading values."""
    if not user_data_dir:
        return (0, False)

    base_dir = Path(user_data_dir)
    cookies_path = base_dir / "Default" / "Cookies"
    try:
        st = cookies_path.stat()
    except OSError:
        return _inspect_webkit_binarycookies(base_dir)

    if st.st_size <= 0:
        return _inspect_webkit_binarycookies(base_dir)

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

    return _store_cache(path_key, cache_key, _summarize_google_rows(rows))


def has_webkit_persistent_cookies_on_disk(user_data_dir: str | os.PathLike[str] | None) -> bool:
    """Whether ``webkit-data/cookie.db`` exists on disk and holds persistent cookies."""
    if not user_data_dir:
        return False
    webkit_cookies = Path(user_data_dir).joinpath(*_WEBKIT_COOKIES_REL)
    try:
        st = webkit_cookies.stat()
    except OSError:
        return False
    if st.st_size < 16 or st.st_size > _MAX_BINARYCOOKIES_BYTES:
        return False
    try:
        parsed = parse_binarycookies_metadata(webkit_cookies.read_bytes())
    except OSError:
        return False
    return any(exp_unix > 0 for _, _, _, exp_unix in parsed)


def has_persistent_cookies_on_disk(user_data_dir: str | os.PathLike[str] | None) -> bool:
    """Whether ``Default/Cookies`` or ``webkit-data/cookie.db`` holds persistent cookies."""
    if not user_data_dir:
        return False
    base_dir = Path(user_data_dir)
    cookies_path = base_dir / "Default" / "Cookies"
    try:
        st = cookies_path.stat()
    except OSError:
        st = None
    if st is not None and st.st_size > 0:
        try:
            rows = _query_readonly(cookies_path, _PERSISTENT_EXISTS_SQL)
            if rows:
                return True
        except (sqlite3.Error, OSError, ValueError):
            pass
    return has_webkit_persistent_cookies_on_disk(base_dir)
