"""Kernel center: license-aware updates, cached versions, settings."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from starlette.testclient import TestClient

from backend import kernel, main
from backend.cloak_runtime import CloakRuntimeInfo

FREE_KEY = ({"tier": "free", "valid": True}, True)
PAID_KEY = ({"tier": "pro", "valid": True, "expires": "2027-01-01"}, True)
NO_KEY = ({"tier": "free"}, False)


@pytest.fixture()
def wrapper(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Fake the cloakbrowser submodules the kernel center calls into."""
    cache = tmp_path / "cache"
    cache.mkdir()
    state = types.SimpleNamespace(license=NO_KEY, effective={"version": "146.0.7680.177.5"}, cache=cache)

    cli = types.ModuleType("cloakbrowser.__main__")
    cli._resolve_license = lambda: state.license
    cli._effective_binary = lambda entitled, quick=True: {
        "pinned": False,
        "bundled_version": "146.0.7680.177.5",
        "installed": True,
        **state.effective,
    }
    download = types.ModuleType("cloakbrowser.download")
    download.check_for_update = MagicMock(return_value=None)
    download.check_for_pro_update = MagicMock(return_value=None)
    download._get_latest_chromium_version = MagicMock(return_value="146.0.7680.177.5")
    license_mod = types.ModuleType("cloakbrowser.license")
    license_mod.resolve_license_key = lambda _key=None: "cb_test"
    license_mod.get_pro_latest_release = MagicMock(
        return_value=types.SimpleNamespace(version="155.0.1.1.1")
    )
    for name, mod in {
        "cloakbrowser.__main__": cli,
        "cloakbrowser.download": download,
        "cloakbrowser.license": license_mod,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)

    config = sys.modules["cloakbrowser.config"]
    monkeypatch.setattr(config, "get_cache_dir", lambda: cache, raising=False)
    monkeypatch.setattr(config, "get_platform_tag", lambda: "darwin-arm64", raising=False)
    monkeypatch.setattr(
        config,
        "_version_newer",
        lambda a, b: tuple(map(int, a.split("."))) > tuple(map(int, b.split("."))),
        raising=False,
    )
    monkeypatch.setattr(config, "normalize_requested_version", lambda v: v.strip(), raising=False)
    for env in (kernel.ENV_AUTO_UPDATE, kernel.ENV_RELEASE_CHANNEL, kernel.ENV_PINNED_VERSION):
        monkeypatch.delenv(env, raising=False)
    state.download = download
    state.license_mod = license_mod
    return state


def _verified(version: str, verified: bool = True):
    return lambda *, ensure_binary: CloakRuntimeInfo(
        wrapper_version="0.6.2",
        configured_version="146.0.7680.177.5",
        effective_version=version,
        platform="darwin-arm64",
        binary_path=Path(f"/cache/chromium-{version}/Chromium"),
        binary_version=version if verified else "145.0.0.0",
        binary_verified=verified,
    )


def _make_kernel(cache: Path, name: str, size: int = 10) -> None:
    (cache / name).mkdir()
    (cache / name / "chrome").write_bytes(b"x" * size)


# ── Update ───────────────────────────────────────────────────────────────────


def test_keyed_update_uses_the_pro_channel_not_the_free_one(
    app_client: TestClient, wrapper, monkeypatch: pytest.MonkeyPatch,
):
    wrapper.license = FREE_KEY
    wrapper.effective = {"version": "154.0.8037.57.1"}
    wrapper.download.check_for_pro_update.return_value = "155.0.1.1.1"
    monkeypatch.setattr(kernel, "inspect_cloak_runtime", _verified("155.0.1.1.1"))

    resp = app_client.post("/api/kernel/update")

    assert resp.status_code == 200
    wrapper.download.check_for_pro_update.assert_called_once_with("cb_test", "stable")
    wrapper.download.check_for_update.assert_not_called()
    body = resp.json()
    assert body["updated"] is True
    assert body["current_version"] == "154.0.8037.57.1"
    assert body["installed_version"] == "155.0.1.1.1"
    assert body["restart_required"] is True


def test_keyless_update_uses_the_free_channel(app_client: TestClient, wrapper, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(kernel, "inspect_cloak_runtime", _verified("146.0.7680.177.5"))

    resp = app_client.post("/api/browser/update")

    assert resp.status_code == 200
    wrapper.download.check_for_update.assert_called_once_with()
    wrapper.download.check_for_pro_update.assert_not_called()
    assert resp.json()["updated"] is False
    assert "已是最新" in resp.json()["message"]


def test_update_fails_when_the_downloaded_binary_does_not_verify(
    app_client: TestClient, wrapper, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(kernel, "inspect_cloak_runtime", _verified("150.0.0.0.1", verified=False))

    resp = app_client.post("/api/kernel/update")

    assert resp.status_code == 502
    assert "未通过版本核对" in resp.json()["detail"]


def test_pinned_kernel_is_not_replaced_by_update(app_client: TestClient, wrapper, monkeypatch: pytest.MonkeyPatch):
    main.db.set_setting(kernel.SETTING_PINNED_VERSION, "146.0.7680.177.5")
    monkeypatch.setattr(kernel, "inspect_cloak_runtime", _verified("146.0.7680.177.5"))

    resp = app_client.post("/api/kernel/update")

    assert resp.status_code == 200
    wrapper.download.check_for_update.assert_not_called()
    assert "已锁定" in resp.json()["message"]


# ── Check ────────────────────────────────────────────────────────────────────


def test_check_reports_newer_pro_build(app_client: TestClient, wrapper):
    wrapper.license = FREE_KEY
    wrapper.effective = {"version": "154.0.8037.57.1"}

    resp = app_client.post("/api/kernel/check")

    assert resp.status_code == 200
    assert resp.json() == {
        "current_version": "154.0.8037.57.1",
        "latest_version": "155.0.1.1.1",
        "update_available": True,
        "pinned": False,
    }


def test_check_reports_offline_server(app_client: TestClient, wrapper):
    wrapper.download._get_latest_chromium_version.return_value = None

    resp = app_client.post("/api/kernel/check")

    assert resp.status_code == 502
    assert "发布服务器" in resp.json()["detail"]


# ── Overview ─────────────────────────────────────────────────────────────────


def test_overview_lists_cached_kernels_and_marks_the_one_in_use(app_client: TestClient, wrapper):
    wrapper.license = FREE_KEY
    in_use = wrapper.cache / "chromium-154.0.8037.57.1-pro"
    wrapper.effective = {"version": "154.0.8037.57.1", "cache_dir": str(in_use)}
    _make_kernel(wrapper.cache, "chromium-145.0.7632.109.2", size=5)
    _make_kernel(wrapper.cache, "chromium-154.0.8037.57.1-pro", size=7)
    (wrapper.cache / "geoip").mkdir()
    (wrapper.cache / "license.key").write_text("secret")

    resp = app_client.get("/api/kernel")

    assert resp.status_code == 200
    body = resp.json()
    assert body["version"] == "154.0.8037.57.1"
    assert body["license"] == {
        "tier": "free", "plan": "free", "expires": None, "can_pin": False, "key_stored": True,
    }
    assert "secret" not in resp.text
    assert [(k["name"], k["pro"], k["size_bytes"], k["in_use"]) for k in body["installed_kernels"]] == [
        ("chromium-154.0.8037.57.1-pro", True, 7, True),
        ("chromium-145.0.7632.109.2", False, 5, False),
    ]
    assert body["settings"] == {"auto_update": True, "release_channel": "stable", "pinned_version": None}


def test_paid_and_keyless_licenses_can_pin(wrapper):
    wrapper.license = PAID_KEY
    assert kernel.resolve_license().tier == "paid"
    assert kernel.resolve_license().can_pin is True
    wrapper.license = NO_KEY
    assert kernel.resolve_license().tier == "none"
    assert kernel.resolve_license().can_pin is True
    wrapper.license = ({"tier": "invalid", "valid": False}, False)
    assert kernel.resolve_license().can_pin is False


# ── License key ────────────────────────────────────────────────────────────

VALID_FAKE_KEY = "cb_test_fixture_000"
BOGUS_FAKE_KEY = "cb_test_fixture_999"


@pytest.fixture()
def license_files(wrapper, monkeypatch: pytest.MonkeyPatch):
    """Resolve the fake license from the key file, like the real wrapper:
    no file → keyless, the valid fake key → free tier, anything else → invalid."""
    cache = wrapper.cache

    def resolve():
        try:
            content = (cache / "license.key").read_text().strip()
        except OSError:
            content = ""
        if not content:
            return NO_KEY
        if content == VALID_FAKE_KEY:
            return FREE_KEY
        return ({"tier": "invalid", "valid": False}, False)

    monkeypatch.setattr(sys.modules["cloakbrowser.__main__"], "_resolve_license", resolve)
    monkeypatch.delenv("CLOAKBROWSER_LICENSE_KEY", raising=False)
    return cache


def test_save_valid_license_key(app_client: TestClient, license_files):
    resp = app_client.post("/api/kernel/license", json={"license_key": VALID_FAKE_KEY})

    assert resp.status_code == 200
    body = resp.json()
    assert body["license"]["tier"] == "free"
    assert body["license"]["key_stored"] is True
    assert (license_files / "license.key").read_text().strip() == VALID_FAKE_KEY
    assert VALID_FAKE_KEY not in resp.text


def test_save_invalid_key_rolls_back_to_no_key(app_client: TestClient, license_files):
    resp = app_client.post("/api/kernel/license", json={"license_key": BOGUS_FAKE_KEY})

    assert resp.status_code == 400
    assert "没有通过官方验证" in resp.json()["detail"]
    assert BOGUS_FAKE_KEY not in resp.text
    assert not (license_files / "license.key").exists()
    follow = app_client.get("/api/kernel")
    assert follow.json()["license"]["tier"] == "none"
    assert follow.json()["license"]["key_stored"] is False


def test_save_invalid_key_keeps_the_previous_working_key(app_client: TestClient, license_files):
    assert app_client.post(
        "/api/kernel/license", json={"license_key": VALID_FAKE_KEY}
    ).status_code == 200

    resp = app_client.post("/api/kernel/license", json={"license_key": BOGUS_FAKE_KEY})

    assert resp.status_code == 400
    assert (license_files / "license.key").read_text().strip() == VALID_FAKE_KEY
    assert app_client.get("/api/kernel").json()["license"]["tier"] == "free"


def test_remove_license_key(app_client: TestClient, license_files):
    assert app_client.post(
        "/api/kernel/license", json={"license_key": VALID_FAKE_KEY}
    ).status_code == 200

    resp = app_client.delete("/api/kernel/license")

    assert resp.status_code == 200
    assert resp.json()["license"]["tier"] == "none"
    assert resp.json()["license"]["key_stored"] is False
    assert not (license_files / "license.key").exists()
    # Removing again is a no-op, not an error.
    assert app_client.delete("/api/kernel/license").status_code == 200


def test_save_blank_key_is_rejected(app_client: TestClient, license_files):
    resp = app_client.post("/api/kernel/license", json={"license_key": "   "})

    assert resp.status_code == 400
    assert not (license_files / "license.key").exists()


def test_env_provided_key_blocks_panel_save(
    app_client: TestClient, license_files, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("CLOAKBROWSER_LICENSE_KEY", "cb_env_fixture_111")

    resp = app_client.post("/api/kernel/license", json={"license_key": VALID_FAKE_KEY})

    assert resp.status_code == 400
    assert "CLOAKBROWSER_LICENSE_KEY" in resp.json()["detail"]
    assert "cb_env_fixture_111" not in resp.text
    assert not (license_files / "license.key").exists()


# ── Settings ─────────────────────────────────────────────────────────────────


def test_settings_are_saved_and_exported_to_the_wrapper_env(app_client: TestClient, wrapper):
    import os

    wrapper.license = PAID_KEY
    resp = app_client.put("/api/kernel/settings", json={
        "auto_update": False, "release_channel": "preview", "pinned_version": "154.0.8037.57.1",
    })

    assert resp.status_code == 200
    assert resp.json()["settings"]["pinned_version"] == "154.0.8037.57.1"
    assert os.environ[kernel.ENV_AUTO_UPDATE] == "false"
    assert os.environ[kernel.ENV_RELEASE_CHANNEL] == "preview"
    assert os.environ[kernel.ENV_PINNED_VERSION] == "154.0.8037.57.1"

    resp = app_client.put("/api/kernel/settings", json={"auto_update": True, "release_channel": "stable"})
    assert resp.json()["settings"]["pinned_version"] is None
    assert kernel.ENV_AUTO_UPDATE not in os.environ
    assert kernel.ENV_RELEASE_CHANNEL not in os.environ
    assert kernel.ENV_PINNED_VERSION not in os.environ
    assert main.db.get_setting(kernel.SETTING_PINNED_VERSION) is None


def test_free_key_cannot_pin(app_client: TestClient, wrapper):
    wrapper.license = FREE_KEY

    resp = app_client.put("/api/kernel/settings", json={"pinned_version": "154.0.8037.57.1"})

    assert resp.status_code == 400
    assert "不能锁定" in resp.json()["detail"]


def test_env_set_by_hand_survives_until_settings_are_saved(monkeypatch: pytest.MonkeyPatch, tmp_db: Path):
    environ = {kernel.ENV_AUTO_UPDATE: "false"}
    assert kernel.has_saved_settings(main.db.get_setting) is False
    main.db.set_setting(kernel.SETTING_AUTO_UPDATE, "true")
    assert kernel.has_saved_settings(main.db.get_setting) is True
    kernel.apply_settings(kernel.read_settings(main.db.get_setting), environ)
    assert environ == {}


# ── Delete ───────────────────────────────────────────────────────────────────


def test_delete_old_kernel_frees_space(app_client: TestClient, wrapper):
    wrapper.effective = {"version": "146.0.7680.177.5", "cache_dir": str(wrapper.cache / "chromium-146.0.7680.177.5")}
    _make_kernel(wrapper.cache, "chromium-145.0.7632.109.2", size=9)

    resp = app_client.delete("/api/kernel/versions/chromium-145.0.7632.109.2")

    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "freed_bytes": 9}
    assert not (wrapper.cache / "chromium-145.0.7632.109.2").exists()


def test_delete_refuses_the_kernel_in_use(app_client: TestClient, wrapper):
    name = "chromium-146.0.7680.177.5"
    wrapper.effective = {"version": "146.0.7680.177.5", "cache_dir": str(wrapper.cache / name)}
    _make_kernel(wrapper.cache, name)

    resp = app_client.delete(f"/api/kernel/versions/{name}")

    assert resp.status_code == 400
    assert (wrapper.cache / name).exists()


@pytest.mark.parametrize("name", ["geoip", "license.key", "chromium-..", "chromium-1.2.3.4-pro.bak"])
def test_delete_only_touches_kernel_folders(app_client: TestClient, wrapper, name: str):
    resp = app_client.delete(f"/api/kernel/versions/{name}")
    assert resp.status_code in {400, 404}


def test_delete_waits_for_browsers_to_close(app_client: TestClient, wrapper, monkeypatch: pytest.MonkeyPatch):
    _make_kernel(wrapper.cache, "chromium-145.0.7632.109.2")
    monkeypatch.setitem(main.browser_mgr.running, "p1", MagicMock())

    resp = app_client.delete("/api/kernel/versions/chromium-145.0.7632.109.2")

    assert resp.status_code == 409
    assert (wrapper.cache / "chromium-145.0.7632.109.2").exists()


def test_same_pro_build_is_not_reported_as_an_update(
    app_client: TestClient, wrapper, monkeypatch: pytest.MonkeyPatch,
):
    wrapper.license = FREE_KEY
    wrapper.effective = {"version": "154.0.8037.57.1"}
    monkeypatch.setattr(kernel, "inspect_cloak_runtime", lambda *, ensure_binary: CloakRuntimeInfo(
        wrapper_version="0.6.2",
        configured_version="146.0.7680.177.5",
        effective_version="154.0.8037.57.1",
        platform="darwin-arm64",
        binary_path=Path("/cache/chromium-154.0.8037.57.1-pro/Chromium"),
        binary_version="154.0.8037.57.1-pro",
        binary_verified=True,
    ))

    resp = app_client.post("/api/kernel/update")

    assert resp.status_code == 200
    assert resp.json()["updated"] is False
    assert resp.json()["restart_required"] is False
    assert "已是最新" in resp.json()["message"]


def _make_platform_kernel_exe(cache: Path, dir_name: str) -> Path:
    kdir = cache / dir_name
    if sys.platform == "darwin":
        exe = kdir / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
    elif sys.platform == "win32":
        exe = kdir / "chrome.exe"
    else:
        exe = kdir / "chrome"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"#!/bin/sh\n")
    exe.chmod(0o755)
    return exe


@pytest.mark.asyncio
async def test_existing_profiles_keep_old_kernel_while_new_profiles_bind_latest(
    app_client: TestClient, wrapper, monkeypatch: pytest.MonkeyPatch,
):
    from unittest.mock import AsyncMock
    from backend import browser_manager as bm_mod
    from backend import database as db
    from backend.browser_manager import BrowserManager
    from backend.runtime import RuntimeConfig

    wrapper.license = FREE_KEY
    exe_156 = _make_platform_kernel_exe(wrapper.cache, "chromium-156.0.8078.47.1-pro")
    exe_158 = _make_platform_kernel_exe(wrapper.cache, "chromium-158.0.8127.36.1-pro")
    wrapper.effective = {"version": "158.0.8127.36.1", "cache_dir": str(exe_158.parents[3] if sys.platform == "darwin" else exe_158.parent)}

    # 1. Pre-existing profile created on 156 (with --fingerprint-brand-version=.80 in Last Version)
    old_profile = db.create_profile(name="Old Gmail 156", browser_engine="cloakbrowser", platform="macos")
    udd_old = Path(old_profile["user_data_dir"])
    udd_old.mkdir(parents=True, exist_ok=True)
    (udd_old / "Last Version").write_text("156.0.8078.80\n", encoding="utf-8")

    # init_db backfills kernel_version -> 156.0.8078.47.1
    db.init_db()
    refreshed_old = db.get_profile(old_profile["id"])
    assert refreshed_old["kernel_version"] == "156.0.8078.47.1"

    # Kernel center marks 156 as in_use (profiles_count=1) and refuses deletion!
    overview = app_client.get("/api/kernel").json()
    by_name = {k["name"]: k for k in overview["installed_kernels"]}
    assert by_name["chromium-156.0.8078.47.1-pro"]["in_use"] is True
    assert by_name["chromium-156.0.8078.47.1-pro"]["profiles_count"] == 1
    del_resp = app_client.delete("/api/kernel/versions/chromium-156.0.8078.47.1-pro")
    assert del_resp.status_code == 400
    assert "保持在这个旧内核" in del_resp.json()["detail"]

    # 2. Launching the old profile runs exe_156 (NOT 158!)
    launched_calls: list[dict] = []

    def fake_manual_launch(**kwargs):
        launched_calls.append(kwargs)
        proc = MagicMock()
        proc.poll.return_value = None
        proc._cloak_binary_path = kwargs.get("binary_path") or exe_158
        return proc

    monkeypatch.setattr(bm_mod, "_launch_cloakbrowser_manual_process", fake_manual_launch)
    monkeypatch.setattr(bm_mod, "get_effective_chromium_version", lambda: "158.0.8127.36.1")
    monkeypatch.setattr(bm_mod, "fetch_proxy_geo", AsyncMock(return_value={"ip": "198.51.100.1"}))

    mgr = BrowserManager(RuntimeConfig("macos", "native", "native-window", db.DATA_DIR))
    monkeypatch.setattr(mgr, "_wait_for_manual_start", AsyncMock())
    monkeypatch.setattr(mgr, "_watch_process", AsyncMock())
    monkeypatch.setattr(mgr, "_watch_macos_windows", AsyncMock())
    monkeypatch.setattr(mgr, "_watch_language_choice", AsyncMock())

    await mgr.launch(refreshed_old, launch_mode="manual")
    assert launched_calls[-1]["binary_path"] == exe_156
    assert launched_calls[-1]["kernel_version"] == "156.0.8078.47.1"

    # 3. Brand-new profile launches on latest (158) and permanently binds to 158.0.8127.36.1
    new_profile = db.create_profile(name="New Profile 158", browser_engine="cloakbrowser", platform="macos")
    assert new_profile["kernel_version"] is None
    await mgr.launch(new_profile, launch_mode="manual")
    assert "binary_path" not in launched_calls[-1]
    assert db.get_profile(new_profile["id"])["kernel_version"] == "158.0.8127.36.1"
    assert mgr.running[new_profile["id"]].uses_pro_seat is True

    # 4. Brand-new profile explicitly pinned to 145 open-source kernel runs 145 non-Pro binary
    # and does NOT consume a Pro license seat (uses_pro_seat is False)!
    from backend import cloak_runtime

    exe_145 = _make_platform_kernel_exe(wrapper.cache, "chromium-145.0.7632.109.2")
    cloak_runtime._KERNEL_SCAN_CACHE.clear()
    oss_profile = db.create_profile(
        name="Multi-Open 145",
        browser_engine="cloakbrowser",
        kernel_version="145.0.7632.109.2",
        platform="macos",
    )
    assert oss_profile["kernel_version"] == "145.0.7632.109.2"
    running_145 = await mgr.launch(oss_profile, launch_mode="manual")
    assert launched_calls[-1]["binary_path"] == exe_145
    assert launched_calls[-1]["kernel_version"] == "145.0.7632.109.2"
    assert running_145.uses_pro_seat is False


def test_upgrade_bound_profiles_migrates_old_pro_and_unlocks_deletion(
    app_client: TestClient, wrapper, monkeypatch: pytest.MonkeyPatch,
):
    from backend import cloak_runtime
    from backend import database as db
    from backend import main as main_mod

    wrapper.license = FREE_KEY
    _make_platform_kernel_exe(wrapper.cache, "chromium-156.0.8078.47.1-pro")
    _make_platform_kernel_exe(wrapper.cache, "chromium-158.0.8127.36.1-pro")
    exe_159 = _make_platform_kernel_exe(wrapper.cache, "chromium-159.0.8154.58.1-pro")
    _make_platform_kernel_exe(wrapper.cache, "chromium-145.0.7632.109.2")
    cloak_runtime._KERNEL_SCAN_CACHE.clear()
    wrapper.effective = {
        "version": "159.0.8154.58.1",
        "cache_dir": str(exe_159.parents[3] if sys.platform == "darwin" else exe_159.parent),
    }

    p_156 = db.create_profile(name="Old 156", browser_engine="cloakbrowser", kernel_version="156.0.8078.47.1", platform="macos")
    p_156_del = db.create_profile(name="Deleted 156", browser_engine="cloakbrowser", kernel_version="156.0.8078.47.1", platform="macos")
    db.delete_profile(p_156_del["id"])
    p_158 = db.create_profile(name="Old 158", browser_engine="cloakbrowser", kernel_version="158.0.8127.36.1", platform="macos")
    p_158_running = db.create_profile(name="Running 158", browser_engine="cloakbrowser", kernel_version="158.0.8127.36.1", platform="macos")
    p_145 = db.create_profile(name="OSS 145", browser_engine="cloakbrowser", kernel_version="145.0.7632.109.2", platform="macos")
    p_chrome = db.create_profile(name="Native Chrome", browser_engine="system_chrome", platform="macos")

    # 1. Targeted migration of 156 -> 159 migrates both active and soft-deleted 156 profiles,
    # leaving 158, 145 OSS, and system_chrome untouched and unlocking deletion of 156.
    res_156 = app_client.post(
        "/api/kernel/upgrade-profiles",
        json={"from_version": "156.0.8078.47.1", "target_version": "159.0.8154.58.1"},
    )
    assert res_156.status_code == 200
    body_156 = res_156.json()
    assert body_156["upgraded_count"] == 2
    assert body_156["skipped_running_count"] == 0
    assert body_156["target_version"] == "159.0.8154.58.1"
    assert db.get_profile(p_156["id"])["kernel_version"] == "159.0.8154.58.1"
    assert db.get_profile(p_156_del["id"])["kernel_version"] == "159.0.8154.58.1"
    assert db.get_profile(p_158["id"])["kernel_version"] == "158.0.8127.36.1"
    assert db.get_profile(p_145["id"])["kernel_version"] == "145.0.7632.109.2"
    assert db.get_profile(p_chrome["id"])["kernel_version"] is None

    by_name = {k["name"]: k for k in body_156["overview"]["installed_kernels"]}
    assert by_name["chromium-156.0.8078.47.1-pro"]["profiles_count"] == 0
    assert by_name["chromium-156.0.8078.47.1-pro"]["in_use"] is False
    assert app_client.delete("/api/kernel/versions/chromium-156.0.8078.47.1-pro").status_code == 200

    # 2. Bulk migration skips running profiles and never touches 145 OSS.
    monkeypatch.setattr(main_mod.browser_mgr, "running", {p_158_running["id"]: object()})
    res_all = app_client.post("/api/kernel/upgrade-profiles", json={})
    assert res_all.status_code == 200
    body_all = res_all.json()
    assert body_all["upgraded_count"] == 1
    assert body_all["skipped_running_count"] == 1
    assert db.get_profile(p_158["id"])["kernel_version"] == "159.0.8154.58.1"
    assert db.get_profile(p_158_running["id"])["kernel_version"] == "158.0.8127.36.1"
    assert db.get_profile(p_145["id"])["kernel_version"] == "145.0.7632.109.2"

    # 3. Refuses downgrade and refuses bulk-migrating open-source 145 onto Pro.
    assert app_client.post(
        "/api/kernel/upgrade-profiles",
        json={"from_version": "159.0.8154.58.1", "target_version": "158.0.8127.36.1"},
    ).status_code == 400
    assert app_client.post(
        "/api/kernel/upgrade-profiles",
        json={"from_version": "145.0.7632.109.2", "target_version": "159.0.8154.58.1"},
    ).status_code == 400


@pytest.mark.asyncio
async def test_launch_auto_recovers_retired_pro_kernel_on_sync_and_post_launch_exit_78(
    app_client: TestClient, wrapper, monkeypatch: pytest.MonkeyPatch,
):
    from unittest.mock import AsyncMock
    from backend import browser_manager as bm_mod
    from backend import cloak_runtime
    from backend import database as db
    from backend.browser_manager import BrowserManager
    from backend.runtime import RuntimeConfig

    wrapper.license = FREE_KEY
    exe_158 = _make_platform_kernel_exe(wrapper.cache, "chromium-158.0.8127.36.1-pro")
    exe_159 = _make_platform_kernel_exe(wrapper.cache, "chromium-159.0.8154.58.1-pro")
    cloak_runtime._KERNEL_SCAN_CACHE.clear()
    wrapper.effective = {
        "version": "159.0.8154.58.1",
        "cache_dir": str(exe_159.parents[3] if sys.platform == "darwin" else exe_159.parent),
    }

    p1 = db.create_profile(name="AutoHeal Sync 158", browser_engine="cloakbrowser", kernel_version="158.0.8127.36.1", platform="macos")
    p2 = db.create_profile(name="AutoHeal Next 158", browser_engine="cloakbrowser", kernel_version="158.0.8127.36.1", platform="macos")
    p3 = db.create_profile(name="AutoHeal PostLaunch 158", browser_engine="cloakbrowser", kernel_version="158.0.8127.36.1", platform="macos")

    launched_calls: list[dict] = []

    def fake_manual_launch(**kwargs):
        launched_calls.append(kwargs)
        proc = MagicMock()
        is_dead_158 = kwargs.get("binary_path") == exe_158
        proc.poll.return_value = 78 if is_dead_158 else None
        proc.returncode = 78 if is_dead_158 else None
        proc._cloak_binary_path = kwargs.get("binary_path") or exe_159
        return proc

    monkeypatch.setattr(bm_mod, "_launch_cloakbrowser_manual_process", fake_manual_launch)
    monkeypatch.setattr(bm_mod, "get_effective_chromium_version", lambda: "159.0.8154.58.1")
    monkeypatch.setattr(bm_mod, "license_host_reachable", lambda **_kw: True)
    monkeypatch.setattr(bm_mod, "MAC_STARTUP_POLL_SECONDS", 0)
    monkeypatch.setattr(bm_mod, "MAC_STARTUP_SETTLE_SECONDS", 0)
    monkeypatch.setattr(bm_mod, "profile_files_open", lambda *_a: True)
    monkeypatch.setattr(bm_mod, "fetch_proxy_geo", AsyncMock(return_value={"ip": "198.51.100.1"}))

    mgr = BrowserManager(RuntimeConfig("macos", "native", "native-window", db.DATA_DIR))
    monkeypatch.setattr(mgr, "_watch_process", AsyncMock())
    monkeypatch.setattr(mgr, "_watch_macos_windows", AsyncMock())
    monkeypatch.setattr(mgr, "_watch_language_choice", AsyncMock())

    # 1. p1 starts on 158 -> exits 78 during startup -> auto-upgrades to 159 & relaunches seamlessly!
    running_p1 = await mgr.launch(p1, launch_mode="manual")
    assert running_p1.kernel_version == "159.0.8154.58.1"
    assert running_p1.recovered_from_retired_kernel is True
    assert db.get_profile(p1["id"])["kernel_version"] == "159.0.8154.58.1"
    assert "158.0.8127.36.1" in mgr._retired_pro_kernels
    assert len(launched_calls) == 2
    assert launched_calls[0]["binary_path"] == exe_158
    assert launched_calls[1]["binary_path"] == exe_159

    # 2. p2 is also pinned to 158, and because 158 is now known retired, it skips 158 on attempt 1!
    launched_calls.clear()
    running_p2 = await mgr.launch(p2, launch_mode="manual")
    assert len(launched_calls) == 1
    assert launched_calls[0].get("binary_path") in (None, exe_159)
    assert running_p2.kernel_version == "159.0.8154.58.1"
    assert db.get_profile(p2["id"])["kernel_version"] == "159.0.8154.58.1"

    # 3. Post-launch delayed exit 78 (e.g. 0.8s after launch inside _watch_process) also auto-heals!
    mgr.clear_retired_pro_kernels()
    launched_calls.clear()
    delayed_proc = MagicMock()
    delayed_proc.poll.return_value = 78
    delayed_proc.returncode = 78
    delayed_proc._cloak_binary_path = exe_158
    running_p3 = bm_mod.RunningProfile(
        profile_id=p3["id"],
        context=None,
        cdp_port=None,
        browser_process=delayed_proc,
        browser_engine="cloakbrowser",
        launch_mode="manual",
        kernel_version="158.0.8127.36.1",
        user_data_dir=Path(p3["user_data_dir"]),
        uses_pro_seat=True,
    )
    mgr.running[p3["id"]] = running_p3
    recovered = await mgr._recover_post_launch_exit_78(p3["id"], running_p3)
    assert recovered is True
    assert p3["id"] in mgr.running
    assert mgr.running[p3["id"]].kernel_version == "159.0.8154.58.1"
    assert mgr.running[p3["id"]].recovered_from_retired_kernel is True
    assert db.get_profile(p3["id"])["kernel_version"] == "159.0.8154.58.1"


def test_resolve_newer_pro_kernel_downloads_update_and_skips_oss(
    app_client: TestClient, wrapper, monkeypatch: pytest.MonkeyPatch,
):
    from backend import cloak_runtime
    from backend import kernel as kernel_mod

    wrapper.license = FREE_KEY
    exe_159 = _make_platform_kernel_exe(wrapper.cache, "chromium-159.0.8154.58.1-pro")
    _make_platform_kernel_exe(wrapper.cache, "chromium-145.0.7632.109.2")
    cloak_runtime._KERNEL_SCAN_CACHE.clear()
    wrapper.effective = {
        "version": "159.0.8154.58.1",
        "cache_dir": str(exe_159.parents[3] if sys.platform == "darwin" else exe_159.parent),
    }

    # Never upgrades 145 open-source kernels.
    assert kernel_mod.resolve_newer_pro_kernel("145.0.7632.109.2", allow_download=True) is None

    # When server has 160 and auto_update is enabled, triggers update and returns 160.
    update_called = {"n": 0}
    monkeypatch.setattr(
        kernel_mod,
        "check_latest",
        lambda _s: {"current_version": "159.0.8154.58.1", "latest_version": "160.0.8200.1.1", "update_available": True, "pinned": False},
    )

    def fake_update(_s):
        update_called["n"] += 1
        exe_160 = _make_platform_kernel_exe(wrapper.cache, "chromium-160.0.8200.1.1-pro")
        cloak_runtime._KERNEL_SCAN_CACHE.clear()
        wrapper.effective = {
            "version": "160.0.8200.1.1",
            "cache_dir": str(exe_160.parents[3] if sys.platform == "darwin" else exe_160.parent),
        }
        return {"updated": True}

    monkeypatch.setattr(kernel_mod, "update", fake_update)
    assert kernel_mod.resolve_newer_pro_kernel("159.0.8154.58.1", allow_download=True) == "160.0.8200.1.1"
    assert update_called["n"] == 1


@pytest.mark.asyncio
async def test_launch_does_not_loop_or_recover_when_license_host_unreachable(
    app_client: TestClient, wrapper, monkeypatch: pytest.MonkeyPatch,
):
    from unittest.mock import AsyncMock
    from backend import browser_manager as bm_mod
    from backend import cloak_runtime
    from backend import database as db
    from backend.browser_manager import BrowserManager
    from backend.runtime import RuntimeConfig

    wrapper.license = FREE_KEY
    exe_158 = _make_platform_kernel_exe(wrapper.cache, "chromium-158.0.8127.36.1-pro")
    exe_159 = _make_platform_kernel_exe(wrapper.cache, "chromium-159.0.8154.58.1-pro")
    cloak_runtime._KERNEL_SCAN_CACHE.clear()
    wrapper.effective = {
        "version": "159.0.8154.58.1",
        "cache_dir": str(exe_159.parents[3] if sys.platform == "darwin" else exe_159.parent),
    }

    p_offline = db.create_profile(name="Offline 158", browser_engine="cloakbrowser", kernel_version="158.0.8127.36.1", platform="macos")
    p_both_dead = db.create_profile(name="BothDead 158", browser_engine="cloakbrowser", kernel_version="158.0.8127.36.1", platform="macos")

    calls: list[dict] = []

    def always_exit_78(**kwargs):
        calls.append(kwargs)
        proc = MagicMock()
        proc.poll.return_value = 78
        proc.returncode = 78
        proc._cloak_binary_path = kwargs.get("binary_path") or exe_159
        return proc

    monkeypatch.setattr(bm_mod, "_launch_cloakbrowser_manual_process", always_exit_78)
    monkeypatch.setattr(bm_mod, "get_effective_chromium_version", lambda: "159.0.8154.58.1")
    monkeypatch.setattr(bm_mod, "MAC_STARTUP_POLL_SECONDS", 0)
    monkeypatch.setattr(bm_mod, "MAC_STARTUP_SETTLE_SECONDS", 0)
    monkeypatch.setattr(bm_mod, "profile_files_open", lambda *_a: True)
    monkeypatch.setattr(bm_mod, "fetch_proxy_geo", AsyncMock(return_value={"ip": "198.51.100.1"}))

    mgr = BrowserManager(RuntimeConfig("macos", "native", "native-window", db.DATA_DIR))

    # 1. When license host is genuinely unreachable, do NOT touch kernel_version or relaunch.
    monkeypatch.setattr(bm_mod, "license_host_reachable", lambda **_kw: False)
    with pytest.raises(bm_mod.BrowserLaunchError, match="授权服务器"):
        await mgr.launch(p_offline, launch_mode="manual")
    assert len(calls) == 1
    assert db.get_profile(p_offline["id"])["kernel_version"] == "158.0.8127.36.1"

    # 2. When license host IS reachable but even the upgraded 159 exits 78, stop after 1 recovery (never loop).
    calls.clear()
    monkeypatch.setattr(bm_mod, "license_host_reachable", lambda **_kw: True)
    with pytest.raises(bm_mod.BrowserLaunchError, match="授权服务器"):
        await mgr.launch(p_both_dead, launch_mode="manual")
    assert len(calls) == 2
    assert calls[0]["binary_path"] == exe_158
    assert calls[1]["binary_path"] == exe_159
