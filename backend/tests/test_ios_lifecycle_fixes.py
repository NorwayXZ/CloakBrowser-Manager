"""Regression tests for iOS lifecycle, mobile scroll, nursery reset, binarycookies, vault, and self-check."""

from __future__ import annotations

import json
import os
import struct
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from playwright.async_api import Error as PlaywrightError
from starlette.testclient import TestClient

from backend import (
    behavior,
    database as db,
    fingerprint_report,
    google_isolation,
    ios_persona,
    page_control,
    profile_reset,
    proxy_rotation,
    webkit_ios,
)
from backend.browser_manager import BrowserManager, RunningProfile, _open_native_start_page
from backend.runtime import RuntimeConfig


def _build_binarycookies(pages: list[list[tuple[str, str, str, str, float]]]) -> bytes:
    """Build an authentic Apple ``binarycookies`` blob from ``[(domain, name, path, value, exp_unix)]`` pages."""
    encoded_pages: list[bytes] = []
    for cookies in pages:
        records: list[bytes] = []
        for domain, name, path, value, exp_unix in cookies:
            dom_b = domain.encode("utf-8") + b"\x00"
            name_b = name.encode("utf-8") + b"\x00"
            path_b = path.encode("utf-8") + b"\x00"
            val_b = value.encode("utf-8") + b"\x00"
            url_off = 56
            name_off = url_off + len(dom_b)
            path_off = name_off + len(name_b)
            val_off = path_off + len(path_b)
            total_size = val_off + len(val_b)
            exp_mac = (exp_unix - 978_307_200.0) if exp_unix > 0 else 0.0
            created_mac = 750_000_000.0
            header = struct.pack(
                "<8I8sdd",
                total_size,
                1,          # version
                0x1 | 0x4,  # Secure | HttpOnly
                0,          # has_port
                url_off,
                name_off,
                path_off,
                val_off,
                b"\x00" * 8,
                exp_mac,
                created_mac,
            )
            records.append(header + dom_b + name_b + path_b + val_b)

        header_len = 8 + 4 * len(records) + 4
        offsets: list[int] = []
        cur = header_len
        for rec in records:
            offsets.append(cur)
            cur += len(rec)
        page_hdr = (
            b"\x00\x00\x01\x00"
            + struct.pack("<I", len(records))
            + (struct.pack(f"<{len(offsets)}I", *offsets) if offsets else b"")
            + b"\x00\x00\x00\x00"
        )
        encoded_pages.append(page_hdr + b"".join(records))

    top_hdr = (
        b"cook"
        + struct.pack(">I", len(encoded_pages))
        + (struct.pack(f">{len(encoded_pages)}I", *(len(p) for p in encoded_pages)) if encoded_pages else b"")
    )
    checksum_and_footer = b"\x00" * 8 + b"bplist00\xd0\x08\x00\x00\x00\x00\x00\x00\x01\x01\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x09"
    return top_hdr + b"".join(encoded_pages) + checksum_and_footer


# ── 1. Hole #4: iOS Persona Safari 26.3 UA Alignment ────────────────────────


def test_ios_persona_safari_26_3_alignment_and_host_version_fallback(monkeypatch: pytest.MonkeyPatch):
    assert ios_persona.IOS_VERSION == "18_7"
    assert ios_persona.SAFARI_VERSION == "26.3"
    assert ios_persona.USER_AGENT == (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/26.3 Mobile/15E148 Safari/604.1"
    )

    assert ios_persona.effective_user_agent({}, host_macos_major=26) == ios_persona.USER_AGENT
    assert ios_persona.effective_user_agent({}, host_macos_major=27) == ios_persona.USER_AGENT
    ua_15 = ios_persona.effective_user_agent({}, host_macos_major=15)
    assert ua_15 == (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/18.6 Mobile/15E148 Safari/604.1"
    )

    # Legacy stock default UAs (17_5 and 18_6) resolve to host-aligned effective UA
    monkeypatch.setattr(ios_persona.platform, "mac_ver", lambda: ("26.6", ("", "", ""), "arm64"))
    for legacy in ios_persona.LEGACY_DEFAULT_USER_AGENTS:
        assert ios_persona.effective_user_agent({"user_agent": legacy}) == ios_persona.USER_AGENT
        assert ios_persona.with_defaults({"platform": "ios", "user_agent": legacy})["user_agent"] == ios_persona.USER_AGENT

    monkeypatch.setattr(ios_persona.platform, "mac_ver", lambda: ("15.4.1", ("", "", ""), "arm64"))
    for legacy in ios_persona.LEGACY_DEFAULT_USER_AGENTS:
        assert ios_persona.with_defaults({"platform": "ios", "user_agent": legacy})["user_agent"] == ua_15

    # Explicit custom UA is preserved untouched
    custom_ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4_1 like Mac OS X) AppleWebKit/605.1.15 Custom/1.0"
    assert ios_persona.effective_user_agent({"user_agent": custom_ua}, host_macos_major=26) == custom_ua
    assert ios_persona.with_defaults({"platform": "ios", "user_agent": custom_ua})["user_agent"] == custom_ua


# ── 2. Hole #7B: Mobile WebKit Scroll Fallback in Warmup & PageController ───


@pytest.mark.asyncio
async def test_mobile_webkit_scroll_fallback_in_human_session_and_page_controller():
    eval_calls: list[tuple[str, Any]] = []
    wheel_attempts = 0

    class _MobileWebKitMouse:
        async def move(self, x: float, y: float) -> None:
            pass

        async def wheel(self, dx: float, dy: float) -> None:
            nonlocal wheel_attempts
            wheel_attempts += 1
            raise PlaywrightError("Mouse.wheel: Mouse wheel is not supported in mobile WebKit")

    class _MobileWebKitPage:
        def __init__(self) -> None:
            self.mouse = _MobileWebKitMouse()
            self.url = "https://example.com/"
            self._handlers: dict[str, list[Any]] = {}

        def is_closed(self) -> bool:
            return False

        def on(self, event: str, fn: Any) -> None:
            self._handlers.setdefault(event, []).append(fn)

        async def title(self) -> str:
            return "Example"

        async def evaluate(self, script: str, arg: Any = None) -> Any:
            if "window.scrollY" in script:
                return 240
            eval_calls.append((script, arg))
            return None

    page = _MobileWebKitPage()
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    session = behavior.HumanSession(page, seed="ios-warmup-1", strength="natural", sleep=fake_sleep)
    await session.scroll(450)
    await session.settle(1.2)

    # First wheel call detected mobile WebKit and cached the flag; all bursts scrolled cleanly via JS
    assert wheel_attempts == 1
    assert getattr(page, "_cloak_mobile_wheel_unsupported", None) is True
    assert len(eval_calls) >= 2

    # PageController.scroll (MCP browser_scroll) also succeeds on a fresh mobile WebKit page
    fresh_page = _MobileWebKitPage()
    ctx = SimpleNamespace(pages=[fresh_page], on=lambda *a, **k: None)
    controller = page_control.PageController()
    info = await controller.scroll(ctx, "wk-scroll-1", direction="down", amount=320)
    assert info["url"] == "https://example.com/"
    assert eval_calls[-1][1] == [0.0, 320.0]

    # Genuine Playwright errors (non-wheel-unsupported) still wrap into PageControlError
    broken_page = _MobileWebKitPage()

    async def closed_wheel(dx: float, dy: float) -> None:
        raise PlaywrightError("Target page, context or browser has been closed")

    broken_page.mouse.wheel = closed_wheel  # type: ignore[method-assign]
    broken_ctx = SimpleNamespace(pages=[broken_page], on=lambda *a, **k: None)
    with pytest.raises(page_control.PageControlError):
        await controller.scroll(broken_ctx, "wk-broken", direction="down", amount=200)


@pytest.mark.skipif(sys.platform != "darwin", reason="Apple WebKit mobile runtime is macOS-only")
@pytest.mark.asyncio
async def test_live_headless_mobile_webkit_scroll_advances_window_scroll_y():
    from playwright.async_api import async_playwright

    webkit_ios.activate_playwright_browsers_path()
    if not webkit_ios.is_webkit_installed():
        pytest.skip("Playwright WebKit bundle is not installed")

    async with async_playwright() as pw:
        browser = await pw.webkit.launch(headless=True)
        try:
            ctx = await browser.new_context(
                viewport={"width": 393, "height": 852},
                screen={"width": 393, "height": 852},
                device_scale_factor=3,
                is_mobile=True,
                has_touch=True,
            )
            page = await ctx.new_page()
            await page.set_content(
                "<!doctype html><meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<body style='margin:0;height:5000px'>mobile scroll probe</body>"
            )
            session = behavior.HumanSession(page, seed="live-wk", strength="natural")
            await session.scroll(360)
            y1 = await page.evaluate("window.scrollY")
            assert 340 <= y1 <= 380

            controller = page_control.PageController()
            await controller.scroll(ctx, "live-wk-p", direction="down", amount=240)
            y2 = await page.evaluate("window.scrollY")
            assert 580 <= y2 <= 620

            await controller.scroll(ctx, "live-wk-p", direction="up", amount=200)
            y3 = await page.evaluate("window.scrollY")
            assert 380 <= y3 <= 420
        finally:
            await browser.close()


# ── 3. Hole #7C: Nursery Reset Clears Stale noise: false on iOS ─────────────


def test_ios_nursery_reset_strips_stale_noise_false_while_preserving_other_options(app_client: TestClient):
    # Direct unit verification on fresh_identity
    fields = profile_reset.fresh_identity(
        {
            "platform": "ios",
            "device_profile": "iphone_15",
            "fingerprint_seed": 11111,
            "fingerprint_options": {"noise": False, "geolocation": "ip", "portable_cookies": True},
        },
        host_os="macos",
        native=False,
    )
    assert "noise" not in fields["fingerprint_options"]
    assert fields["fingerprint_options"] == {"geolocation": "ip", "portable_cookies": True}

    # Explicit noise: True is preserved
    explicit_true = profile_reset.fresh_identity(
        {
            "platform": "ios",
            "device_profile": "iphone_15",
            "fingerprint_seed": 11111,
            "fingerprint_options": {"noise": True},
        },
        host_os="macos",
        native=False,
    )
    assert explicit_true["fingerprint_options"] == {"noise": True}

    # End-to-end /api/profiles/{id}/reset on an iOS nursery profile carrying legacy noise: false
    created = app_client.post(
        "/api/profiles",
        json={
            "name": "Gmail手机产房-测试",
            "platform": "ios",
            "browser_engine": "webkit",
            "device_profile": "iphone_15",
            "fingerprint_options": {"noise": False},
        },
    )
    assert created.status_code == 201, created.text
    pid = created.json()["id"]
    assert db.get_profile(pid)["fingerprint_options"].get("noise") is False

    reset_res = app_client.post(f"/api/profiles/{pid}/reset", json={"confirm": True})
    assert reset_res.status_code == 200, reset_res.text
    after = db.get_profile(pid)
    assert after["platform"] == "ios"
    assert after["fingerprint_options"].get("noise") is None


# ── 4. P1-6: WebKit binarycookies Google Multi-Account Isolation ────────────


def test_webkit_binarycookies_google_isolation_and_cache(tmp_path: Path):
    google_isolation.clear_cache()

    # 1. Google session bindings (SID / __Host-GAPS / LSID) without Gmail slots -> (0, True)
    p_session = tmp_path / "wk-session"
    cookie_file = p_session / "webkit-data" / "cookie.db"
    cookie_file.parent.mkdir(parents=True, exist_ok=True)
    cookie_file.write_bytes(
        _build_binarycookies([
            [
                (".google.com", "SID", "/", "secret-sid", 1_999_999_999.0),
                ("accounts.google.com", "__Host-GAPS", "/", "secret-gaps", 1_999_999_999.0),
            ],
            [
                ("accounts.google.com", "LSID", "/", "secret-lsid", 1_999_999_999.0),
            ],
        ])
    )
    assert google_isolation.inspect_google_cookies(p_session) == (0, True)
    assert google_isolation.has_webkit_persistent_cookies_on_disk(p_session) is True
    assert google_isolation.has_persistent_cookies_on_disk(p_session) is True

    # 2. Multi-account Gmail slots across pages -> deduplicated slot count (3, True)
    p_multi = tmp_path / "wk-multi"
    multi_file = p_multi / "webkit-data" / "cookie.db"
    multi_file.parent.mkdir(parents=True, exist_ok=True)
    multi_file.write_bytes(
        _build_binarycookies([
            [
                ("mail.google.com", "GMAIL_AT", "/mail/u/0/", "at0", 1_999_999_999.0),
                (".mail.google.com", "GMAIL_AT", "/mail/u/0", "at0-dup", 1_999_999_999.0),
                ("mail.google.com", "GMAIL_AT", "/mail/u/1/", "at1", 1_999_999_999.0),
            ],
            [
                ("mail.google.com", "GMAIL_AT", "/mail/u/2/", "at2", 1_999_999_999.0),
                ("accounts.google.com", "__Host-GAPS", "/", "gaps", 1_999_999_999.0),
            ],
        ])
    )
    assert google_isolation.inspect_google_cookies(p_multi) == (3, True)

    # Updating cookie.db + mtime invalidates cache cleanly
    multi_file.write_bytes(
        _build_binarycookies([
            [("mail.google.com", "GMAIL_AT", "/mail/u/0/", "at0", 1_999_999_999.0)]
        ])
    )
    st = multi_file.stat()
    os.utime(multi_file, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000))
    assert google_isolation.inspect_google_cookies(p_multi) == (1, True)

    # Corrupt/truncated binarycookies never raises
    p_corrupt = tmp_path / "wk-corrupt"
    corrupt_file = p_corrupt / "webkit-data" / "cookie.db"
    corrupt_file.parent.mkdir(parents=True, exist_ok=True)
    corrupt_file.write_bytes(b"cook\x00\x00\x00\x05truncated")
    assert google_isolation.inspect_google_cookies(p_corrupt) == (0, False)
    assert google_isolation.has_persistent_cookies_on_disk(p_corrupt) is False


@pytest.mark.skipif(sys.platform != "darwin", reason="Apple WebKit binarycookies only exists on macOS")
@pytest.mark.asyncio
async def test_live_headless_webkit_persisted_cookie_db_parsed_by_google_isolation(tmp_path: Path):
    from playwright.async_api import async_playwright

    webkit_ios.activate_playwright_browsers_path()
    if not webkit_ios.is_webkit_installed():
        pytest.skip("Playwright WebKit bundle is not installed")

    google_isolation.clear_cache()
    profile_dir = tmp_path / "live-wk-cookies"
    webkit_dir = profile_dir / "webkit-data"
    async with async_playwright() as pw:
        ctx = await pw.webkit.launch_persistent_context(
            str(webkit_dir),
            headless=True,
            is_mobile=True,
            has_touch=True,
        )
        await ctx.add_cookies([
            {
                "name": "SID",
                "value": "live-sid",
                "domain": ".google.com",
                "path": "/",
                "expires": 1_999_999_999,
                "secure": True,
            },
            {
                "name": "__Host-GAPS",
                "value": "live-gaps",
                "url": "https://accounts.google.com/",
                "expires": 1_999_999_999,
                "secure": True,
                "httpOnly": True,
            },
            {
                "name": "GMAIL_AT",
                "value": "live-at-0",
                "domain": "mail.google.com",
                "path": "/mail/u/0/",
                "expires": 1_999_999_999,
                "secure": True,
            },
            {
                "name": "GMAIL_AT",
                "value": "live-at-1",
                "domain": "mail.google.com",
                "path": "/mail/u/1/",
                "expires": 1_999_999_999,
                "secure": True,
            },
        ])
        await ctx.close()

    assert (webkit_dir / "cookie.db").is_file()
    assert google_isolation.inspect_google_cookies(profile_dir) == (2, True)
    assert google_isolation.has_webkit_persistent_cookies_on_disk(profile_dir) is True


def test_preflight_warns_on_multi_gmail_webkit_profile(tmp_db: Path):
    google_isolation.clear_cache()
    mgr = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_db))
    profile = db.create_profile(name="iPhone Gmail Multi", platform="ios", browser_engine="webkit")
    cookie_file = Path(profile["user_data_dir"]) / "webkit-data" / "cookie.db"
    cookie_file.parent.mkdir(parents=True, exist_ok=True)
    cookie_file.write_bytes(
        _build_binarycookies([
            [
                ("mail.google.com", "GMAIL_AT", "/mail/u/0/", "at0", 1_999_999_999.0),
                ("mail.google.com", "GMAIL_AT", "/mail/u/1/", "at1", 1_999_999_999.0),
                ("accounts.google.com", "LSID", "/", "lsid", 1_999_999_999.0),
            ]
        ])
    )
    hydrated = db.get_profile(profile["id"])
    assert hydrated is not None
    report = mgr.preflight(hydrated)
    codes = {i["code"]: i for i in report["issues"]}
    assert "google_multi_account_linked" in codes
    assert "2 个 Gmail 账号" in codes["google_multi_account_linked"]["message"]


# ── 5. P1-7 & Hole #8: WebKit Vault, Start-Page Guard, Preflight, Rotation ─


@pytest.mark.asyncio
async def test_webkit_cookie_vault_save_restore_and_no_post_reset_resurrection(
    monkeypatch: pytest.MonkeyPatch, tmp_db: Path
):
    google_isolation.clear_cache()
    mgr = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_db))

    profile = db.create_profile(name="iPhone Vault", platform="ios", browser_engine="webkit")
    pid = profile["id"]
    user_data_dir = Path(profile["user_data_dir"])

    vault_payload = json.dumps([
        {
            "name": "__Host-GAPS",
            "value": "wk-vault-gaps",
            "domain": "accounts.google.com",
            "path": "/",
            "secure": True,
            "httpOnly": True,
            "hostOnly": True,
            "expirationDate": 1_999_999_999,
        }
    ])
    db.save_cookie_vault(pid, vault_payload)

    captured_cookies: list[list[dict[str, Any]]] = []
    fake_ctx = MagicMock(pages=[])
    fake_ctx.cookies = AsyncMock(return_value=[])
    fake_ctx.add_cookies = AsyncMock()
    fake_ctx.close = AsyncMock()

    async def fake_launch_webkit(**kwargs: Any) -> Any:
        captured_cookies.append(list(kwargs.get("profile_cookies") or []))
        return fake_ctx

    monkeypatch.setattr(webkit_ios, "launch_webkit_ios_context", fake_launch_webkit)
    monkeypatch.setattr(
        "backend.browser_manager.fetch_proxy_geo",
        AsyncMock(return_value={"ip": "198.51.100.9", "country_code": "US", "timezone": "America/New_York", "suggested_locale": "en-US"}),
    )

    # 1. Never-opened profile (last_opened_at is None) with no cookie.db -> does NOT resurrect orphan vault
    await mgr.launch(db.get_profile(pid), headless=True)
    assert captured_cookies[-1] == []
    fake_ctx.add_cookies.assert_not_awaited()
    await mgr.stop(pid)

    # 2. Profile HAD been opened previously (last_opened_at set), cookie.db unexpectedly lost -> restores vault!
    db.mark_profile_opened(pid, {"ip": "198.51.100.9", "country_code": "US"})
    await mgr.launch(db.get_profile(pid), headless=True)
    assert len(captured_cookies[-1]) == 1
    assert captured_cookies[-1][0]["name"] == "__Host-GAPS"
    assert captured_cookies[-1][0]["url"] == "https://accounts.google.com/"

    # Stopping WebKit snapshots live persistent cookies back into Cookie Vault
    fake_ctx.cookies = AsyncMock(
        return_value=[
            {
                "name": "SID",
                "value": "fresh-sid",
                "domain": ".google.com",
                "path": "/",
                "expires": 1_999_999_999.0,
                "httpOnly": False,
                "secure": True,
                "sameSite": "Lax",
            }
        ]
    )
    await mgr.stop(pid)
    saved_vault = json.loads(db.get_cookie_vault(pid) or "[]")
    assert any(c["name"] == "SID" and c["value"] == "fresh-sid" for c in saved_vault)

    # 3. When webkit-data/cookie.db exists on disk with live cookies, do NOT overwrite with older vault
    cookie_db_file = user_data_dir / "webkit-data" / "cookie.db"
    cookie_db_file.parent.mkdir(parents=True, exist_ok=True)
    cookie_db_file.write_bytes(
        _build_binarycookies([[(".google.com", "SID", "/", "disk-sid", 1_999_999_999.0)]])
    )
    await mgr.launch(db.get_profile(pid), headless=True)
    assert captured_cookies[-1] == []
    fake_ctx.add_cookies.assert_not_awaited()
    await mgr.stop(pid)

    # 4. After intentional reset, cookie_vault is cleared -> 0 cookies resurrected even though last_opened_at existed
    await mgr._reset_profile_identity(pid, db.get_profile(pid))
    assert db.get_cookie_vault(pid) is None
    fake_ctx.cookies = AsyncMock(return_value=[])
    await mgr.launch(db.get_profile(pid), headless=True)
    assert captured_cookies[-1] == []
    fake_ctx.add_cookies.assert_not_awaited()
    await mgr.stop(pid)


@pytest.mark.asyncio
async def test_open_native_start_page_never_overwrites_restored_webkit_session():
    slow_restored_page = SimpleNamespace(
        url="about:blank",
        goto=AsyncMock(),
        bring_to_front=AsyncMock(),
    )
    restored_ctx = SimpleNamespace(
        _cloak_restored_session=True,
        pages=[slow_restored_page],
        new_page=AsyncMock(),
    )
    await _open_native_start_page(restored_ctx, "wk-restored", ["https://example.com/"])
    slow_restored_page.goto.assert_not_awaited()
    restored_ctx.new_page.assert_not_awaited()

    # Fresh session (no _cloak_restored_session) still opens startup URL normally
    fresh_page = SimpleNamespace(
        url="about:blank",
        goto=AsyncMock(),
        bring_to_front=AsyncMock(),
    )
    fresh_ctx = SimpleNamespace(pages=[fresh_page], new_page=AsyncMock())
    await _open_native_start_page(fresh_ctx, "wk-fresh", ["https://example.com/welcome"])
    fresh_page.goto.assert_awaited_once_with("https://example.com/welcome", wait_until="domcontentloaded")


def test_preflight_warns_clearly_on_chromium_ios_look_only(tmp_path: Path):
    mgr = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    report = mgr.preflight(
        ios_persona.with_defaults({"id": "legacy-ios", "platform": "ios", "browser_engine": "cloakbrowser"})
    )
    assert report["can_launch"] is True
    warning = next(i for i in report["issues"] if i["code"] == "ios_look_only")
    assert warning["severity"] == "warning"
    assert "Apple WebKit" in warning["message"]
    assert "不占名额" in warning["message"]
    assert "Safari" in warning["message"]


@pytest.mark.asyncio
async def test_proxy_rotation_drops_pooled_connections_on_running_profiles(
    tmp_db: Path, monkeypatch: pytest.MonkeyPatch
):
    socks = "socks5://user:pass@198.51.100.10:1080"
    preset = db.create_proxy_preset("Mobile Carrier", socks, "socks5")
    db.save_proxy_rotation_settings(preset["id"], {"url": "https://refresh.example/rotate?k=1"})

    p_running = db.create_profile("Running iPhone", platform="ios", browser_engine="webkit", proxy=socks)
    p_other = db.create_profile("Unrelated iPhone", platform="ios", browser_engine="webkit", proxy="socks5://198.51.100.99:1080")

    switch_affected = MagicMock()
    switch_unrelated = MagicMock()
    fake_mgr = SimpleNamespace(
        running={
            p_running["id"]: SimpleNamespace(proxy_switch=switch_affected, proxy_geo={"ip": "203.0.113.1"}),
            p_other["id"]: SimpleNamespace(proxy_switch=switch_unrelated, proxy_geo={"ip": "198.51.100.99"}),
        }
    )
    monkeypatch.setattr(proxy_rotation, "BROWSER_MANAGER", fake_mgr)
    monkeypatch.setattr(proxy_rotation, "send_refresh", lambda _cfg: None)

    job, created = proxy_rotation.reserve(preset["id"], "rot-drop-1", p_running["id"])
    assert created is True
    probe = AsyncMock(
        side_effect=[
            SimpleNamespace(ip="203.0.113.1", country_code="US"),
            SimpleNamespace(ip="203.0.113.88", country_code="US", city="Los Angeles"),
        ]
    )
    await proxy_rotation.execute(job["id"], probe)

    finished = db.get_rotation_job(job["id"])
    assert finished["state"] == "verified"
    switch_affected.drop_connections.assert_called_once()
    switch_unrelated.drop_connections.assert_not_called()
    assert fake_mgr.running[p_running["id"]].proxy_geo["ip"] == "203.0.113.88"


# ── 6. Hole #5: iOS Fingerprint Self-Check Analyzer ─────────────────────────


def _ios_probe_payload(*, mobile: dict[str, Any], ua: str | None = None) -> dict[str, Any]:
    effective_ua = ua or ios_persona.USER_AGENT
    scope_common = {
        "navigator": {
            "userAgent": effective_ua,
            "platform": "iPhone",
            "language": "en-US",
            "languages": ["en-US"],
            "webdriver": False,
            "hardwareConcurrency": 6,
            "deviceMemory": None,
            "maxTouchPoints": 5,
            "userAgentData": None,
        },
        "intl": {
            "dateTime": {"locale": "en-US"},
            "number": {"locale": "en-US"},
            "collator": {"locale": "en-US"},
        },
        "date": {"timezone": "America/New_York", "offset": 240, "string": "Sun Aug 16 2026"},
    }
    return {
        "main": {
            **scope_common,
            "page": {"href": "https://example.com/", "origin": "https://example.com", "secureContext": True},
            "screen": {
                "width": 393,
                "height": 852,
                "availWidth": 393,
                "availHeight": 852,
                "innerWidth": 393,
                "innerHeight": 754,
                "outerWidth": 393,
                "outerHeight": 852,
                "devicePixelRatio": 3,
                "mediaMatchesWidth": True,
                "mediaMatchesHeight": True,
            },
            "graphics": {
                "webgl": {"vendor": "Apple Inc.", "renderer": "Apple GPU"},
                "canvasHashA": "a1b2c3d4",
                "canvasHashB": "a1b2c3d4",
                "audioHashA": "e5f60718",
                "audioHashB": "e5f60718",
            },
            "storage": {
                "cookieEnabled": True,
                "localStorage": {"available": True, "roundTrip": True},
                "sessionStorage": {"available": True, "roundTrip": True},
            },
            "fonts": {"available": ["Helvetica Neue"], "measurable": True},
            "mobile": mobile,
            "network": {"webrtcCandidates": [], "externalProbe": None},
            "nativeStrings": {
                "functionToString": "function toString() {\n    [native code]\n}",
                "navigatorLanguageGetter": "function language() {\n    [native code]\n}",
            },
        },
        "iframe": {"scope": "iframe", **scope_common},
        "worker": {"scope": "worker", **scope_common},
    }


def test_ios_fingerprint_analyzer_flags_desktop_mac_tells_and_passes_clean_webkit(tmp_path: Path):
    for needle in (
        "hasForceTouch",
        "hasDisplayMedia",
        "touchCalloutCss",
        "desktopBcWebgl",
        "macDesktopFonts",
        "-webkit-touch-callout",
        "onwebkitmouseforcechanged",
    ):
        assert needle in fingerprint_report.PROBE_SCRIPT

    # 1. Desktop Mac leaks are flagged clearly
    leaky = fingerprint_report.analyze_fingerprint(
        _ios_probe_payload(
            mobile={
                "hasForceTouch": True,
                "hasDisplayMedia": True,
                "touchCalloutCss": False,
                "desktopBcWebgl": ["EXT_texture_compression_bptc", "WEBGL_polygon_mode"],
                "macDesktopFonts": ["Lucida Grande", "Monaco", "Menlo"],
            }
        ),
        expected_locale="en-US",
        expected_timezone="America/New_York",
        expected_platform="ios",
        expected_screen_width=393,
        expected_screen_height=852,
        expected_hardware_concurrency=6,
        expected_gpu_vendor="Apple Inc.",
        expected_gpu_renderer="Apple GPU",
        expected_user_agent=ios_persona.USER_AGENT,
    )
    leaky_signals = {i["signal"] for i in leaky["issues"]}
    assert leaky["status"] == "fail"
    assert {
        "ios.force_touch",
        "ios.display_media",
        "ios.touch_callout_css",
        "ios.desktop_webgl_extensions",
        "ios.mac_desktop_fonts",
    } <= leaky_signals

    # 2. Properly patched iPhone WebKit passes with status == "pass", 0 errors, 0 warnings
    mgr = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    mgr.running["wk-clean"] = RunningProfile(
        profile_id="wk-clean",
        context=None,
        cdp_port=None,
        browser_engine="webkit",
        launch_mode="debug",
        effective_locale="en-US",
        effective_timezone="America/New_York",
        screen=(393, 852),
        uses_pro_seat=False,
    )
    # Even if stored DB row still carried legacy 18_6 UA, record_fingerprint_report upgrades expected UA!
    stored_legacy_profile = {
        "id": "wk-clean",
        "platform": "ios",
        "browser_engine": "webkit",
        "device_profile": "iphone_15",
        "user_agent": ios_persona.USER_AGENT_IOS_18,
    }
    clean_raw = _ios_probe_payload(
        mobile={
            "hasForceTouch": False,
            "hasDisplayMedia": False,
            "touchCalloutCss": True,
            "desktopBcWebgl": [],
            "macDesktopFonts": [],
        },
        ua=ios_persona.effective_user_agent({}),
    )
    report = mgr.record_fingerprint_report(stored_legacy_profile, clean_raw)
    assert report["analysis"]["status"] == "pass"
    assert report["analysis"]["error_count"] == 0
    assert report["analysis"]["warning_count"] == 0
    assert report["analysis"]["score"] == 100
