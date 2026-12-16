"""Tests for the real Apple WebKit (JavaScriptCore / Safari) iOS engine."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import subprocess
import sys
import threading

import pytest

from backend import ios_persona, webkit_ios
from backend.browser_manager import BrowserManager
from backend.fingerprint_report import run_fingerprint_probe
from backend.runtime import RuntimeConfig

MAC_ONLY_FONTS = [
    "Lucida Grande", "Geneva", "Monaco", "Menlo", "SF Mono", "Apple Chancery",
    "Andale Mono", "Comic Sans MS", "Impact", "Tahoma", "Luminari", "Phosphate",
    "Herculanum", "Skia", "Krungthep", "Silom", "Ayuthaya", "Sathu", "Baghdad",
    "AppleGothic", "AppleMyungjo", "Osaka", "PT Mono", "PT Sans", "STHeiti",
    "Songti SC", "Heiti SC", "Kaiti SC", "Baoli SC", "Xingkai SC", "Yuanti SC",
]


def _manager(tmp_path: Path, host: str = "macos") -> BrowserManager:
    return BrowserManager(RuntimeConfig(host, "native", "native-window", tmp_path))


def _webkit_iphone(**extra) -> dict:
    base = {
        "id": "wk-1",
        "name": "iPhone WebKit",
        "platform": "ios",
        "browser_engine": "webkit",
        "device_profile": "iphone_15",
        "fingerprint_seed": 12345,
        "user_data_dir": "",
    }
    base.update(extra)
    filled = ios_persona.with_defaults(base)
    if "user_agent" not in extra:
        filled["user_agent"] = webkit_ios.resolve_webkit_user_agent(filled)
    return filled


def _detect_non_loopback_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    finally:
        sock.close()
    return "127.0.0.1"


class _LocalSocks5Server:
    """Minimal local SOCKS5 forwarder for headless WebRTC + proxy bypass tests."""

    def __init__(self) -> None:
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(32)
        self.port = self._srv.getsockname()[1]
        self._closed = False
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _accept_loop(self) -> None:
        while not self._closed:
            try:
                client, _ = self._srv.accept()
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    @staticmethod
    def _recv_exact(sock: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("eof")
            buf.extend(chunk)
        return bytes(buf)

    def _handle_client(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            client.settimeout(5.0)
            hdr = self._recv_exact(client, 2)
            if hdr[0] != 5:
                return
            self._recv_exact(client, hdr[1])
            client.sendall(b"\x05\x00")
            req = self._recv_exact(client, 4)
            if req[1] != 1:
                return
            atyp = req[3]
            if atyp == 1:
                host = socket.inet_ntoa(self._recv_exact(client, 4))
            elif atyp == 3:
                dlen = self._recv_exact(client, 1)[0]
                host = self._recv_exact(client, dlen).decode("ascii", errors="ignore")
            elif atyp == 4:
                host = socket.inet_ntop(socket.AF_INET6, self._recv_exact(client, 16))
            else:
                return
            port = int.from_bytes(self._recv_exact(client, 2), "big")
            target_host = "127.0.0.1" if host.endswith(".test") else host
            upstream = socket.create_connection((target_host, port), timeout=5.0)
            client.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")

            def _pipe(src: socket.socket, dst: socket.socket) -> None:
                try:
                    while True:
                        data = src.recv(16384)
                        if not data:
                            break
                        dst.sendall(data)
                except Exception:
                    pass
                finally:
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except Exception:
                        pass

            t1 = threading.Thread(target=_pipe, args=(client, upstream), daemon=True)
            t2 = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        except Exception:
            pass
        finally:
            for s in (client, upstream):
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass

    def close(self) -> None:
        self._closed = True
        try:
            self._srv.close()
        except Exception:
            pass


def test_ios_defaults_to_webkit_while_preserving_cloakbrowser_choice(tmp_path: Path):
    mgr = _manager(tmp_path)
    assert mgr._browser_engine(_webkit_iphone(browser_engine="webkit")) == "webkit"
    assert mgr._browser_engine(_webkit_iphone(browser_engine="auto")) == "webkit"
    assert mgr._browser_engine(_webkit_iphone(browser_engine="cloakbrowser")) == "cloakbrowser"


def test_preflight_passes_webkit_ios_on_mac_without_look_only_warning(tmp_path: Path):
    mgr = _manager(tmp_path, "macos")
    report = mgr.preflight(_webkit_iphone())
    codes = {issue["code"] for issue in report["issues"]}
    assert report["can_launch"] is True
    assert report["browser_engine"] == "webkit"
    assert "ios_look_only" not in codes
    assert report["capabilities"]["native_webkit"] is True
    assert report["capabilities"]["external_cdp"] is False


def test_preflight_rejects_webkit_on_windows_or_desktop_personas(tmp_path: Path):
    win_report = _manager(tmp_path, "windows").preflight(_webkit_iphone())
    assert win_report["can_launch"] is False
    assert any(i["code"] == "ios_needs_macos_host" for i in win_report["issues"])

    desktop_report = _manager(tmp_path, "macos").preflight({
        "id": "m1",
        "platform": "macos",
        "browser_engine": "webkit",
        "screen_width": 1440,
        "screen_height": 900,
    })
    assert desktop_report["can_launch"] is False
    assert any(i["code"] == "webkit_ios_only" for i in desktop_report["issues"])


def test_jsc_worker_patch_preserves_strict_mode_and_four_space_native_code():
    profile = _webkit_iphone(hardware_concurrency=6)
    patched = webkit_ios.patch_webkit_worker_source(b"'use strict';\nself.ok = 1;\n", profile)
    assert patched.startswith(b"'use strict';")
    assert b"\\x20\\x20\\x20\\x20[native code]" in patched


def test_resolve_webkit_user_agent_aligns_with_host_macos_and_preserves_custom():
    for stock_ua in ("", webkit_ios.SAFARI_17_USER_AGENT, webkit_ios.SAFARI_18_USER_AGENT, webkit_ios.SAFARI_26_USER_AGENT):
        assert webkit_ios.resolve_webkit_user_agent({"user_agent": stock_ua}, host_macos_major=26) == webkit_ios.SAFARI_26_USER_AGENT
        assert webkit_ios.resolve_webkit_user_agent({"user_agent": stock_ua}, host_macos_major=15) == webkit_ios.SAFARI_18_USER_AGENT

    custom_ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) CustomWebKit/1.0 Mobile/15E148"
    assert webkit_ios.resolve_webkit_user_agent({"user_agent": custom_ua}, host_macos_major=26) == custom_ua
    assert webkit_ios.resolve_webkit_user_agent({"user_agent": custom_ua}, host_macos_major=15) == custom_ua

    custom_safari_ua = (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
    )
    assert webkit_ios.resolve_webkit_user_agent({"user_agent": custom_safari_ua}, host_macos_major=26) == custom_safari_ua

    # Default webrtc="proxy" activates WrappedRTC even when launched without per-profile browser_proxy (e.g. system Clash/Surge).
    script_no_proxy = webkit_ios.init_script(_webkit_iphone(), has_proxy=False)
    assert '"hasProxy": true' in script_no_proxy

    assert webkit_ios.apple_languages_for_locale("en-US") == ["en-US", "en"]
    assert webkit_ios.apple_languages_for_locale("ja-JP") == ["ja-JP", "ja"]
    assert webkit_ios.apple_languages_for_locale("ru-RU") == ["ru-RU", "ru"]
    assert webkit_ios.apple_languages_for_locale("zh-CN") == ["zh-CN", "zh-Hans"]
    assert webkit_ios.apple_languages_for_locale("zh-TW") == ["zh-TW", "zh-Hant"]


def test_activate_playwright_browsers_path_overrides_pyinstaller_zero_hook(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "0")
    cache = webkit_ios.activate_playwright_browsers_path()
    assert cache.name == "ms-playwright"
    assert webkit_ios.os.environ["PLAYWRIGHT_BROWSERS_PATH"] == str(cache)

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/Applications/CloakBrowser Manager.app/Contents/Resources/.local-browsers")
    cache2 = webkit_ios.activate_playwright_browsers_path()
    assert webkit_ios.os.environ["PLAYWRIGHT_BROWSERS_PATH"] == str(cache2)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS AppKit titlebar tab bar only")
def test_macos_tabs_dylib_and_headed_launcher(tmp_path: Path):
    src = Path(webkit_ios.__file__).resolve().parent.parent / "packaging" / "macos" / "webkit_tabs.m"
    source_text = src.read_text(encoding="utf-8")
    assert "evaluateJavaScript:" not in source_text
    assert "createNewPage:withURL:" in source_text
    assert "defaultClientWorld" in source_text

    out_dylib = tmp_path / "strict_compile.dylib"
    subprocess.run(
        [
            "clang", "-Wall", "-Wextra", "-Werror", "-O2", "-fobjc-arc", "-dynamiclib",
            "-framework", "Cocoa", "-framework", "WebKit", "-mmacosx-version-min=11.0",
            str(src), "-o", str(out_dylib),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    assert out_dylib.is_file()

    dylib = webkit_ios.ensure_macos_tabs_dylib()
    assert dylib is not None and dylib.is_file()
    fake_bin = tmp_path / "wk"
    pw_exec = fake_bin / "Playwright.app" / "Contents" / "MacOS" / "Playwright"
    pw_exec.parent.mkdir(parents=True)
    pw_exec.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher = webkit_ios._write_macos_headed_launcher(
        webkit_dir=tmp_path,
        webkit_bin_dir=fake_bin,
        dylib_path=dylib,
        profile_name="A 'iPhone' $1",
        start_url="http://127.0.0.1:8080/profile/p1/start",
        base_width=393,
        base_height=852,
        locale="ja-JP",
    )
    assert launcher is not None and launcher.is_file()
    body = launcher.read_text(encoding="utf-8")
    assert "DYLD_INSERT_LIBRARIES=" in body
    assert "__XPC_DYLD_INSERT_LIBRARIES=" in body
    assert "CLOAK_APPLE_LANGUAGES=ja-JP,ja" in body
    assert "__XPC_CLOAK_APPLE_LANGUAGES=ja-JP,ja" in body
    assert "CLOAK_PROFILE_NAME=" in body
    assert "CLOAK_START_URL=" in body
    assert "CLOAK_TABS_FILE=" in body
    assert "CLOAK_BASE_WIDTH=393" in body
    assert "CLOAK_BASE_HEIGHT=852" in body


def test_session_tabs_persistence_and_start_page_port_remap(tmp_path: Path):
    class FakePage:
        def __init__(self, url: str):
            self.url = url

    class FakeContext:
        def __init__(self, pages: list[FakePage]):
            self.pages = pages

    start_8080 = "http://127.0.0.1:8080/profile/p1/start"
    start_9090 = "http://127.0.0.1:9090/profile/p1/start"

    # Only start page open -> does not create external session restore payload.
    webkit_ios.save_session_tabs_from_context(FakeContext([FakePage(start_8080)]), tmp_path, start_8080)
    assert webkit_ios.load_saved_session_tabs(tmp_path, start_8080) == ([], 0)

    # Start page + 2 external tabs -> persists all 3 and remaps start page to new port on next launch.
    ctx = FakeContext([
        FakePage(start_8080),
        FakePage("https://example.com/a"),
        FakePage("https://example.org/b"),
    ])
    webkit_ios.save_session_tabs_from_context(ctx, tmp_path, start_8080)
    # Simulate native AppKit having marked index 2 as active.
    saved = (tmp_path / webkit_ios.SESSION_TABS_FILENAME).read_text(encoding="utf-8")
    (tmp_path / webkit_ios.SESSION_TABS_FILENAME).write_text(
        saved.replace('"active_index": 0', '"active_index": 2'),
        encoding="utf-8",
    )
    # Empty context during teardown must NOT wipe previously saved tabs!
    webkit_ios.save_session_tabs_from_context(FakeContext([]), tmp_path, start_8080)

    urls, active_idx = webkit_ios.load_saved_session_tabs(tmp_path, start_9090)
    assert urls == [start_9090, "https://example.com/a", "https://example.org/b"]
    assert active_idx == 2


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin" or not webkit_ios.is_webkit_installed(), reason="requires installed macOS WebKit")
async def test_live_webkit_ios_passes_full_self_check_and_jsc_stealth(tmp_path: Path):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.endswith(".js"):
                body = (
                    b"'use strict';\n"
                    b"postMessage({platform: navigator.platform, hc: navigator.hardwareConcurrency, "
                    b"fnStr: String(Object.getOwnPropertyDescriptor(WorkerNavigator.prototype, 'platform').get)});"
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = b"<!doctype html><html><body>ok</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        mgr = _manager(tmp_path, "macos")
        p1 = _webkit_iphone(
            id="wk-s1",
            user_data_dir=str(tmp_path / "p1"),
            fingerprint_seed=10101,
            locale="en-US",
            timezone="America/New_York",
            geoip=False,
        )
        p2 = _webkit_iphone(
            id="wk-s2",
            user_data_dir=str(tmp_path / "p2"),
            fingerprint_seed=20202,
            locale="en-US",
            timezone="America/New_York",
            geoip=False,
        )
        running1 = await mgr.launch(p1, headless=True)
        try:
            assert running1.browser_engine == "webkit"
            assert running1.context is not None
            page = running1.context.pages[0] if running1.context.pages else await running1.context.new_page()
            await page.goto(f"http://127.0.0.1:{port}/")
            probe = await page.evaluate(
                """async () => {
                  const getDesc = (o, k) => Object.getOwnPropertyDescriptor(o, k);
                  let receiverErr = '';
                  try { getDesc(Navigator.prototype, 'webdriver').get.call({}); } catch (e) { receiverErr = e.message; }
                  const f = document.createElement('iframe');
                  document.body.appendChild(f);
                  const wdGet = getDesc(Navigator.prototype, 'webdriver').get;
                  const syncIframe = {
                    wd: f.contentWindow.navigator.webdriver,
                    pf: f.contentWindow.navigator.platform,
                    safari: 'safari' in f.contentWindow,
                    crossWdStr: f.contentWindow.Function.prototype.toString.call(wdGet),
                    crossToStr: f.contentWindow.Function.prototype.toString.call(Function.prototype.toString),
                  };
                  f.remove();
                  const oac = new (window.OfflineAudioContext || window.webkitOfflineAudioContext)(1, 256, 44100);
                  const osc = oac.createOscillator();
                  osc.connect(oac.destination);
                  osc.start(0);
                  const audioBuf = await oac.startRendering();
                  const copyArr = new Float32Array(256);
                  audioBuf.copyFromChannel(copyArr, 0);
                  const audioMatches = String([...audioBuf.getChannelData(0)].slice(0, 32)) === String([...copyArr].slice(0, 32));
                  const worker = await new Promise((resolve, reject) => {
                    const w = new Worker('/w.js');
                    w.onmessage = e => { w.terminate(); resolve(e.data); };
                    w.onerror = e => reject(e.message);
                  });
                  const untypedBlob = new Blob(['postMessage(navigator.platform)']);
                  const blobWorkerPf = await new Promise((resolve, reject) => {
                    const u = URL.createObjectURL(untypedBlob);
                    const w = new Worker(u);
                    w.onmessage = e => { w.terminate(); URL.revokeObjectURL(u); resolve(e.data); };
                    w.onerror = e => reject(e.message);
                  });
                  const jsBlob = new Blob(['navigator.platform'], { type: 'text/javascript' });
                  const jsBlobText = await jsBlob.text();
                  const jsBlobSize = jsBlob.size;
                  let devtoolsGetterFired = false;
                  const trap = {};
                  Object.defineProperty(trap, 'id', { get() { devtoolsGetterFired = true; return 'x'; } });
                  console.debug(trap);
                  console.log(trap);
                  console.dir(trap);
                  return {
                    evalLen: eval.toString().length,
                    hasChrome: 'chrome' in window,
                    hasSafari: 'safari' in window,
                    wd: navigator.webdriver,
                    wdOwn: Object.prototype.hasOwnProperty.call(navigator, 'webdriver'),
                    wdStr: String(wdGet),
                    wdHasProto: Object.prototype.hasOwnProperty.call(wdGet, 'prototype'),
                    receiverErr,
                    devtoolsGetterFired,
                    consoleDebugStr: String(console.debug),
                    pf: navigator.platform,
                    mtp: navigator.maxTouchPoints,
                    hc: navigator.hardwareConcurrency,
                    pdf: navigator.pdfViewerEnabled,
                    plugins: navigator.plugins.length,
                    pluginKeys: Object.getOwnPropertyNames(navigator.plugins),
                    pluginSpread: [...navigator.plugins].length,
                    mimes: navigator.mimeTypes.length,
                    audioMatches,
                    syncIframe,
                    worker,
                    blobWorkerPf,
                    jsBlobText,
                    jsBlobSize,
                    outerW: window.outerWidth,
                    outerH: window.outerHeight,
                    screenX: window.screenX,
                    screenY: window.screenY,
                  };
                }"""
            )
            assert probe["evalLen"] == 37  # genuine JavaScriptCore, not V8 (33)
            assert probe["hasChrome"] is False
            assert probe["hasSafari"] is False
            assert probe["wd"] is False and probe["wdOwn"] is False
            assert probe["wdStr"] == "function webdriver() {\n    [native code]\n}"
            assert probe["wdHasProto"] is False
            assert probe["receiverErr"] == "The Navigator.webdriver getter can only be used on instances of Navigator"
            assert probe["devtoolsGetterFired"] is False
            assert probe["consoleDebugStr"] == "function debug() {\n    [native code]\n}"
            assert probe["pf"] == "iPhone"
            assert probe["mtp"] == 5
            assert probe["hc"] == 6
            assert probe["pdf"] is False
            assert probe["plugins"] == 0 and probe["mimes"] == 0
            assert probe["pluginKeys"] == [] and probe["pluginSpread"] == 0
            assert probe["audioMatches"] is True
            assert probe["syncIframe"] == {
                "wd": False,
                "pf": "iPhone",
                "safari": False,
                "crossWdStr": "function webdriver() {\n    [native code]\n}",
                "crossToStr": "function toString() {\n    [native code]\n}",
            }
            assert probe["worker"] == {
                "platform": "iPhone",
                "hc": 6,
                "fnStr": "function platform() {\n    [native code]\n}",
            }
            assert probe["blobWorkerPf"] == "iPhone"
            assert probe["jsBlobText"] == "navigator.platform"
            assert probe["jsBlobSize"] == len("navigator.platform")
            assert (probe["outerW"], probe["outerH"]) == (393, 852)
            assert (probe["screenX"], probe["screenY"]) == (0, 0)

            report1 = await mgr.fingerprint_report(p1)
            assert report1["analysis"]["status"] == "pass"
            assert report1["analysis"]["error_count"] == 0
            assert report1["analysis"]["warning_count"] == 0
        finally:
            await mgr.stop("wk-s1")

        running2 = await mgr.launch(p2, headless=True)
        try:
            raw2 = await run_fingerprint_probe(running2.context)
            assert report1["raw"]["main"]["graphics"]["canvasHashA"] != raw2["main"]["graphics"]["canvasHashA"]
            assert report1["raw"]["main"]["graphics"]["audioHashA"] != raw2["main"]["graphics"]["audioHashA"]
        finally:
            await mgr.stop("wk-s2")
    finally:
        srv.shutdown()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin" or not webkit_ios.is_webkit_installed(), reason="requires installed macOS WebKit")
async def test_live_webkit_webrtc_seals_all_four_bypasses_and_preserves_get_configuration(tmp_path: Path):
    lan_ip = _detect_non_loopback_ip()
    udp_hits: list[bytes] = []
    tcp_hits: list[tuple[str, int]] = []

    udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp_sock.bind((lan_ip, 0))
    udp_port = udp_sock.getsockname()[1]

    tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tcp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    tcp_sock.bind((lan_ip, 0))
    tcp_sock.listen(16)
    tcp_port = tcp_sock.getsockname()[1]
    stop_flag = False

    def _udp_loop() -> None:
        while not stop_flag:
            try:
                data, _ = udp_sock.recvfrom(2048)
                udp_hits.append(data)
            except OSError:
                break

    def _tcp_loop() -> None:
        while not stop_flag:
            try:
                conn, addr = tcp_sock.accept()
                tcp_hits.append((addr[0], addr[1]))
                conn.close()
            except OSError:
                break

    threading.Thread(target=_udp_loop, daemon=True).start()
    threading.Thread(target=_tcp_loop, daemon=True).start()

    class HtmlHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = b"<!doctype html><html><body>rtc</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    http_srv = ThreadingHTTPServer(("127.0.0.1", 0), HtmlHandler)
    http_port = http_srv.server_address[1]
    threading.Thread(target=http_srv.serve_forever, daemon=True).start()
    socks5 = _LocalSocks5Server()

    try:
        profile = _webkit_iphone(id="wk-rtc", user_data_dir=str(tmp_path / "rtc"))
        ctx = await webkit_ios.launch_webkit_ios_context(
            profile=profile,
            user_data_dir=tmp_path / "rtc",
            headless=True,
            browser_proxy=f"socks5://127.0.0.1:{socks5.port}",
            locale="en-US",
            timezone="America/New_York",
            geo_coords=None,
            geo_mode="block",
            profile_cookies=[],
            startup_urls=[],
        )
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(f"http://app.probe.test:{http_port}/")
            res = await page.evaluate(
                """async ({lanIp, udpPort, tcpPort}) => {
                  const stunUrl = `stun:${lanIp}:${udpPort}`;
                  const turnUdp = `turn:${lanIp}:${udpPort}?transport=udp`;
                  const turnTcp = `turn:${lanIp}:${tcpPort}?transport=tcp`;
                  const turnsTcp = `turns:${lanIp}:${tcpPort}?transport=tcp`;
                  const allCandidates = [];

                  const gather = async (pc) => {
                    pc.createDataChannel('d');
                    pc.onicecandidate = (e) => {
                      if (e.candidate && e.candidate.candidate) allCandidates.push(e.candidate.candidate);
                    };
                    await pc.setLocalDescription(await pc.createOffer());
                    await new Promise((r) => setTimeout(r, 350));
                    pc.close();
                  };

                  // Bypass A: setConfiguration() after construction
                  const pcA = new RTCPeerConnection();
                  pcA.setConfiguration({ iceServers: [{ urls: stunUrl }] });
                  const cfgAfterSet = pcA.getConfiguration();
                  await gather(pcA);

                  // Bypass B: turn:?transport=udp, turn:?transport=tcp, turns:?transport=tcp
                  const pcB = new RTCPeerConnection({
                    iceServers: [
                      { urls: [turnUdp, turnTcp, turnsTcp], username: 'u', credential: 'p' },
                    ],
                  });
                  const cfgB1 = pcB.getConfiguration();
                  cfgB1.iceServers.length = 0; // Mutate returned clone to test zero-reference leak
                  const cfgB2 = pcB.getConfiguration();
                  await gather(pcB);

                  // Bypass C: WebIDL iterable Set for iceServers and urls
                  const pcC = new RTCPeerConnection({
                    iceServers: new Set([{ urls: new Set([stunUrl, turnTcp]) }]),
                  });
                  const cfgC = pcC.getConfiguration();
                  await gather(pcC);

                  // Bypass D: Stateful getter returning null on 1st read and STUN on 2nd read
                  let reads = 0;
                  const stateful = {
                    get iceServers() {
                      return (++reads === 1) ? [{ urls: stunUrl }] : [{ urls: turnTcp }];
                    },
                  };
                  const pcD = new RTCPeerConnection(stateful);
                  const cfgD = pcD.getConfiguration();
                  await gather(pcD);

                  let protoBrandThrew = false;
                  try {
                    Object.create(RTCPeerConnection.prototype).getConfiguration();
                  } catch (e) {
                    protoBrandThrew = e instanceof TypeError;
                  }

                  return {
                    allCandidates,
                    reads,
                    cfgAfterSetServers: cfgAfterSet.iceServers.length,
                    cfgB2Servers: cfgB2.iceServers.length,
                    cfgB2Urls: cfgB2.iceServers[0].urls,
                    cfgCServers: cfgC.iceServers.length,
                    cfgDUrls: cfgD.iceServers[0].urls,
                    setCfgStr: String(RTCPeerConnection.prototype.setConfiguration),
                    getCfgStr: String(RTCPeerConnection.prototype.getConfiguration),
                    protoBrandThrew,
                  };
                }""",
                {"lanIp": lan_ip, "udpPort": udp_port, "tcpPort": tcp_port},
            )
            assert udp_hits == [], f"Unexpected direct UDP STUN/TURN packets: {len(udp_hits)}"
            assert tcp_hits == [], f"Unexpected direct TCP TURN connections: {tcp_hits}"
            assert not any("typ srflx" in c or "typ relay" in c for c in res["allCandidates"])
            assert res["reads"] == 1
            assert res["cfgAfterSetServers"] == 1
            assert res["cfgB2Servers"] == 1
            assert len(res["cfgB2Urls"]) == 3
            assert res["cfgCServers"] == 1
            assert res["cfgDUrls"] == [f"stun:{lan_ip}:{udp_port}"]
            assert res["setCfgStr"] == "function setConfiguration() {\n    [native code]\n}"
            assert res["getCfgStr"] == "function getConfiguration() {\n    [native code]\n}"
            assert res["protoBrandThrew"] is True
        finally:
            await ctx.close()
    finally:
        stop_flag = True
        udp_sock.close()
        tcp_sock.close()
        socks5.close()
        http_srv.shutdown()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin" or not webkit_ios.is_webkit_installed(), reason="requires installed macOS WebKit")
async def test_live_webkit_cors_options_locale_coherence_and_header_order(tmp_path: Path):
    captured: list[tuple[str, str, dict[str, str], list[str]]] = []

    class CorsHandler(BaseHTTPRequestHandler):
        def _record(self) -> None:
            captured.append((
                self.command,
                self.path,
                {k.lower(): v for k, v in self.headers.items()},
                [k.lower() for k in self.headers.keys()],
            ))

        def do_OPTIONS(self):  # noqa: N802
            self._record()
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()

        def do_GET(self):  # noqa: N802
            self._record()
            if self.path == "/w_cors.js":
                body = b"fetch(self.name, { headers: { 'X-Worker-Probe': '1' } }).then(() => postMessage('ok'));"
                ctype = "application/javascript"
            elif self.path == "/":
                body = b"<!doctype html><html><body>cors</body></html>"
                ctype = "text/html"
            else:
                body = b'{"ok":true}'
                ctype = "application/json"
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    srv_origin1 = ThreadingHTTPServer(("127.0.0.1", 0), CorsHandler)
    srv_origin2 = ThreadingHTTPServer(("127.0.0.1", 0), CorsHandler)
    p1, p2 = srv_origin1.server_address[1], srv_origin2.server_address[1]
    threading.Thread(target=srv_origin1.serve_forever, daemon=True).start()
    threading.Thread(target=srv_origin2.serve_forever, daemon=True).start()

    try:
        for req_locale, expected_js_lang, expected_http_prefix in [
            ("en-US", "en-US", "en-US"),
            ("ja-JP", "ja", "ja"),
            ("ru-RU", "ru", "ru"),
        ]:
            captured.clear()
            prof = _webkit_iphone(
                id=f"wk-loc-{req_locale}",
                user_data_dir=str(tmp_path / f"loc_{req_locale}"),
                user_agent=webkit_ios.SAFARI_18_USER_AGENT,  # legacy stock UA must auto-align with host macOS
            )
            ctx = await webkit_ios.launch_webkit_ios_context(
                profile=prof,
                user_data_dir=tmp_path / f"loc_{req_locale}",
                headless=True,
                browser_proxy=None,
                locale=req_locale,
                timezone="UTC",
                geo_coords=None,
                geo_mode="block",
                profile_cookies=[],
                startup_urls=[],
            )
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(f"http://127.0.0.1:{p1}/")
                info = await page.evaluate(
                    """async (crossBase) => {
                      await fetch(`${crossBase}/page-cors`, { headers: { 'X-Page-Probe': '1' } });
                      await new Promise((resolve, reject) => {
                        const w = new Worker('/w_cors.js', { name: `${crossBase}/worker-cors` });
                        w.onmessage = () => { w.terminate(); resolve(true); };
                        w.onerror = (e) => reject(String(e.message || 'worker err'));
                      });
                      return {
                        lang: navigator.language,
                        langs: Array.from(navigator.languages),
                        ua: navigator.userAgent,
                      };
                    }""",
                    f"http://127.0.0.1:{p2}",
                )
            finally:
                await ctx.close()

            assert info["lang"] == expected_js_lang
            expected_ua = webkit_ios.resolve_webkit_user_agent({"user_agent": webkit_ios.SAFARI_18_USER_AGENT})
            assert info["ua"] == expected_ua

            nav_reqs = [r for r in captured if r[0] == "GET" and r[1] == "/"]
            opt_reqs = [r for r in captured if r[0] == "OPTIONS" and r[1] in {"/page-cors", "/worker-cors"}]
            cors_gets = [r for r in captured if r[0] == "GET" and r[1] in {"/page-cors", "/worker-cors"}]
            assert len(nav_reqs) >= 1
            assert len(opt_reqs) == 2
            assert len(cors_gets) == 2

            # Verify Safari header ordering on navigation: accept-language comes AFTER sec-fetch-mode.
            nav_hdrs, nav_order = nav_reqs[0][2], nav_reqs[0][3]
            assert nav_hdrs.get("user-agent") == expected_ua
            assert nav_order.index("accept-language") > nav_order.index("sec-fetch-mode")

            for method, path, hdrs, _ in opt_reqs + cors_gets + nav_reqs:
                al = hdrs.get("accept-language", "")
                assert "zh-cn" not in al.lower() and "zh-hans" not in al.lower(), f"{method} {path} leaked host zh-CN: {al}"
                if expected_http_prefix in {"ja", "ru"}:
                    assert al == expected_http_prefix, f"{req_locale} wire vs JS tearing on {method} {path}: {al}"
                else:
                    assert al.startswith(expected_http_prefix), f"Unexpected Accept-Language on {method} {path}: {al}"
    finally:
        srv_origin1.shutdown()
        srv_origin2.shutdown()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin" or not webkit_ios.is_webkit_installed(), reason="requires installed macOS WebKit")
async def test_live_webkit_workers_module_nested_crossframe_csp_and_serviceworker(tmp_path: Path):
    req_log: dict[str, dict[str, str]] = {}

    class WorkerHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            req_log[self.path] = {k.lower(): v for k, v in self.headers.items()}
            if self.path == "/csp-page":
                body = b"<!doctype html><html><body>csp</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Security-Policy", "worker-src 'self'; script-src 'self' 'unsafe-inline'")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/open-page":
                body = b"<!doctype html><html><body>open</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/classic.js":
                body = (
                    b"'use strict';\n"
                    b"let protoThrew = false;\n"
                    b"try { Object.create(WorkerNavigator.prototype).platform; } catch (e) { protoThrew = e instanceof TypeError; }\n"
                    b"postMessage({"
                    b"pf: navigator.platform, hc: navigator.hardwareConcurrency, "
                    b"proto: self.location.protocol, rel: new URL('./chunk.js', self.location.href).pathname, "
                    b"fetchOwn: Object.prototype.hasOwnProperty.call(self, 'fetch'), "
                    b"fetchStr: self.fetch.toString(), protoThrew"
                    b"});\n"
                )
            elif self.path == "/mod.js":
                body = (
                    b"import { depPf, depHc } from './dep.js';\n"
                    b"postMessage({pf: navigator.platform, hc: navigator.hardwareConcurrency, depPf, depHc, proto: self.location.protocol});\n"
                )
            elif self.path == "/dep.js":
                body = b"export const depPf = navigator.platform;\nexport const depHc = navigator.hardwareConcurrency;\n"
            elif self.path == "/shared.js":
                body = (
                    b"self.onconnect = (ev) => {"
                    b"  const port = ev.ports[0];"
                    b"  port.postMessage({pf: navigator.platform, hc: navigator.hardwareConcurrency, proto: self.location.protocol});"
                    b"};\n"
                )
            elif self.path == "/nested_outer.js":
                body = (
                    b"const innerBlob = new Blob(['postMessage({pf: navigator.platform, hc: navigator.hardwareConcurrency})'], {type: 'text/javascript'});\n"
                    b"const u = URL.createObjectURL(innerBlob);\n"
                    b"const child = new Worker(u);\n"
                    b"child.onmessage = (e) => { child.terminate(); URL.revokeObjectURL(u); postMessage({outerPf: navigator.platform, inner: e.data}); };\n"
                )
            elif self.path == "/sw.js":
                body = (
                    b"self.addEventListener('install', () => self.skipWaiting());\n"
                    b"self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));\n"
                    b"self.addEventListener('message', (e) => {"
                    b"  e.source.postMessage({pf: navigator.platform, hc: navigator.hardwareConcurrency});"
                    b"});\n"
                )
            else:
                body = b"// fallback"
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), WorkerHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        prof = _webkit_iphone(id="wk-workers", user_data_dir=str(tmp_path / "workers"))
        ctx = await webkit_ios.launch_webkit_ios_context(
            profile=prof,
            user_data_dir=tmp_path / "workers",
            headless=True,
            browser_proxy=None,
            locale="en-US",
            timezone="America/New_York",
            geo_coords=None,
            geo_mode="block",
            profile_cookies=[],
            startup_urls=[],
        )
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            # 1. Strict CSP `worker-src 'self'`: Classic Worker, ES Module Worker + static sub-import, and ServiceWorker
            await page.goto(f"http://127.0.0.1:{port}/csp-page")
            csp_res = await page.evaluate(
                """async () => {
                  const classic = await new Promise((resolve, reject) => {
                    const w = new Worker('/classic.js');
                    w.onmessage = (e) => { w.terminate(); resolve(e.data); };
                    w.onerror = (e) => reject(String(e.message || 'classic error'));
                  });
                  const mod = await new Promise((resolve, reject) => {
                    const w = new Worker('/mod.js', { type: 'module' });
                    w.onmessage = (e) => { w.terminate(); resolve(e.data); };
                    w.onerror = (e) => reject(String(e.message || 'module error'));
                  });
                  let shared = null;
                  if (typeof SharedWorker === 'function') {
                    shared = await new Promise((resolve, reject) => {
                      const swk = new SharedWorker('/shared.js');
                      swk.port.onmessage = (e) => resolve(e.data);
                      swk.onerror = (e) => reject(String(e.message || 'shared error'));
                      swk.port.start();
                    });
                  }
                  const sw = await new Promise(async (resolve, reject) => {
                    try {
                      const reg = await navigator.serviceWorker.register('/sw.js');
                      await navigator.serviceWorker.ready;
                      navigator.serviceWorker.addEventListener('message', (e) => resolve(e.data), { once: true });
                      (reg.active || reg.waiting || reg.installing).postMessage('probe');
                    } catch (err) {
                      reject(String(err));
                    }
                  });
                  return { classic, mod, shared, sw };
                }"""
            )
            assert csp_res["classic"] == {
                "pf": "iPhone",
                "hc": 6,
                "proto": "http:",
                "rel": "/chunk.js",
                "fetchOwn": False,
                "fetchStr": "function fetch() {\n    [native code]\n}",
                "protoThrew": True,
            }
            assert csp_res["mod"] == {
                "pf": "iPhone",
                "hc": 6,
                "depPf": "iPhone",
                "depHc": 6,
                "proto": "http:",
            }
            if csp_res["shared"] is not None:
                assert csp_res["shared"] == {"pf": "iPhone", "hc": 6, "proto": "http:"}
            assert csp_res["sw"] == {"pf": "iPhone", "hc": 6}
            assert req_log["/classic.js"].get("sec-fetch-dest") == "worker"
            assert req_log["/classic.js"].get("sec-fetch-mode") == "same-origin"
            assert req_log["/classic.js"].get("referer", "").endswith("/csp-page")
            assert req_log["/sw.js"].get("sec-fetch-dest") == "serviceworker"

            # 2. Nested Blob Worker inside Worker & Cross-Frame Blob URL passed between iframe and parent
            await page.goto(f"http://127.0.0.1:{port}/open-page")
            nested_and_xframe = await page.evaluate(
                """async () => {
                  const nested = await new Promise((resolve, reject) => {
                    const w = new Worker('/nested_outer.js');
                    w.onmessage = (e) => { w.terminate(); resolve(e.data); };
                    w.onerror = (e) => reject(String(e.message || 'nested error'));
                  });
                  const ifr = document.createElement('iframe');
                  document.body.appendChild(ifr);
                  const ifrBlob = new ifr.contentWindow.Blob(
                    ['postMessage({pf: navigator.platform, hc: navigator.hardwareConcurrency})'],
                    { type: 'text/javascript' }
                  );
                  const ifrUrl = ifr.contentWindow.URL.createObjectURL(ifrBlob);
                  const crossFrame = await new Promise((resolve, reject) => {
                    const w = new window.Worker(ifrUrl);
                    w.onmessage = (e) => { w.terminate(); resolve(e.data); };
                    w.onerror = (e) => reject(String(e.message || 'xframe error'));
                  });
                  ifr.contentWindow.URL.revokeObjectURL(ifrUrl);
                  ifr.remove();
                  return { nested, crossFrame };
                }"""
            )
            assert nested_and_xframe["nested"] == {
                "outerPf": "iPhone",
                "inner": {"pf": "iPhone", "hc": 6},
            }
            assert nested_and_xframe["crossFrame"] == {"pf": "iPhone", "hc": 6}
        finally:
            await ctx.close()
    finally:
        srv.shutdown()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin" or not webkit_ios.is_webkit_installed(), reason="requires installed macOS WebKit")
async def test_live_webkit_css_dom_webgl_fonts_voices_noise_cookies_and_humanize(tmp_path: Path):
    class UiHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = (
                b"<!doctype html><html><body>"
                b"<button id='btn' onclick='window.__clicked = (window.__clicked || 0) + 1'>Tap</button>"
                b"<input id='inp' type='text' />"
                b"</body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), UiHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    data_dir = tmp_path / "full_stealth"
    initial_cookies = [{
        "name": "sid",
        "value": "seed_v1",
        "domain": "127.0.0.1",
        "path": "/",
    }]
    try:
        prof = _webkit_iphone(
            id="wk-full",
            user_data_dir=str(data_dir),
            fingerprint_seed=424242,
            fingerprint_options={"noise": True},
        )
        ctx = await webkit_ios.launch_webkit_ios_context(
            profile=prof,
            user_data_dir=data_dir,
            headless=True,
            browser_proxy=None,
            locale="en-US",
            timezone="America/New_York",
            geo_coords=None,
            geo_mode="block",
            profile_cookies=initial_cookies,
            startup_urls=[],
            humanize=True,  # Must NOT crash Playwright clicks/fills via CDP patch_context_async!
        )
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(f"http://127.0.0.1:{port}/")

            # Verify humanize=True automation succeeds 100%
            await page.click("#btn")
            await page.locator("#inp").fill("hello-iphone")
            assert await page.evaluate("window.__clicked") == 1
            assert await page.locator("#inp").input_value() == "hello-iphone"

            res = await page.evaluate(
                """async (macFonts) => {
                  // 1. CSS PLATFORM(IOS_FAMILY) support
                  const css = {
                    touchCallout: CSS.supports('-webkit-touch-callout', 'none'),
                    overflowScroll: CSS.supports('-webkit-overflow-scrolling', 'touch'),
                    textSizeAdjust: CSS.supports('-webkit-text-size-adjust', '100%'),
                    compound: CSS.supports('(-webkit-touch-callout: none) and (-webkit-overflow-scrolling: touch)'),
                    invalidRejected: CSS.supports('-webkit-touch-callout', 'not-a-valid-keyword'),
                    supportsStr: String(CSS.supports),
                  };
                  document.body.style.webkitTouchCallout = 'none';
                  css.styleRoundTrip = document.body.style.getPropertyValue('-webkit-touch-callout');

                  // 2. DOM desktop scrub & mobile polyfills
                  const dom = {
                    forceWin: 'onwebkitmouseforcechanged' in window || 'onwebkitmouseforcedown' in window,
                    forceDoc: 'onwebkitmouseforcechanged' in document,
                    forceEl: 'onwebkitmouseforceup' in HTMLElement.prototype,
                    displayMedia: Boolean(navigator.mediaDevices && ('getDisplayMedia' in navigator.mediaDevices)),
                    mediaSource: 'MediaSource' in window,
                    managedMediaSource: 'ManagedMediaSource' in window,
                    motionPermType: typeof DeviceMotionEvent.requestPermission,
                    orientPermType: typeof DeviceOrientationEvent.requestPermission,
                    motionPermVal: await DeviceMotionEvent.requestPermission(),
                    motionPermStr: String(DeviceMotionEvent.requestPermission),
                    gestureWin: 'ongesturestart' in window && 'ongesturechange' in window && 'ongestureend' in window,
                    gestureEl: 'ongesturestart' in HTMLElement.prototype,
                    angle: screen.orientation ? screen.orientation.angle : -1,
                  };

                  // 3. Strict prototype brand checks & console.warn/error getter trap
                  const brandThrows = {};
                  for (const [label, fn] of [
                    ['navPlatform', () => Object.create(Navigator.prototype).platform],
                    ['navWd', () => Object.create(Navigator.prototype).webdriver],
                    ['navHc', () => Object.create(Navigator.prototype).hardwareConcurrency],
                    ['navPlugins', () => Object.create(Navigator.prototype).plugins],
                    ['pluginLen', () => Object.create(PluginArray.prototype).length],
                    ['screenAngle', () => Object.create(ScreenOrientation.prototype).angle],
                    ['winOuterW', () => {
                      const d = Object.getOwnPropertyDescriptor(window, 'outerWidth') || Object.getOwnPropertyDescriptor(Window.prototype, 'outerWidth');
                      return d.get.call(Object.create(Window.prototype));
                    }],
                  ]) {
                    try {
                      fn();
                      brandThrows[label] = false;
                    } catch (e) {
                      brandThrows[label] = e instanceof TypeError;
                    }
                  }
                  let warnErrTrapFired = false;
                  const errTrap = new Error('probe');
                  Object.defineProperty(errTrap, 'message', {
                    get() { warnErrTrapFired = true; return 'boom'; },
                  });
                  console.warn(errTrap);
                  console.error(errTrap);

                  // 4. WebGL1 & WebGL2 desktop M-series extensions
                  const desktopExts = [
                    'EXT_texture_compression_bptc',
                    'EXT_texture_compression_rgtc',
                    'WEBGL_compressed_texture_s3tc',
                    'WEBGL_compressed_texture_s3tc_srgb',
                    'WEBGL_polygon_mode',
                    'EXT_depth_clamp',
                    'NV_shader_noperspective_interpolation',
                  ];
                  const checkGl = (kind) => {
                    const c = document.createElement('canvas');
                    const gl = c.getContext(kind);
                    if (!gl) return { leakedList: [], leakedGet: [] };
                    const supported = gl.getSupportedExtensions() || [];
                    const leakedList = desktopExts.filter((e) => supported.includes(e));
                    const leakedGet = desktopExts.filter((e) => gl.getExtension(e) !== null || gl.getExtension(e.toLowerCase()) !== null);
                    return { leakedList, leakedGet };
                  };
                  const webgl = { gl1: checkGl('webgl'), gl2: checkGl('webgl2') };

                  // 5. SpeechSynthesis MacinTalk novelty voices
                  const noveltyNames = new Set([
                    'albert', 'bad news', 'bahh', 'bells', 'boing', 'bubbles', 'cellos', 'fred',
                    'wobble', 'jester', 'organ', 'trinoids', 'whisper', 'zarvox', 'good news',
                    'pipe organ', 'princess', 'junior', 'kathy', 'ralph', 'deranged', 'hysterical',
                  ]);
                  const voices = (typeof speechSynthesis !== 'undefined' ? speechSynthesis.getVoices() : []);
                  const leakedVoices = voices
                    .map((v) => v.name)
                    .filter((n) => noveltyNames.has(String(n || '').trim().toLowerCase()));

                  // 6. Host macOS desktop font probes (Canvas, DOM <span>, document.fonts.check)
                  const cv = document.createElement('canvas');
                  const ctx2d = cv.getContext('2d');
                  const sp = document.createElement('span');
                  sp.style.cssText = 'position:absolute;left:-9999px;top:0;white-space:nowrap;font-size:72px;';
                  sp.textContent = 'mmmmmmmmmmlliWW@#123';
                  document.body.appendChild(sp);
                  const bases = ['monospace', 'sans-serif', 'serif'];
                  const baseC = {}, baseD = {};
                  for (const b of bases) {
                    ctx2d.font = `72px ${b}`;
                    baseC[b] = ctx2d.measureText('mmmmmmmmmmlliWW@#123').width;
                    sp.style.fontFamily = b;
                    baseD[b] = `${sp.offsetWidth}x${sp.offsetHeight}`;
                  }
                  const macCanvas = [], macDom = [], macCheck = [];
                  for (const f of macFonts) {
                    let ch = false, dh = false;
                    for (const b of bases) {
                      ctx2d.font = `72px "${f}", ${b}`;
                      if (ctx2d.measureText('mmmmmmmmmmlliWW@#123').width !== baseC[b]) ch = true;
                      sp.style.fontFamily = `"${f}", ${b}`;
                      if (`${sp.offsetWidth}x${sp.offsetHeight}` !== baseD[b]) dh = true;
                    }
                    if (ch) macCanvas.push(f);
                    if (dh) macDom.push(f);
                    if (document.fonts.check(`16px "${f}"`)) macCheck.push(f);
                  }
                  let iosHelveticaCanvas = false, iosHelveticaDom = false;
                  ctx2d.font = '72px "Helvetica Neue", monospace';
                  if (ctx2d.measureText('mmmmmmmmmmlliWW@#123').width !== baseC.monospace) iosHelveticaCanvas = true;
                  sp.style.fontFamily = '"Helvetica Neue", monospace';
                  if (`${sp.offsetWidth}x${sp.offsetHeight}` !== baseD.monospace) iosHelveticaDom = true;
                  sp.remove();

                  // 7. Canvas / OffscreenCanvas / Audio noise consistency
                  const drawScene = (targetCtx) => {
                    targetCtx.fillStyle = '#142850';
                    targetCtx.fillRect(0, 0, 120, 50);
                    targetCtx.fillStyle = '#ff6b35';
                    targetCtx.font = '18px Helvetica Neue';
                    targetCtx.fillText('iOS Safari Noise 2026!', 6, 28);
                  };
                  const c1 = document.createElement('canvas');
                  c1.width = 120; c1.height = 50;
                  const x1 = c1.getContext('2d');
                  drawScene(x1);
                  const full = x1.getImageData(0, 0, 120, 50);
                  const sub = x1.getImageData(1, 0, 119, 50);
                  let subMismatch = 0;
                  for (let y = 0; y < 50; y++) {
                    for (let x = 0; x < 119; x++) {
                      const iFull = (y * 120 + (x + 1)) * 4;
                      const iSub = (y * 119 + x) * 4;
                      for (let c = 0; c < 4; c++) {
                        if (full.data[iFull + c] !== sub.data[iSub + c]) subMismatch++;
                      }
                    }
                  }
                  // PNG round-trip & putImageData round-trip idempotency
                  const pngUrl = c1.toDataURL('image/png');
                  const imgEl = new Image();
                  imgEl.src = pngUrl;
                  await imgEl.decode();
                  const cPng = document.createElement('canvas');
                  cPng.width = 120; cPng.height = 50;
                  const xPng = cPng.getContext('2d');
                  xPng.drawImage(imgEl, 0, 0);
                  const pngRead = xPng.getImageData(0, 0, 120, 50);
                  let pngMismatch = 0;
                  for (let i = 0; i < full.data.length; i++) {
                    if (full.data[i] !== pngRead.data[i]) pngMismatch++;
                  }
                  const cPut = document.createElement('canvas');
                  cPut.width = 120; cPut.height = 50;
                  const xPut = cPut.getContext('2d');
                  xPut.putImageData(full, 0, 0);
                  const putRead = xPut.getImageData(0, 0, 120, 50);
                  let putMismatch = 0;
                  for (let i = 0; i < full.data.length; i++) {
                    if (full.data[i] !== putRead.data[i]) putMismatch++;
                  }
                  const off = new OffscreenCanvas(120, 50);
                  const xOff = off.getContext('2d');
                  drawScene(xOff);
                  const offRead = xOff.getImageData(0, 0, 120, 50);
                  let offMismatch = 0;
                  for (let i = 0; i < full.data.length; i++) {
                    if (full.data[i] !== offRead.data[i]) offMismatch++;
                  }

                  const oac = new (window.OfflineAudioContext || window.webkitOfflineAudioContext)(1, 64, 44100);
                  const cs = oac.createConstantSource();
                  cs.offset.value = 0.5;
                  cs.connect(oac.destination);
                  cs.start(0);
                  const abuf = await oac.startRendering();
                  const chData = abuf.getChannelData(0);
                  let nonMod13Changed = 0;
                  for (let i = 0; i < chData.length; i++) {
                    if (i % 13 !== 0 && chData[i] !== 0.5) nonMod13Changed++;
                  }

                  return {
                    css, dom, brandThrows, warnErrTrapFired, webgl, leakedVoices,
                    fonts: { macCanvas, macDom, macCheck, iosHelveticaCanvas, iosHelveticaDom },
                    noise: { subMismatch, pngMismatch, putMismatch, offMismatch, nonMod13Changed },
                  };
                }""",
                MAC_ONLY_FONTS,
            )

            assert res["css"] == {
                "touchCallout": True,
                "overflowScroll": True,
                "textSizeAdjust": True,
                "compound": True,
                "invalidRejected": False,
                "supportsStr": "function supports() {\n    [native code]\n}",
                "styleRoundTrip": "none",
            }
            assert res["dom"]["forceWin"] is False
            assert res["dom"]["forceDoc"] is False
            assert res["dom"]["forceEl"] is False
            assert res["dom"]["displayMedia"] is False
            assert res["dom"]["mediaSource"] is False
            assert res["dom"]["managedMediaSource"] is True
            assert res["dom"]["motionPermType"] == "function"
            assert res["dom"]["orientPermType"] == "function"
            assert res["dom"]["motionPermVal"] == "denied"
            assert res["dom"]["motionPermStr"] == "function requestPermission() {\n    [native code]\n}"
            assert res["dom"]["gestureWin"] is True
            assert res["dom"]["gestureEl"] is True
            assert res["dom"]["angle"] == 0

            assert all(res["brandThrows"].values()), f"Prototype brand lie detected: {res['brandThrows']}"
            assert res["warnErrTrapFired"] is False
            assert res["webgl"] == {
                "gl1": {"leakedList": [], "leakedGet": []},
                "gl2": {"leakedList": [], "leakedGet": []},
            }
            assert res["leakedVoices"] == []
            assert res["fonts"] == {
                "macCanvas": [],
                "macDom": [],
                "macCheck": [],
                "iosHelveticaCanvas": True,
                "iosHelveticaDom": True,
            }
            assert res["noise"]["subMismatch"] == 0
            assert res["noise"]["pngMismatch"] == 0
            assert res["noise"]["putMismatch"] == 0
            assert res["noise"]["offMismatch"] == 0
            assert res["noise"]["nonMod13Changed"] > 40

            # Rotate cookie inside WebKit and verify relaunch with same profile_cookies does not clobber it!
            await ctx.add_cookies([{
                "name": "sid",
                "value": "rotated_live_v2",
                "domain": "127.0.0.1",
                "path": "/",
                "expires": 2_000_000_000,
            }])
        finally:
            await ctx.close()

        ctx2 = await webkit_ios.launch_webkit_ios_context(
            profile=prof,
            user_data_dir=data_dir,
            headless=True,
            browser_proxy=None,
            locale="en-US",
            timezone="America/New_York",
            geo_coords=None,
            geo_mode="block",
            profile_cookies=initial_cookies,
            startup_urls=[],
        )
        try:
            cookies2 = await ctx2.cookies(f"http://127.0.0.1:{port}/")
            sid_vals = [c["value"] for c in cookies2 if c["name"] == "sid"]
            assert sid_vals == ["rotated_live_v2"]
        finally:
            await ctx2.close()
    finally:
        srv.shutdown()
