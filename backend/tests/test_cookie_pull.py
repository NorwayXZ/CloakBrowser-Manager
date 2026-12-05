"""Pulling a running browser's cookies back, and exporting them.

Debug-mode launches are read through the Playwright context the Manager
holds (faked here); manual launches are read through the profile's local
extension, which polls the Manager and posts its cookies back (the post-back
is faked here, and once driven over real HTTP). Cookie values and channel
tokens must never appear in logs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.testclient import TestClient

from backend import browser_manager as browser_manager_module
from backend import main
from backend.browser_manager import (
    BrowserManager,
    CookiePullError,
    RunningProfile,
)
from backend.cookie_formats import parse_cookie_text
from backend.cookie_pull import (
    CookiePullChannel,
    CookiePullTimeout,
    CookiePullUnavailable,
)
from backend.runtime import RuntimeConfig

SECRET_VALUE = "s3cr3t-cookie-value"

LIVE_COOKIES = [
    {
        "name": "sid", "value": SECRET_VALUE, "domain": ".example.com", "path": "/",
        "expires": 1893456000.0, "httpOnly": True, "secure": True, "sameSite": "Lax",
    },
    {
        "name": "pref", "value": "zh", "domain": "example.com", "path": "/",
        "expires": -1, "httpOnly": False, "secure": False, "sameSite": "None",
    },
]

PULLED = [
    {
        "name": "sid", "value": SECRET_VALUE, "domain": ".example.com", "path": "/",
        "secure": True, "httpOnly": True, "hostOnly": False,
        "sameSite": "lax", "expirationDate": 1893456000,
    },
    {
        "name": "pref", "value": "zh", "domain": "example.com", "path": "/",
        "secure": False, "httpOnly": False, "hostOnly": True,
        "sameSite": "none", "session": True,
    },
]


def _manager_with_context(tmp_path, context) -> BrowserManager:
    manager = BrowserManager(RuntimeConfig("linux", "docker", "vnc", tmp_path))
    manager.running["p1"] = RunningProfile(profile_id="p1", context=context, cdp_port=9222)
    return manager


@pytest.mark.asyncio
async def test_pull_reads_cookies_through_the_running_context(tmp_path, caplog):
    context = MagicMock()
    context.cookies = AsyncMock(return_value=LIVE_COOKIES)
    manager = _manager_with_context(tmp_path, context)

    with caplog.at_level(logging.INFO, logger="backend.browser_manager"):
        cookies = await manager.pull_profile_cookies("p1")

    assert cookies == PULLED
    assert SECRET_VALUE not in caplog.text


@pytest.mark.asyncio
async def test_pull_requires_a_running_browser(tmp_path):
    manager = BrowserManager(RuntimeConfig("linux", "docker", "vnc", tmp_path))

    with pytest.raises(CookiePullError, match="没有在运行"):
        await manager.pull_profile_cookies("missing")


@pytest.mark.asyncio
async def test_pull_from_a_manual_system_chrome_says_to_use_debug_mode(tmp_path):
    # Branded Chrome ignores --load-extension, so waiting would only time out.
    manager = _manager_with_context(tmp_path, None)
    manager.running["p1"].browser_engine = "system_chrome"
    manager.cookie_pulls.register_token("p1")

    with pytest.raises(CookiePullError, match="调试模式"):
        await manager.pull_profile_cookies("p1")


@pytest.mark.asyncio
async def test_pull_explains_manual_launch_without_the_pull_channel(tmp_path):
    # Running (context is None) but launched before the extension channel
    # existed, so no token was registered for it.
    manager = _manager_with_context(tmp_path, None)

    with pytest.raises(CookiePullError, match="导回通道"):
        await manager.pull_profile_cookies("p1")


@pytest.mark.asyncio
async def test_pull_wraps_context_failures(tmp_path):
    context = MagicMock()
    context.cookies = AsyncMock(side_effect=RuntimeError("CDP session closed"))
    manager = _manager_with_context(tmp_path, context)

    with pytest.raises(CookiePullError, match="读取 Cookie 失败"):
        await manager.pull_profile_cookies("p1")


def _patch_pull(monkeypatch: pytest.MonkeyPatch, result=PULLED, error: Exception | None = None):
    if error is not None:
        monkeypatch.setattr(main.browser_mgr, "pull_profile_cookies", AsyncMock(side_effect=error))
    else:
        monkeypatch.setattr(main.browser_mgr, "pull_profile_cookies", AsyncMock(return_value=result))


def test_pull_endpoint_returns_cookies_and_serialized_json(app_client: TestClient, sample_profile, monkeypatch):
    _patch_pull(monkeypatch)

    resp = app_client.post(f"/api/profiles/{sample_profile['id']}/cookies/pull")

    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 2
    assert body["cookies"] == PULLED
    assert json.loads(body["cookies_json"]) == PULLED


def test_pull_endpoint_does_not_save_to_the_profile(app_client: TestClient, sample_profile, monkeypatch):
    _patch_pull(monkeypatch)

    app_client.post(f"/api/profiles/{sample_profile['id']}/cookies/pull")

    resp = app_client.get(f"/api/profiles/{sample_profile['id']}")
    assert resp.json()["cookies_json"] is None


def test_pull_endpoint_surfaces_the_readable_error(app_client: TestClient, sample_profile, monkeypatch):
    _patch_pull(monkeypatch, error=CookiePullError("浏览器没有在运行：请先用「调试模式」启动"))

    resp = app_client.post(f"/api/profiles/{sample_profile['id']}/cookies/pull")

    assert resp.status_code == 409
    assert "调试模式" in resp.json()["detail"]


def test_pull_endpoint_profile_not_found(app_client: TestClient):
    resp = app_client.post("/api/profiles/nope/cookies/pull")
    assert resp.status_code == 404


def test_export_endpoint_json_is_cookie_editor_format(app_client: TestClient, sample_profile, monkeypatch):
    _patch_pull(monkeypatch)

    resp = app_client.get(f"/api/profiles/{sample_profile['id']}/cookies/export", params={"format": "json"})

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    disposition = resp.headers["content-disposition"]
    assert "attachment" in disposition and "cookies.json" in disposition
    exported = resp.json()
    assert exported[0]["name"] == "sid"
    assert exported[0]["expirationDate"] == 1893456000
    assert exported[0]["session"] is False
    assert "expirationDate" not in exported[1]
    assert exported[1]["session"] is True
    assert exported[1]["sameSite"] == "no_restriction"


def test_export_endpoint_netscape_parses_back(app_client: TestClient, sample_profile, monkeypatch):
    _patch_pull(monkeypatch)

    resp = app_client.get(f"/api/profiles/{sample_profile['id']}/cookies/export", params={"format": "netscape"})

    assert resp.status_code == 200
    assert "cookies.txt" in resp.headers["content-disposition"]
    fmt, parsed = parse_cookie_text(resp.text)
    assert fmt == "netscape"
    assert {c["name"] for c in parsed} == {"sid", "pref"}


def test_export_endpoint_rejects_unknown_format(app_client: TestClient, sample_profile):
    resp = app_client.get(f"/api/profiles/{sample_profile['id']}/cookies/export", params={"format": "yaml"})
    assert resp.status_code == 422


# ── Manual launches: the extension channel ──────────────────────────────────

# chrome.cookies.getAll shape: lowercase snake sameSite, session flag.
EXTENSION_COOKIES = [
    {
        "name": "sid", "value": SECRET_VALUE, "domain": ".example.com", "path": "/",
        "secure": True, "httpOnly": True, "hostOnly": False,
        "sameSite": "lax", "session": False, "expirationDate": 1893456000.0,
    },
    {
        "name": "pref", "value": "zh", "domain": "example.com", "path": "/",
        "secure": False, "httpOnly": False, "hostOnly": True,
        "sameSite": "no_restriction", "session": True,
    },
]

EXTENSION_PULLED = [
    {
        "name": "sid", "value": SECRET_VALUE, "domain": ".example.com", "path": "/",
        "secure": True, "httpOnly": True, "hostOnly": False,
        "sameSite": "lax", "expirationDate": 1893456000,
    },
    {
        "name": "pref", "value": "zh", "domain": "example.com", "path": "/",
        "secure": False, "httpOnly": False, "hostOnly": True,
        "sameSite": "none", "session": True,
    },
]


@pytest.mark.asyncio
async def test_pull_manual_launch_goes_through_the_extension(tmp_path, caplog):
    manager = _manager_with_context(tmp_path, None)
    token = manager.cookie_pulls.register_token("p1")

    async def fake_extension() -> None:
        for _ in range(200):
            request_id = manager.cookie_pulls.pending_request("p1", token)
            if request_id:
                break
            await asyncio.sleep(0.01)
        else:  # pragma: no cover - the pull must register a pending request
            raise AssertionError("no pending pull request appeared")
        assert manager.cookie_pulls.submit_result("p1", token, request_id, EXTENSION_COOKIES)

    with caplog.at_level(logging.INFO):
        task = asyncio.create_task(fake_extension())
        cookies = await manager.pull_profile_cookies("p1")
        await task

    assert cookies == EXTENSION_PULLED
    assert SECRET_VALUE not in caplog.text
    assert token not in caplog.text


@pytest.mark.asyncio
async def test_pull_manual_launch_times_out_when_the_browser_stays_silent(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_manager_module, "PULL_TIMEOUT_SECONDS", 0.2)
    manager = _manager_with_context(tmp_path, None)
    manager.cookie_pulls.register_token("p1")

    with pytest.raises(CookiePullError, match="没有响应"):
        await manager.pull_profile_cookies("p1")


@pytest.mark.asyncio
async def test_pull_manual_launch_fails_fast_when_the_browser_closes(tmp_path):
    manager = _manager_with_context(tmp_path, None)
    manager.cookie_pulls.register_token("p1")

    async def close_browser() -> None:
        await asyncio.sleep(0.05)
        manager.cookie_pulls.drop("p1")

    task = asyncio.create_task(close_browser())
    with pytest.raises(CookiePullError, match="浏览器已关闭"):
        await manager.pull_profile_cookies("p1")
    await task


# ── The channel registry itself ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_channel_rejects_wrong_tokens_and_stale_requests():
    channel = CookiePullChannel()
    token = channel.register_token("p1")

    waiter = asyncio.create_task(channel.request_cookies("p1", timeout=5))
    await asyncio.sleep(0.05)

    assert channel.pending_request("p1", "wrong-token") is None
    request_id = channel.pending_request("p1", token)
    assert request_id
    assert not channel.submit_result("p1", "wrong-token", request_id, [])
    assert not channel.submit_result("p1", token, "some-other-request", [])
    assert not channel.submit_result("p1", token, request_id, "not-a-list")
    assert channel.submit_result("p1", token, request_id, EXTENSION_COOKIES)
    # A second submit for the same request is too late.
    assert not channel.submit_result("p1", token, request_id, [])

    assert await waiter == EXTENSION_COOKIES


@pytest.mark.asyncio
async def test_channel_request_times_out():
    channel = CookiePullChannel()
    channel.register_token("p1")

    with pytest.raises(CookiePullTimeout):
        await channel.request_cookies("p1", timeout=0.1)
    # The timed-out request no longer shows as pending.
    assert channel.pending_request("p1", channel.register_token("p1")) is None


@pytest.mark.asyncio
async def test_channel_drop_fails_a_waiting_pull():
    channel = CookiePullChannel()
    channel.register_token("p1")

    waiter = asyncio.create_task(channel.request_cookies("p1", timeout=30))
    await asyncio.sleep(0.05)
    channel.drop("p1")

    with pytest.raises(CookiePullUnavailable, match="浏览器已关闭"):
        await waiter
    assert not channel.has_token("p1")


# ── The extension endpoints over HTTP ───────────────────────────────────────


def _start_http_waiter(app_client: TestClient, channel: CookiePullChannel, profile_id: str):
    """A panel-side pull waiting on the app's own event loop, as in production.

    Returns (future, outcome); the future resolves once the extension's
    post-back lands and ``outcome["cookies"]`` holds the raw entries.
    """
    outcome: dict = {}

    async def wait() -> None:
        outcome["cookies"] = await channel.request_cookies(profile_id, timeout=10)

    future = app_client.portal.start_task_soon(wait)
    return future, outcome


def _poll_request_id(app_client: TestClient, profile_id: str, token: str) -> str:
    request_id = None
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not request_id:
        resp = app_client.get(
            f"/ext/cookie-pull/{profile_id}/pending",
            headers={"X-Profile-Token": token, "X-Forwarded-For": "127.0.0.1"},
        )
        assert resp.status_code == 200
        request_id = resp.json()["request_id"]
        if not request_id:
            time.sleep(0.05)
    assert request_id
    return request_id


def test_extension_endpoints_round_trip(app_client: TestClient, sample_profile):
    channel = main.browser_mgr.cookie_pulls
    profile_id = sample_profile["id"]
    token = channel.register_token(profile_id)
    future, outcome = _start_http_waiter(app_client, channel, profile_id)

    request_id = _poll_request_id(app_client, profile_id, token)

    resp = app_client.post(
        f"/ext/cookie-pull/{profile_id}/result",
        headers={"X-Profile-Token": token, "X-Forwarded-For": "127.0.0.1"},
        json={"request_id": request_id, "cookies": EXTENSION_COOKIES},
    )
    assert resp.status_code == 200
    future.result(timeout=5)
    assert outcome["cookies"] == EXTENSION_COOKIES


def test_extension_endpoints_reject_bad_tokens(app_client: TestClient, sample_profile):
    channel = main.browser_mgr.cookie_pulls
    profile_id = sample_profile["id"]
    token = channel.register_token(profile_id)
    future, outcome = _start_http_waiter(app_client, channel, profile_id)

    # A wrong token learns nothing about the pending request…
    resp = app_client.get(
        f"/ext/cookie-pull/{profile_id}/pending",
        headers={"X-Profile-Token": "wrong", "X-Forwarded-For": "127.0.0.1"},
    )
    assert resp.json() == {"request_id": None}

    request_id = _poll_request_id(app_client, profile_id, token)

    # …and cannot answer it either.
    resp = app_client.post(
        f"/ext/cookie-pull/{profile_id}/result",
        headers={"X-Profile-Token": "wrong", "X-Forwarded-For": "127.0.0.1"},
        json={"request_id": request_id, "cookies": EXTENSION_COOKIES},
    )
    assert resp.status_code == 403
    resp = app_client.post(
        f"/ext/cookie-pull/{profile_id}/result",
        headers={"X-Profile-Token": token, "X-Forwarded-For": "127.0.0.1"},
        json={"request_id": "not-the-pending-one", "cookies": EXTENSION_COOKIES},
    )
    assert resp.status_code == 403

    # The real answer still lands.
    resp = app_client.post(
        f"/ext/cookie-pull/{profile_id}/result",
        headers={"X-Profile-Token": token, "X-Forwarded-For": "127.0.0.1"},
        json={"request_id": request_id, "cookies": EXTENSION_COOKIES},
    )
    assert resp.status_code == 200
    future.result(timeout=5)
    assert outcome["cookies"] == EXTENSION_COOKIES


def test_export_endpoint_surfaces_the_readable_error(app_client: TestClient, sample_profile, monkeypatch):
    _patch_pull(monkeypatch, error=CookiePullError("这个浏览器是普通模式启动的"))

    resp = app_client.get(f"/api/profiles/{sample_profile['id']}/cookies/export")

    assert resp.status_code == 409
    assert "普通模式" in resp.json()["detail"]


def test_cookie_vault_autosave_bootstrap_and_explicit_clear(
    app_client: TestClient, sample_profile
):
    from pathlib import Path
    from backend import database as db
    from backend.browser_manager import _sync_cookie_import_extension

    profile_id = sample_profile["id"]
    token = main.browser_mgr.cookie_pulls.register_token(profile_id)
    try:
        # Bad token rejected on both /autosave and /bootstrap
        bad = app_client.post(
            f"/ext/cookie-pull/{profile_id}/autosave",
            headers={"X-Profile-Token": "wrong", "X-Forwarded-For": "127.0.0.1"},
            json={"cookies": EXTENSION_COOKIES},
        )
        assert bad.status_code == 403
        bad_boot = app_client.get(
            f"/ext/cookie-pull/{profile_id}/bootstrap",
            headers={"X-Profile-Token": "wrong", "X-Forwarded-For": "127.0.0.1"},
        )
        assert bad_boot.status_code == 403

        # Valid token stores only persistent cookies (filtering session cookies)
        ok = app_client.post(
            f"/ext/cookie-pull/{profile_id}/autosave",
            headers={"X-Profile-Token": token, "X-Forwarded-For": "127.0.0.1"},
            json={"cookies": EXTENSION_COOKIES},
        )
        assert ok.status_code == 200
        vault_raw = db.get_cookie_vault(profile_id)
        assert vault_raw is not None
        assert SECRET_VALUE in vault_raw

        # Next launch writes runtime_config.json + static service_worker.js (zero plaintext cookies on disk)
        ext_dir = _sync_cookie_import_extension(
            Path(sample_profile["user_data_dir"]),
            json.dumps([{"name": "__Host-GAPS", "value": "gaps-val", "domain": "accounts.google.com", "path": "/", "secure": True, "hostOnly": True}]),
            pull_config={
                "apiBase": "http://127.0.0.1:8080",
                "profileId": profile_id,
                "token": token,
                "portableCookies": True,
            },
            vault_raw=vault_raw,
            cookie_pulls=main.browser_mgr.cookie_pulls,
        )
        assert ext_dir is not None
        assert not (ext_dir / "cookies.json").exists()
        worker_js = (ext_dir / "service_worker.js").read_text(encoding="utf-8")
        assert token not in worker_js
        assert SECRET_VALUE not in worker_js
        assert "gaps-val" not in worker_js
        assert "VAULT_COOKIES" not in worker_js
        assert 'chrome.runtime.getURL("runtime_config.json")' in worker_js

        runtime_cfg = json.loads((ext_dir / "runtime_config.json").read_text(encoding="utf-8"))
        assert runtime_cfg == {
            "apiBase": "http://127.0.0.1:8080",
            "profileId": profile_id,
            "token": token,
            "portableCookies": True,
        }

        # /bootstrap serves in-memory payload ONCE, then empties on repeat read
        boot1 = app_client.get(
            f"/ext/cookie-pull/{profile_id}/bootstrap",
            headers={"X-Profile-Token": token, "X-Forwarded-For": "127.0.0.1"},
        )
        assert boot1.status_code == 200
        boot1_data = boot1.json()
        assert boot1_data["cookies_payload"]["cookies"][0]["name"] == "__Host-GAPS"
        assert boot1_data["vault_cookies"][0]["value"] == SECRET_VALUE

        boot2 = app_client.get(
            f"/ext/cookie-pull/{profile_id}/bootstrap",
            headers={"X-Profile-Token": token, "X-Forwarded-For": "127.0.0.1"},
        )
        assert boot2.status_code == 200
        assert boot2.json() == {"cookies_payload": None, "vault_cookies": []}

        # Explicit user cookie clear wipes Cookie Vault so zombie LSID/__Host-GAPS cannot return
        cleared = app_client.post(
            f"/ext/cookie-pull/{profile_id}/autosave",
            headers={"X-Profile-Token": token, "X-Forwarded-For": "127.0.0.1"},
            json={"cookies": [], "explicit_clear": True},
        )
        assert cleared.status_code == 200
        assert cleared.json()["cleared"] is True
        assert db.get_cookie_vault(profile_id) is None
    finally:
        main.browser_mgr.cookie_pulls.drop(profile_id)


def test_cookie_importer_worker_js_handles_403_circuit_breaker_and_explicit_clear_in_node(tmp_path):
    import shutil
    import subprocess
    from backend.browser_manager import COOKIE_IMPORTER_WORKER_JS

    if shutil.which("node") is None:
        pytest.skip("needs Node.js")

    harness = r"""
const vm = require("node:vm");
const workerCode = process.env.WORKER_CODE;
const scenario = process.env.SCENARIO;

const listeners = {};
const calls = [];
let runtimeConfig = JSON.parse(process.env.INITIAL_CONFIG);
let liveCookies = JSON.parse(process.env.INITIAL_LIVE_COOKIES);
const setCalls = [];
const storage = {};

const chrome = {
  runtime: {
    getURL: (p) => `chrome-extension://ext/${p}`,
    onInstalled: { addListener: (fn) => { listeners.onInstalled = fn; } },
    onStartup: { addListener: (fn) => { listeners.onStartup = fn; } },
  },
  storage: {
    local: {
      get: async (k) => ({ [k]: storage[k] }),
      set: async (obj) => Object.assign(storage, obj),
    },
  },
  cookies: {
    getAll: async () => liveCookies,
    set: async (details) => { setCalls.push(details); return details; },
    onChanged: { addListener: (fn) => { listeners.onChanged = fn; } },
  },
  alarms: {
    create: () => {},
    onAlarm: { addListener: () => {} },
  },
};

const pendingTimers = [];
let autosave403Count = 0;

const fetchMock = async (url, opts = {}) => {
  if (url === "chrome-extension://ext/runtime_config.json") {
    return { ok: true, status: 200, json: async () => runtimeConfig };
  }
  calls.push({ url, method: opts.method || "GET", headers: opts.headers || {}, body: opts.body ? JSON.parse(opts.body) : null });
  if (url.endsWith("/bootstrap")) {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        cookies_payload: null,
        vault_cookies: scenario === "restore_host" ? [
          { name: "__Host-GAPS", value: "v1", domain: "accounts.google.com", path: "/", secure: true, hostOnly: true, expirationDate: 1999999999 }
        ] : [],
      }),
    };
  }
  if (url.endsWith("/pending")) {
    return { ok: true, status: 200, json: async () => ({ request_id: null }) };
  }
  if (url.endsWith("/autosave")) {
    if (scenario === "storm_403") {
      autosave403Count += 1;
      return { ok: false, status: 403, json: async () => ({}) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  }
  return { ok: false, status: 404 };
};

const ctx = vm.createContext({
  chrome,
  fetch: fetchMock,
  JSON, Promise, Date, Array, Number, Boolean, String, encodeURIComponent,
  setTimeout: (fn, ms) => {
    // Do not auto-run recursive 4000ms poll loop infinitely
    if (ms === 4000) return 1;
    pendingTimers.push(fn);
    return pendingTimers.length;
  },
  clearTimeout: () => {},
});

vm.runInContext(workerCode, ctx);

(async () => {
  const flush = async () => {
    for (let i = 0; i < 15; i++) {
      const fns = pendingTimers.splice(0);
      for (const fn of fns) fn();
      await new Promise((r) => setImmediate(r));
    }
  };
  await flush();

  if (scenario === "portable_false_explicit_clear") {
    // Normal rotation when portableCookies=false -> must NOT call /autosave
    listeners.onChanged({ removed: false, cause: "overwrite" });
    await flush();
    const beforeClear = calls.filter((c) => c.url.endsWith("/autosave")).length;

    // Explicit clear emptying persistent cookies -> MUST send explicit_clear: true
    liveCookies = [];
    listeners.onChanged({ removed: true, cause: "explicit" });
    await flush();
    const autosaves = calls.filter((c) => c.url.endsWith("/autosave"));
    process.stdout.write(JSON.stringify({ beforeClear, autosaves }));
  } else if (scenario === "storm_403") {
    // Trigger 10 cookie changes after 403 -> circuit breaker must stop autosave!
    for (let i = 0; i < 10; i++) {
      listeners.onChanged({ removed: false, cause: "overwrite" });
      await flush();
    }
    const autosaves = calls.filter((c) => c.url.endsWith("/autosave"));
    process.stdout.write(JSON.stringify({ autosaveCount: autosaves.length }));
  } else if (scenario === "restore_host") {
    process.stdout.write(JSON.stringify({ setCalls }));
  }
})();
"""
    base_env = {
        **dict(__import__("os").environ),
        "WORKER_CODE": COOKIE_IMPORTER_WORKER_JS,
    }

    # Scenario A: portableCookies=false skips background autosaves, but sends explicit_clear when cleared
    res_a = subprocess.run(
        ["node", "-e", harness],
        env={
            **base_env,
            "SCENARIO": "portable_false_explicit_clear",
            "INITIAL_CONFIG": json.dumps({"apiBase": "http://127.0.0.1:8080", "profileId": "p1", "token": "t1", "portableCookies": False}),
            "INITIAL_LIVE_COOKIES": json.dumps([{"name": "SID", "value": "x", "session": False, "expirationDate": 1999999999}]),
        },
        capture_output=True, text=True, check=True, timeout=15,
    )
    out_a = json.loads(res_a.stdout)
    assert out_a["beforeClear"] == 0
    assert len(out_a["autosaves"]) == 1
    assert out_a["autosaves"][0]["body"] == {"cookies": [], "explicit_clear": True}

    # Scenario B: 403 trips autosaveDisabled circuit breaker immediately (no 10,000x 403 storm)
    res_b = subprocess.run(
        ["node", "-e", harness],
        env={
            **base_env,
            "SCENARIO": "storm_403",
            "INITIAL_CONFIG": json.dumps({"apiBase": "http://127.0.0.1:8080", "profileId": "p1", "token": "stale", "portableCookies": True}),
            "INITIAL_LIVE_COOKIES": json.dumps([{"name": "SID", "value": "x", "session": False, "expirationDate": 1999999999}]),
        },
        capture_output=True, text=True, check=True, timeout=15,
    )
    out_b = json.loads(res_b.stdout)
    assert out_b["autosaveCount"] == 1

    # Scenario C: __Host-GAPS restored without domain attribute
    res_c = subprocess.run(
        ["node", "-e", harness],
        env={
            **base_env,
            "SCENARIO": "restore_host",
            "INITIAL_CONFIG": json.dumps({"apiBase": "http://127.0.0.1:8080", "profileId": "p1", "token": "t1", "portableCookies": True}),
            "INITIAL_LIVE_COOKIES": json.dumps([]),
        },
        capture_output=True, text=True, check=True, timeout=15,
    )
    out_c = json.loads(res_c.stdout)
    assert len(out_c["setCalls"]) == 1
    assert out_c["setCalls"][0]["name"] == "__Host-GAPS"
    assert out_c["setCalls"][0]["url"] == "https://accounts.google.com/"
    assert "domain" not in out_c["setCalls"][0]
