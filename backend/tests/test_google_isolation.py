"""Tests for zero-decrypt Google multi-account detection, mtime cache, and preflight warnings."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from backend import database as db
from backend import google_isolation
from backend.browser_manager import BrowserManager
from backend.runtime import RuntimeConfig


def _write_chromium_cookies(
    user_data_dir: Path,
    rows: list[tuple[str, str, str]],
) -> Path:
    """Create a minimal Chromium ``Default/Cookies`` SQLite DB with metadata columns only."""
    cookies_db = user_data_dir / "Default" / "Cookies"
    cookies_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(cookies_db))
    try:
        # Deliberately omit value/encrypted_value columns to prove inspect_google_cookies
        # never selects or touches cookie secret columns.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cookies (
                host_key TEXT NOT NULL,
                name TEXT NOT NULL,
                path TEXT NOT NULL,
                is_persistent INTEGER NOT NULL DEFAULT 1,
                expires_utc INTEGER NOT NULL DEFAULT 13400000000000000
            )
            """
        )
        conn.execute("DELETE FROM cookies")
        conn.executemany(
            "INSERT INTO cookies (host_key, name, path) VALUES (?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return cookies_db


def test_google_isolation_source_never_references_encrypted_value():
    source = Path(google_isolation.__file__).read_text(encoding="utf-8")
    assert "encrypted_value" not in source


def test_missing_or_empty_cookies_returns_zero_without_sqlite_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    google_isolation.clear_cache()
    calls = 0
    orig_connect = sqlite3.connect

    def counting_connect(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)

    assert google_isolation.inspect_google_cookies(None) == (0, False)
    assert google_isolation.inspect_google_cookies(tmp_path / "nonexistent") == (0, False)

    empty_file = tmp_path / "empty-profile" / "Default" / "Cookies"
    empty_file.parent.mkdir(parents=True)
    empty_file.write_bytes(b"")
    assert google_isolation.inspect_google_cookies(tmp_path / "empty-profile") == (0, False)
    assert calls == 0


def test_counts_deduplicated_gmail_slots_and_session_bindings(tmp_path: Path):
    google_isolation.clear_cache()

    # 1. Non-Google or non-session cookies -> (0, False)
    p_clean = tmp_path / "p-clean"
    _write_chromium_cookies(
        p_clean,
        [
            (".example.com", "sid", "/"),
            ("www.google.com", "_GRECAPTCHA", "/"),
        ],
    )
    assert google_isolation.inspect_google_cookies(p_clean) == (0, False)

    # 2. Session-binding cookie without Gmail slot -> (0, True)
    p_bound = tmp_path / "p-bound"
    _write_chromium_cookies(
        p_bound,
        [
            ("accounts.google.com", "__Host-GAPS", "/"),
        ],
    )
    assert google_isolation.inspect_google_cookies(p_bound) == (0, True)

    # 3. Multiple Gmail slots (/mail/u/0..7) with duplicate paths -> deduplicated count 8
    p_multi = tmp_path / "p-multi"
    rows = [
        ("mail.google.com", "GMAIL_AT", f"/mail/u/{i}/")
        for i in range(8)
    ] + [
        (".mail.google.com", "GMAIL_AT", "/mail/u/0"),
        ("mail.google.com", "COMPASS", "/mail/u/9/"),  # non-GMAIL_AT ignored for slot count
        ("accounts.google.com", "LSID", "/"),
    ]
    _write_chromium_cookies(p_multi, rows)
    assert google_isolation.inspect_google_cookies(p_multi) == (8, True)


def test_mtime_and_wal_cache_prevents_repeated_sqlite_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    google_isolation.clear_cache()
    profile_dir = tmp_path / "profile with spaces"
    cookies_db = _write_chromium_cookies(
        profile_dir,
        [("mail.google.com", "GMAIL_AT", "/mail/u/0/")],
    )

    opens = 0
    orig_query = google_isolation._query_readonly

    def counting_query(path: Path, sql: str):
        nonlocal opens
        opens += 1
        return orig_query(path, sql)

    monkeypatch.setattr(google_isolation, "_query_readonly", counting_query)

    # First read populates cache
    assert google_isolation.inspect_google_cookies(profile_dir) == (1, True)
    assert opens == 1

    # Simulate 200 polling reads with unchanged mtime/size -> 0 SQLite opens
    for _ in range(200):
        assert google_isolation.inspect_google_cookies(profile_dir) == (1, True)
    assert opens == 1

    # Update Cookies DB + advance mtime_ns -> re-queries once and evicts old key
    _write_chromium_cookies(
        profile_dir,
        [
            ("mail.google.com", "GMAIL_AT", "/mail/u/0/"),
            ("mail.google.com", "GMAIL_AT", "/mail/u/1/"),
        ],
    )
    st = cookies_db.stat()
    os.utime(cookies_db, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    assert google_isolation.inspect_google_cookies(profile_dir) == (2, True)
    assert opens == 2
    assert len(google_isolation._CACHE) == 1

    # Touching Cookies-wal invalidates cache as well
    wal_file = Path(f"{cookies_db}-wal")
    wal_file.write_bytes(b"wal-touch")
    assert google_isolation.inspect_google_cookies(profile_dir) == (2, True)
    assert opens == 3


def test_profile_response_exposes_google_isolation_fields(app_client: TestClient):
    google_isolation.clear_cache()
    created = db.create_profile(name="Gmail Multi", fingerprint_seed=55555)
    pid = created["id"]
    user_data_dir = Path(created["user_data_dir"])

    res0 = app_client.get(f"/api/profiles/{pid}")
    assert res0.status_code == 200
    assert res0.json()["google_account_count"] == 0
    assert res0.json()["has_google_session_binding"] is False

    _write_chromium_cookies(
        user_data_dir,
        [
            ("mail.google.com", "GMAIL_AT", "/mail/u/0/"),
            ("mail.google.com", "GMAIL_AT", "/mail/u/1/"),
            ("mail.google.com", "GMAIL_AT", "/mail/u/2/"),
            ("accounts.google.com", "ACCOUNT_CHOOSER", "/"),
        ],
    )
    res1 = app_client.get(f"/api/profiles/{pid}")
    assert res1.status_code == 200
    body = res1.json()
    assert body["google_account_count"] == 3
    assert body["has_google_session_binding"] is True


def test_preflight_warns_on_google_multi_account_and_shared_proxy(tmp_db: Path):
    google_isolation.clear_cache()
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_db))

    p1 = db.create_profile(
        name="Gmail 1",
        platform="macos",
        browser_engine="cloakbrowser",
        proxy="socks5://u1:p1@192.168.10.1:30000",
    )
    p2 = db.create_profile(
        name="Gmail 2",
        platform="macos",
        browser_engine="cloakbrowser",
        proxy="socks5://u2:p2@192.168.10.1:30000",
    )
    p3 = db.create_profile(
        name="Gmail 3 (same exit IP)",
        platform="macos",
        browser_engine="cloakbrowser",
        proxy="socks5://192.168.10.1:30009",
    )
    db.mark_profile_opened(p1["id"], {"ip": "96.250.10.20", "country_code": "US", "connection_mode": "proxy"})
    db.mark_profile_opened(p3["id"], {"ip": "96.250.10.20", "country_code": "US", "connection_mode": "proxy"})

    # Deleted profile sharing the same proxy must NOT be counted
    p_deleted = db.create_profile(
        name="Deleted",
        platform="macos",
        browser_engine="cloakbrowser",
        proxy="socks5://192.168.10.1:30000",
    )
    db.delete_profile(p_deleted["id"])

    _write_chromium_cookies(
        Path(p1["user_data_dir"]),
        [
            ("mail.google.com", "GMAIL_AT", "/mail/u/0/"),
            ("mail.google.com", "GMAIL_AT", "/mail/u/1/"),
        ],
    )

    hydrated_p1 = db.get_profile(p1["id"])
    assert hydrated_p1 is not None
    report = manager.preflight(hydrated_p1, "manual")
    assert report["can_launch"] is True

    by_code = {issue["code"]: issue for issue in report["issues"]}
    assert "google_multi_account_linked" in by_code
    assert by_code["google_multi_account_linked"]["severity"] == "warning"
    assert "2 个 Gmail 账号" in by_code["google_multi_account_linked"]["message"]

    assert "shared_proxy_endpoint" in by_code
    assert by_code["shared_proxy_endpoint"]["severity"] == "warning"
    # Shares endpoint with p2 AND exit IP with p3 -> 2 active profiles
    assert "另外 2 个浏览器环境共用" in by_code["shared_proxy_endpoint"]["message"]
