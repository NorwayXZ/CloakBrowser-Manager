import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetConnectionForTests } from "../../shared/api/connection";
import { expectNoAxeViolations, mockFetch, renderApp, shellRoutes, STATUS, type MockRoute } from "../../test/utils";
import { makeProfile } from "../profiles/testing";
import type { Profile } from "../profiles/types";

const EXISTING = makeProfile({ id: "profile-1", name: "Awscnn", browser_engine: "cloakbrowser", fingerprint_seed: 12345, humanize: true });

let profiles: Profile[];

function routes(hostOS: "macos" | "windows" | "linux" = "macos", hostScreen: number[] | null = null, extra: MockRoute[] = []): MockRoute[] {
  return shellRoutes([
    ...extra,
    { path: "/api/status", respond: { ...STATUS, host_os: hostOS, host_screen: hostScreen } },
    { path: "/api/profiles", respond: () => profiles },
    { path: "/api/groups", respond: [] },
    { path: "/api/proxy-presets", respond: [] },
    { path: "/api/warmup/targets", respond: [{ id: "amazon", name: "Amazon" }, { id: "facebook", name: "Facebook" }] },
    { method: "POST", path: "/api/profiles", respond: (body: unknown) => ({ ...EXISTING, ...(body as object), id: "new-1" }) },
    { method: "PUT", path: /\/api\/profiles\/profile-1$/, respond: (body: unknown) => ({ ...EXISTING, ...(body as object) }) },
  ]);
}

async function openEditor(path: string, hostOS: "macos" | "windows" | "linux" = "macos", hostScreen: number[] | null = null, extra: MockRoute[] = []) {
  const fetchMock = mockFetch(routes(hostOS, hostScreen, extra));
  const utils = renderApp(path);
  await screen.findByRole("textbox", { name: /^名称/ });
  return { fetchMock, ...utils };
}

function saved(fetchMock: ReturnType<typeof mockFetch>, method = "POST") {
  const pattern = method === "POST" ? /\/api\/profiles$/ : /\/api\/profiles\/profile-1$/;
  const call = fetchMock.mock.calls.filter(([url, init]) => (init?.method ?? "GET") === method && pattern.test(String(url))).at(-1);
  return call ? JSON.parse(String((call[1] as RequestInit).body)) : undefined;
}

function setName(value: string) {
  fireEvent.change(screen.getByRole("textbox", { name: /^名称/ }), { target: { value } });
}

async function create(fetchMock: ReturnType<typeof mockFetch>) {
  fireEvent.click(screen.getByRole("button", { name: /^创建/ }));
  await waitFor(() => expect(saved(fetchMock)).toBeDefined());
  return saved(fetchMock);
}

function radio(group: string, name: string) {
  return within(screen.getByRole("radiogroup", { name: group })).getByRole("radio", { name });
}

beforeEach(() => {
  profiles = [EXISTING];
  window.sessionStorage.clear();
  resetConnectionForTests();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("persists a relay per environment and compares both paths using the same final SOCKS5", async () => {
  const relay = { id: "relay-us", name: "美国中转", proxy: "trojan://secret@relay.example:443", created_at: "2026-10-30", updated_at: "2026-10-30" };
  const { fetchMock } = await openEditor("/profiles/new", "macos", null, [
    { path: "/api/relay-nodes", respond: [relay] },
    { method: "POST", path: "/api/proxy/test", respond: { ok: true, ip: "203.0.113.99", elapsed_ms: 123, country: "US" } },
  ]);
  setName("独立 SOCKS5 环境");
  fireEvent.click(radio("代理方式", "自定义代理"));
  fireEvent.change(screen.getByLabelText("代理类型"), { target: { value: "socks5" } });
  fireEvent.change(screen.getByPlaceholderText("192.168.100.1"), { target: { value: "exit.example" } });
  fireEvent.change(screen.getByPlaceholderText("1090"), { target: { value: "1080" } });
  fireEvent.change(screen.getByLabelText("SOCKS5 连接方式"), { target: { value: "relay" } });
  await screen.findByRole("option", { name: "美国中转" });
  fireEvent.change(screen.getByLabelText("中转服务器"), { target: { value: "relay-us" } });
  fireEvent.click(screen.getByRole("button", { name: "对比直连与中转" }));
  await screen.findByText(/检测耗时包含出口信息查询/);
  const calls = fetchMock.mock.calls.filter(([url]) => String(url) === "/api/proxy/test").map(([, init]) => JSON.parse(String(init?.body)));
  expect(calls).toEqual([{ proxy: "socks5://exit.example:1080" }, { proxy: "socks5://exit.example:1080", proxy_connection_mode: "relay", relay_id: "relay-us" }]);
  const payload = await create(fetchMock);
  expect(payload.proxy).toBe("socks5://exit.example:1080");
  expect(payload.proxy_connection_mode).toBe("relay");
  expect(payload.relay_id).toBe("relay-us");
});

describe("proxy mode", () => {
  it("creates a direct profile without a proxy value", async () => {
    const { fetchMock } = await openEditor("/profiles/new", "windows");
    expect(radio("代理方式", "直连")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByText("直连已启用")).toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "主机" })).not.toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: /根据出口 IP/ })).toBeEnabled();
    expect(screen.getByRole("button", { name: "检查直连出口" })).toBeInTheDocument();
    setName("Direct profile");
    const body = await create(fetchMock);
    expect(body.proxy ?? null).toBeNull();
    expect(body.geoip).toBe(true);
  });

  it("clears a custom proxy when direct mode is selected", async () => {
    const { fetchMock } = await openEditor("/profiles/new");
    setName("Switch to direct");
    fireEvent.click(radio("代理方式", "自定义代理"));
    fireEvent.change(screen.getByPlaceholderText("192.168.100.1"), { target: { value: "127.0.0.1" } });
    fireEvent.change(screen.getByPlaceholderText("1090"), { target: { value: "1080" } });
    fireEvent.click(radio("代理方式", "直连"));
    expect((await create(fetchMock)).proxy).toBeNull();
  });

  it("builds an authenticated SOCKS5 address and fills from a saved proxy", async () => {
    const { fetchMock } = await openEditor("/profiles/new", "macos", null, [
      { path: "/api/proxy-presets", respond: [{ id: "pp", name: "日本 HTTP", proxy: "http://198.51.100.7:8080", mode: "http" }] },
    ]);
    setName("Proxied");
    fireEvent.click(radio("代理方式", "自定义代理"));
    fireEvent.change(screen.getByLabelText("代理类型"), { target: { value: "socks5" } });
    fireEvent.change(screen.getByPlaceholderText("192.168.100.1"), { target: { value: "203.0.113.9" } });
    fireEvent.change(screen.getByPlaceholderText("1090"), { target: { value: "1080" } });
    fireEvent.change(screen.getByLabelText("代理账号"), { target: { value: "alice" } });
    fireEvent.change(screen.getByLabelText("代理密码"), { target: { value: "p@ss" } });
    expect(screen.getByText("socks5://alice:***@203.0.113.9:1080")).toBeInTheDocument();
    expect((await create(fetchMock)).proxy).toBe("socks5://alice:p%40ss@203.0.113.9:1080");

    await waitFor(() => expect(screen.queryByRole("textbox", { name: /^名称/ })).not.toBeInTheDocument());
  });

  it("uses a saved proxy", async () => {
    const { fetchMock } = await openEditor("/profiles/new", "macos", null, [
      { path: "/api/proxy-presets", respond: [{ id: "pp", name: "日本 HTTP", proxy: "http://198.51.100.7:8080", mode: "http" }] },
    ]);
    setName("Preset");
    const select = await screen.findByLabelText("已保存代理");
    await within(select).findByRole("option", { name: "日本 HTTP · HTTP" });
    fireEvent.change(select, { target: { value: "pp" } });
    expect(screen.getByPlaceholderText("192.168.100.1")).toHaveValue("198.51.100.7");
    expect((await create(fetchMock)).proxy).toBe("http://198.51.100.7:8080");
  });
});

describe("extra fingerprint options", () => {
  it("saves brand, WebRTC and cookie options with the profile", async () => {
    const { fetchMock } = await openEditor("/profiles/new", "windows");
    setName("Edge profile");
    fireEvent.change(screen.getByLabelText("浏览器品牌"), { target: { value: "Edge" } });
    fireEvent.click(radio("WebRTC", "指定 IP"));
    fireEvent.change(screen.getByPlaceholderText("例如 203.0.113.9"), { target: { value: "203.0.113.9" } });
    fireEvent.click(radio("地理位置", "禁止"));
    fireEvent.click(screen.getByRole("checkbox", { name: /第三方 Cookie/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /Windows 语音列表/ }));
    expect((await create(fetchMock)).fingerprint_options).toEqual({
      noise: false,
      storage_quota_mb: 50000,
      portable_cookies: true,
      brand: "Edge",
      webrtc: "custom",
      webrtc_ip: "203.0.113.9",
      geolocation: "block",
      allow_3p_cookies: true,
      speech_voices: false,
    });
  });

  it("applies the recommended noise and quota preset to new profiles", async () => {
    const { fetchMock } = await openEditor("/profiles/new", "windows");
    setName("Preset");
    const body = await create(fetchMock);
    expect(body.fingerprint_options.noise).toBe(false);
    expect(body.fingerprint_options.storage_quota_mb).toBe(50000);
    expect(body.fingerprint_options.portable_cookies).toBe(true);
  });

  it("rolls the noise and quota preset back to kernel defaults", async () => {
    const { fetchMock } = await openEditor("/profiles/new", "windows");
    fireEvent.click(radio("指纹噪声", "自动"));
    fireEvent.click(radio("存储配额", "按种子自动"));
    setName("Rollback");
    const body = await create(fetchMock);
    expect(body.fingerprint_options.noise).toBeNull();
    expect(body.fingerprint_options.storage_quota_mb).toBeNull();
  });

  it("keeps transparent proxy off until a proxy is set", async () => {
    await openEditor("/profiles/new");
    expect(screen.getByRole("checkbox", { name: /透明代理/ })).toBeDisabled();
    expect(screen.queryByRole("checkbox", { name: /Windows 语音列表/ })).not.toBeInTheDocument();
  });

  it("moves between segment choices with the arrow keys", async () => {
    await openEditor("/profiles/new");
    const auto = radio("指纹噪声", "关闭");
    auto.focus();
    fireEvent.keyDown(auto, { key: "ArrowLeft" });
    expect(radio("指纹噪声", "开启")).toHaveAttribute("aria-checked", "true");
    expect(radio("指纹噪声", "开启")).toHaveFocus();
  });

  it("hides the extra options for system Chrome", async () => {
    await openEditor("/profiles/new");
    fireEvent.change(screen.getByLabelText("浏览器"), { target: { value: "system_chrome" } });
    expect(screen.queryByRole("radiogroup", { name: "WebRTC" })).not.toBeInTheDocument();
    expect(screen.getByText(/不支持浏览器品牌、WebRTC IP 等额外伪装项/)).toBeInTheDocument();
  });
});

describe("exit check", () => {
  it("shows whether the exit IP is flagged as a proxy, and applies its timezone when following the IP", async () => {
    const { fetchMock } = await openEditor("/profiles/new", "macos", null, [
      {
        method: "POST",
        path: "/api/proxy/test",
        respond: {
          ok: true, ip: "150.31.13.127", country: "Japan", country_code: "JP", suggested_locale: "ja-JP", region: null, city: "Toyama",
          timezone: "Asia/Tokyo", org: "IIJ", asn: "AS2497", source: "test", connection_mode: "direct",
          ip_quality: {
            verdict: "flagged",
            summary: "已被标记为代理 / VPN / 机房 IP（proxycheck.io）：网站能看出你在用代理",
            signals: [
              { source: "proxycheck.io", status: "flagged", detail: "代理（Shadowsocks，风险 66）" },
              { source: "ip-api.com", status: "clean", detail: "没有标记（家庭宽带，IIJ）" },
            ],
            links: [{ name: "Scamalytics", url: "https://scamalytics.com/ip/150.31.13.127" }],
          },
        },
      },
    ]);
    fireEvent.click(screen.getByRole("button", { name: "检查直连出口" }));
    const panel = await screen.findByTestId("ip-quality");
    expect(panel).toHaveTextContent("IP 质量：已被标记");
    expect(panel).toHaveTextContent("proxycheck.io：已被标记 · 代理（Shadowsocks，风险 66）");
    expect(within(panel).getByRole("link", { name: "Scamalytics" })).toHaveAttribute("href", "https://scamalytics.com/ip/150.31.13.127");
    expect(screen.getByLabelText("时区")).toHaveValue("Asia/Tokyo");
    expect(screen.getByLabelText("语言区域")).toHaveValue("ja-JP");
    setName("Checked");
    expect((await create(fetchMock)).timezone).toBe("Asia/Tokyo");
  });

  it("asks for an address before checking a custom proxy", async () => {
    await openEditor("/profiles/new");
    fireEvent.click(radio("代理方式", "自定义代理"));
    expect(screen.getByRole("button", { name: "检查代理" })).toBeDisabled();
  });
});

describe("screen and browser language", () => {
  it("follows the computer's screen by default and can switch to a preset", async () => {
    const { fetchMock } = await openEditor("/profiles/new", "macos", [2560, 1440]);
    const picker = screen.getByRole("combobox", { name: "分辨率" });
    expect(picker).toHaveValue("real");
    expect(screen.getByRole("option", { name: "跟随电脑屏幕 2560 × 1440（推荐）" })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: "1920 × 1080 (Windows 常见)" } });
    setName("Custom screen");
    const body = await create(fetchMock);
    expect(body.fingerprint_options.screen).toBe("custom");
    expect([body.screen_width, body.screen_height]).toEqual([1920, 1080]);
  });

  it("hides the follow option when the screen cannot be read", async () => {
    await openEditor("/profiles/new", "windows");
    const picker = screen.getByRole("combobox", { name: "分辨率" });
    expect(within(picker).queryByRole("option", { name: /跟随电脑屏幕/ })).not.toBeInTheDocument();
  });

  it("saves a fixed browser language", async () => {
    const { fetchMock } = await openEditor("/profiles/new");
    fireEvent.change(screen.getByRole("combobox", { name: "浏览器语言" }), { target: { value: "zh-CN" } });
    setName("Chinese UI");
    expect((await create(fetchMock)).fingerprint_options.language).toBe("zh-CN");
  });
});

describe("cookies", () => {
  it("merges pasted Name=Value cookies through the backend", async () => {
    const { fetchMock } = await openEditor("/profiles/new", "macos", null, [
      { method: "POST", path: "/api/cookies/merge", respond: { cookies_json: '[{"name":"sid","value":"abc","domain":".example.com","path":"/"}]', format: "header", added: 1, total: 1 } },
    ]);
    fireEvent.click(screen.getByRole("button", { name: "合并 Cookie" }));
    fireEvent.change(screen.getByPlaceholderText(/粘贴要加进来的 Cookie/), { target: { value: "sid=abc" } });
    fireEvent.change(screen.getByPlaceholderText(/网站域名/), { target: { value: "example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "合并" }));
    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([url]) => String(url) === "/api/cookies/merge");
      expect(JSON.parse(String((call?.[1] as RequestInit).body))).toEqual({ text: "sid=abc", existing: null, domain: "example.com" });
    });
    expect(await screen.findByText(/已合并 1 条（Name=Value），现在共 1 条/)).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/支持 JSON、Netscape/)).toHaveValue('[{"name":"sid","value":"abc","domain":".example.com","path":"/"}]');
  });

  it("shows the merge error from the backend", async () => {
    await openEditor("/profiles/new", "macos", null, [{ method: "POST", path: "/api/cookies/merge", status: 400, respond: { detail: "Name=Value 格式不带域名" } }]);
    fireEvent.click(screen.getByRole("button", { name: "合并 Cookie" }));
    fireEvent.change(screen.getByPlaceholderText(/粘贴要加进来的 Cookie/), { target: { value: "sid=abc" } });
    fireEvent.click(screen.getByRole("button", { name: "合并" }));
    expect(await screen.findByText("Name=Value 格式不带域名")).toBeInTheDocument();
  });

  it("pulls the running browser's cookies back into the form", async () => {
    const pulled = '[{"name":"sid","value":"abc","domain":".example.com","path":"/"}]';
    const { fetchMock } = await openEditor("/profiles/profile-1/edit", "macos", null, [
      { method: "POST", path: "/api/profiles/profile-1/cookies/pull", respond: { cookies_json: pulled, count: 1 } },
    ]);
    fireEvent.click(screen.getByRole("button", { name: /从浏览器导回 Cookie/ }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url) === "/api/profiles/profile-1/cookies/pull")).toBe(true));
    expect(await screen.findByText(/已从浏览器导回 1 条 Cookie/)).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/支持 JSON、Netscape/)).toHaveValue(pulled);
  });

  it("shows the backend error when the browser cannot be read", async () => {
    await openEditor("/profiles/profile-1/edit", "macos", null, [
      { method: "POST", path: "/api/profiles/profile-1/cookies/pull", status: 409, respond: { detail: "浏览器没有在运行：请先启动这个浏览器，再导回它的 Cookie" } },
    ]);
    fireEvent.click(screen.getByRole("button", { name: /从浏览器导回 Cookie/ }));
    expect(await screen.findByText(/浏览器没有在运行/)).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/支持 JSON、Netscape/)).toHaveValue("");
  });

  it("exports cookies in the chosen format", async () => {
    const createObjectURL = vi.fn(() => "blob:x");
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL, revokeObjectURL: vi.fn() }));
    const clicks = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    const { fetchMock } = await openEditor("/profiles/profile-1/edit", "macos", null, [{ path: /\/cookies\/export/, respond: [] }]);
    fireEvent.change(screen.getByLabelText("导出格式"), { target: { value: "netscape" } });
    fireEvent.click(screen.getByRole("button", { name: /导出 Cookie/ }));
    expect(await screen.findByText("Cookie 文件已开始下载")).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([url]) => String(url) === "/api/profiles/profile-1/cookies/export?format=netscape")).toBe(true);
    expect(clicks).toHaveBeenCalled();
    expect((clicks.mock.contexts[0] as HTMLAnchorElement).download).toBe("Awscnn-cookies.txt");
  });

  it("hides pull and export until the profile exists", async () => {
    await openEditor("/profiles/new");
    expect(screen.queryByRole("button", { name: /从浏览器导回 Cookie/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /导出 Cookie/ })).not.toBeInTheDocument();
  });
});

describe("layout and summary", () => {
  it("lists every form section in the section navigation when editing", async () => {
    await openEditor("/profiles/profile-1/edit", "windows");
    const nav = screen.getByRole("navigation", { name: "表单分区" });
    expect(within(nav).getAllByRole("button").map((b) => b.textContent)).toEqual(["基础设置", "代理信息", "指纹配置", "更多指纹", "高级设置"]);
    for (const id of ["basic", "proxy", "fingerprint", "more-fingerprint", "advanced"]) expect(document.getElementById(`form-${id}`)).toBeInTheDocument();
  });

  it("summarises the geolocation and WebRTC choices", async () => {
    await openEditor("/profiles/new", "windows");
    const summary = screen.getByRole("complementary", { name: "概要" });
    expect(within(summary).getByText("真实（直连）")).toBeInTheDocument();
    expect(within(summary).getByText("基于 IP")).toBeInTheDocument();
    fireEvent.click(radio("地理位置", "禁止"));
    expect(within(summary).getByText("禁止")).toBeInTheDocument();
    expect(within(screen.getByRole("radiogroup", { name: "WebRTC" })).queryByRole("radio", { name: /禁用/ })).not.toBeInTheDocument();
  });

  it("swaps to another device of this computer's platform", async () => {
    await openEditor("/profiles/new");
    const device = screen.getByLabelText("设备型号");
    const before = (device as HTMLSelectElement).value;
    fireEvent.click(screen.getByRole("button", { name: "随机设备型号" }));
    expect((device as HTMLSelectElement).value).not.toBe(before);
    expect(within(screen.getByRole("complementary", { name: "概要" })).getByText("macOS")).toBeInTheDocument();
  });

  it("has no accessibility violations", async () => {
    const { container } = await openEditor("/profiles/profile-1/edit");
    await expectNoAxeViolations(container);
  });
});

describe("warm-up", () => {
  it("shows the target-aging copy, age stats and saves warm-up fields", async () => {
    profiles = [{ ...EXISTING, warmup_enabled: true, warmup_daily_max: 1, warmup_targets: ["amazon"] }];
    const { fetchMock } = await openEditor("/profiles/profile-1/edit", "macos", null, [
      {
        path: "/api/profiles/profile-1/warmup",
        respond: {
          age: { created_at: "2026-10-01T00:00:00Z", age_days: 21, warmup_sessions: 3, last_warmup_at: "2026-10-21T08:00:00Z" },
          runs: [{ id: "run-1", started_at: "2026-10-21T08:00:00Z", pages_visited: 6, status: "ok", reason: null }],
          warming: false,
        },
      },
      { path: "/api/profiles/profile-1/warmup/scripts", respond: { llm_configured: false, generating: false, last_generation: null, batches: [] } },
      { path: "/api/automation/hours", respond: { hours: null, open_now: true } },
    ]);
    expect(await screen.findByText(/定向养护：在目标平台留下并积累第一方 Cookie 年龄/)).toBeInTheDocument();
    expect(await screen.findByText(/已养号 3 次/)).toBeInTheDocument();
    expect(screen.getByText(/6 页/)).toBeInTheDocument();
    expect(await screen.findByText(/还没有配置 AI 接口/)).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "Facebook" }));
    fireEvent.click(screen.getByRole("button", { name: /^保存/ }));
    await waitFor(() => expect(saved(fetchMock, "PUT")).toBeDefined());
    const body = saved(fetchMock, "PUT");
    expect(body.warmup_enabled).toBe(true);
    expect(body.warmup_targets).toEqual(["amazon", "facebook"]);
  });

  it("keeps warm-up controls hidden until enabled", async () => {
    await openEditor("/profiles/new", "windows");
    expect(screen.getByText("养号（定时自动浏览养护）")).toBeInTheDocument();
    expect(screen.queryByText(/定向养护：在目标平台/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: /养号/ }));
    expect(await screen.findByText(/定向养护：在目标平台/)).toBeInTheDocument();
  });

  it("approves an AI script batch and runs a warm-up on demand", async () => {
    profiles = [{ ...EXISTING, warmup_enabled: true }];
    const { fetchMock } = await openEditor("/profiles/profile-1/edit", "macos", null, [
      { path: "/api/profiles/profile-1/warmup", respond: { age: { created_at: null, age_days: null, warmup_sessions: 0, last_warmup_at: null }, runs: [], warming: false } },
      {
        path: "/api/profiles/profile-1/warmup/scripts",
        respond: {
          llm_configured: true, generating: false, last_generation: null,
          batches: [{ batch_id: "b1", created_at: "2026-10-24T08:00:00Z", status: "draft", model: "m", scripts: [{ id: "s1", theme: "周末露营", steps: [{ kind: "target", platform: "youtube", platform_name: "YouTube", search_query: "露营装备", dwell: "long", follow_link: true }] }] }],
        },
      },
      { method: "POST", path: /\/batches\/b1\/approve$/, respond: { ok: true } },
      { method: "POST", path: "/api/profiles/profile-1/warmup/run", respond: { ok: true, started: true } },
      { path: "/api/automation/hours", respond: { hours: "09-18", open_now: false } },
    ]);
    expect(await screen.findByText("YouTube · 搜「露营装备」 · 长停 · 跟一条链接")).toBeInTheDocument();
    expect(screen.getByText(/当前不在自动化时段（09-18）内/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "整批批准" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => /\/batches\/b1\/approve$/.test(String(url)))).toBe(true));
    fireEvent.click(screen.getByRole("button", { name: "立即养一次" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url) === "/api/profiles/profile-1/warmup/run")).toBe(true));
  });
});

describe("saving and leaving", () => {
  it("requires a name and focuses it", async () => {
    const { fetchMock } = await openEditor("/profiles/new");
    fireEvent.click(screen.getByRole("button", { name: /^创建/ }));
    expect(await screen.findByText("请填写名称")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: /^名称/ })).toHaveFocus();
    expect(saved(fetchMock)).toBeUndefined();
  });

  it("saves with ⌘/Ctrl+S, then returns to the list with the profile open", async () => {
    const { fetchMock, router } = await openEditor("/profiles/profile-1/edit");
    setName("改过的名字");
    expect(screen.getByText("有改动尚未保存")).toBeInTheDocument();
    fireEvent.keyDown(window, { key: "s", ctrlKey: true, metaKey: true });
    await waitFor(() => expect(saved(fetchMock, "PUT")?.name).toBe("改过的名字"));
    await waitFor(() => expect(router.state.location.pathname).toBe("/profiles"));
    expect(router.state.location.search).toBe("?p=profile-1");
    expect(await screen.findByText("已保存「改过的名字」")).toBeInTheDocument();
  });

  it("shows why the backend refused, and stays", async () => {
    const { router } = await openEditor("/profiles/profile-1/edit", "macos", null, [
      { method: "PUT", path: /\/api\/profiles\/profile-1$/, status: 422, respond: { detail: [{ msg: "端口必须是 1–65535" }] } },
    ]);
    setName("x");
    fireEvent.click(screen.getByRole("button", { name: /^保存/ }));
    expect(await screen.findByText("端口必须是 1–65535")).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/profiles/profile-1/edit");
  });

  it("asks before leaving with unsaved changes", async () => {
    const { router } = await openEditor("/profiles/profile-1/edit");
    setName("没保存");
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    const dialog = await screen.findByRole("dialog", { name: "放弃没保存的修改？" });
    fireEvent.click(within(dialog).getByRole("button", { name: "继续编辑" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(router.state.location.pathname).toBe("/profiles/profile-1/edit");
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    fireEvent.click(within(await screen.findByRole("dialog", { name: "放弃没保存的修改？" })).getByRole("button", { name: "放弃修改" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/profiles"));
  });

  it("leaves without asking when nothing changed", async () => {
    const { router } = await openEditor("/profiles/profile-1/edit");
    expect(screen.getByText("没有修改")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/profiles"));
  });

  it("offers to restore an unsaved draft after a reload", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const first = await openEditor("/profiles/profile-1/edit");
    setName("草稿名字");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    vi.useRealTimers();
    first.unmount();

    await openEditor("/profiles/profile-1/edit");
    expect(screen.getByText("有一份没保存的修改")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: /^名称/ })).toHaveValue("Awscnn");
    fireEvent.click(screen.getByRole("button", { name: "恢复" }));
    expect(screen.getByRole("textbox", { name: /^名称/ })).toHaveValue("草稿名字");
    expect(screen.getByText("有改动尚未保存")).toBeInTheDocument();
  });

  it("moves the profile to the trash from the editor", async () => {
    const { fetchMock, router } = await openEditor("/profiles/profile-1/edit", "macos", null, [{ method: "DELETE", path: "/api/profiles/profile-1", respond: { ok: true } }]);
    fireEvent.click(screen.getByRole("button", { name: "移到回收站" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url, init]) => init?.method === "DELETE" && String(url) === "/api/profiles/profile-1")).toBe(true));
    await waitFor(() => expect(router.state.location.pathname).toBe("/profiles"));
  });

  it("resets the profile to a fresh environment from the editor", async () => {
    const { fetchMock, router } = await openEditor("/profiles/profile-1/edit", "macos", null, [
      { path: "/api/mail/addresses?profile_id=profile-1", respond: [] },
      { path: "/api/profiles/profile-1/vault", respond: { ok: true, entries: [] } },
      {
        method: "POST",
        path: "/api/profiles/profile-1/reset",
        respond: (body: unknown) => ({
          ok: true, profile: { id: "profile-1" }, was_running: false, files_removed: 3, old_fingerprint_seed: 1,
          new_fingerprint_seed: 77777, device_profile: "mba_13_m2_2022", bindings: (body as { bindings: string }).bindings,
          mail_addresses: 0, vault_entries: 0,
        }),
      },
    ]);
    fireEvent.click(screen.getByRole("button", { name: "一键重置环境" }));
    const dialog = await screen.findByRole("dialog", { name: /重置为全新环境/ });
    fireEvent.click(within(dialog).getByRole("button", { name: "重置环境" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url, init]) => init?.method === "POST" && String(url) === "/api/profiles/profile-1/reset")).toBe(true));
    await waitFor(() => expect(router.state.location.pathname).toBe("/profiles"));
  });

  it("says so when the profile does not exist", async () => {
    mockFetch(routes());
    renderApp("/profiles/nope/edit");
    expect(await screen.findByText("没有这个环境")).toBeInTheDocument();
  });

  it("switches between macOS desktop and iOS mobile environments from the OS selector", async () => {
    const { fetchMock } = await openEditor("/profiles/new", "macos", [2560, 1440]);
    const deviceSelect = screen.getByLabelText("设备型号");
    expect(within(deviceSelect).queryByRole("option", { name: "iPhone 15" })).not.toBeInTheDocument();
    expect(within(deviceSelect).getByRole("option", { name: "真实 Mac 原生" })).toBeInTheDocument();

    fireEvent.click(radio("操作系统", "iOS（iPhone 手机）"));
    const browserSelect = screen.getByLabelText("浏览器");
    expect(within(browserSelect).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Apple WebKit（Safari 真机引擎 · 不占名额）",
    ]);
    expect(within(deviceSelect).getByRole("option", { name: "iPhone 15" })).toBeInTheDocument();
    expect(within(deviceSelect).queryByRole("option", { name: "真实 Mac 原生" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("浏览器内存")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("GPU 预设")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("浏览器品牌")).not.toBeInTheDocument();
    const resolutionSelect = screen.getByRole("combobox", { name: "分辨率" });
    expect(within(resolutionSelect).queryByRole("option", { name: /跟随电脑屏幕/ })).not.toBeInTheDocument();
    expect(within(resolutionSelect).getByRole("option", { name: "393 × 852 (iPhone 15 / 16)" })).toBeInTheDocument();

    setName("My iPhone");
    const body = await create(fetchMock);
    expect(body).toMatchObject({ platform: "ios", device_profile: "iphone_15", browser_engine: "webkit", screen_width: 393, screen_height: 852 });
    expect(body.user_agent).toContain("CPU iPhone OS 18_7");
    expect(body.user_agent).toContain("Version/26.3");
  });

  it("warns on legacy Chromium iOS profiles and offers a one-click migration to Apple WebKit", async () => {
    profiles = [
      makeProfile({
        ...EXISTING,
        platform: "ios",
        device_profile: "iphone_15",
        browser_engine: "cloakbrowser",
        screen_width: 393,
        screen_height: 852,
      }),
    ];
    const { fetchMock, container } = await openEditor("/profiles/profile-1/edit", "macos");
    const browserSelect = screen.getByLabelText("浏览器") as HTMLSelectElement;
    expect(browserSelect.value).toBe("cloakbrowser");
    expect(within(browserSelect).getByRole("option", { name: "Chromium 仅外观（易穿帮且占名额，建议切回 Apple WebKit）" })).toBeInTheDocument();
    expect(screen.getByText(/旧版 Chromium 仅外观模式风险提示/)).toBeInTheDocument();
    await expectNoAxeViolations(container);

    fireEvent.click(screen.getByRole("button", { name: "一键切回 Apple WebKit" }));
    expect(browserSelect.value).toBe("webkit");
    expect(within(browserSelect).queryByRole("option", { name: /Chromium 仅外观/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/旧版 Chromium 仅外观模式风险提示/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /^保存/ }));
    await waitFor(() => expect(saved(fetchMock, "PUT")).toBeDefined());
    expect(saved(fetchMock, "PUT").browser_engine).toBe("webkit");
  });

  it("lets a new CloakBrowser environment explicitly pick the 145 open-source unlimited-multi-open kernel", async () => {
    const { fetchMock } = await openEditor("/profiles/new", "macos", [2560, 1440], [
      {
        path: "/api/kernel",
        respond: {
          version: "158.0.8127.36.1",
          license: { tier: "free", plan: "free", can_pin: false, key_stored: true },
          installed_kernels: [
            { name: "chromium-158.0.8127.36.1-pro", version: "158.0.8127.36.1", pro: true, size_bytes: 100, in_use: true, profiles_count: 10 },
            { name: "chromium-145.0.7632.109.2", version: "145.0.7632.109.2", pro: false, size_bytes: 100, in_use: false, profiles_count: 0 },
          ],
        },
      },
    ]);

    const quickOssBtn = await screen.findByRole("button", { name: /一键选用 145\.0\.7632\.109\.2 开源内核/ });
    fireEvent.click(quickOssBtn);
    expect(screen.getByLabelText("防检测内核版本")).toHaveValue("145.0.7632.109.2");

    setName("多开辅助号 145");
    const body = await create(fetchMock);
    expect(body).toMatchObject({
      name: "多开辅助号 145",
      browser_engine: "cloakbrowser",
      kernel_version: "145.0.7632.109.2",
    });
    expect((body as { fingerprint_options?: { portable_cookies?: boolean } }).fingerprint_options?.portable_cookies).toBe(false);
  });

  it("shows Intel Mac presets, Intel/AMD Metal GPU presets, and macOS < 14 WebKit warning on x86_64 hosts", async () => {
    const fetchMock = mockFetch(
      shellRoutes([
        {
          path: "/api/status",
          respond: {
            ...STATUS,
            host_os: "macos",
            host_arch: "x86_64",
            host_screen: [1792, 1120],
            webkit_ios_supported: false,
            webkit_ios_reason: "iPhone WebKit 内核需要 macOS 14 Sonoma 及以上系统（当前为 macOS 13）。",
          },
        },
        { path: "/api/profiles", respond: () => profiles },
        { path: "/api/groups", respond: [] },
        { path: "/api/proxy-presets", respond: [] },
        { path: "/api/warmup/targets", respond: [] },
        { method: "POST", path: "/api/profiles", respond: (body: unknown) => ({ ...EXISTING, ...(body as object), id: "new-intel" }) },
      ]),
    );
    renderApp("/profiles/new");
    await screen.findByRole("textbox", { name: /^名称/ });

    const deviceSelect = screen.getByLabelText("设备型号");
    expect(within(deviceSelect).getByRole("option", { name: 'MacBook Pro 16" (Intel 2019)' })).toBeInTheDocument();
    expect(within(deviceSelect).queryByRole("option", { name: "MacBook Pro 14 M4 (2024)" })).not.toBeInTheDocument();
    expect(screen.getByText(/在这台 Intel Mac 上，内核按稳定种子生成整套 Mac 设备/)).toBeInTheDocument();

    const gpuSelect = screen.getByLabelText("GPU 预设");
    expect(within(gpuSelect).getByRole("option", { name: "macOS AMD Radeon Pro 5300M" })).toBeInTheDocument();
    expect(within(gpuSelect).queryByRole("option", { name: "Apple M4" })).not.toBeInTheDocument();

    // Switching to iOS shows the backend macOS < 14 WebKit warning banner immediately.
    fireEvent.click(radio("操作系统", "iOS（iPhone 手机）"));
    expect(screen.getByText("当前 macOS 版本不支持 Apple WebKit 手机引擎")).toBeInTheDocument();
    expect(screen.getByText(/iPhone WebKit 内核需要 macOS 14 Sonoma/)).toBeInTheDocument();

    // Switch back to macOS, pick an Intel Mac preset and save.
    fireEvent.click(radio("操作系统", "macOS（电脑）"));
    fireEvent.change(deviceSelect, { target: { value: "imac_27_intel_2020" } });
    setName("Intel iMac 号");
    const body = await create(fetchMock);
    expect(body).toMatchObject({
      name: "Intel iMac 号",
      platform: "macos",
      device_profile: "imac_27_intel_2020",
      gpu_vendor: "Google Inc. (AMD)",
      gpu_renderer: "ANGLE (ATI Technologies Inc., ANGLE Metal Renderer: AMD Radeon Pro 5500 XT, Unspecified Version)",
    });
  });
});

describe("Windows host parity", () => {
  it("defaults new profiles on a Windows host to platform=windows + authentic D3D11 hardware preset, follows screen, and hides all iOS/WebKit/Apple M* controls", async () => {
    const { fetchMock, container } = await openEditor("/profiles/new", "windows", [1920, 1080]);

    // OS is locked to Windows; no macOS/iOS segmented switch
    expect(screen.queryByRole("radiogroup", { name: "操作系统" })).not.toBeInTheDocument();
    expect(screen.queryByText(/iOS（iPhone 手机）/)).not.toBeInTheDocument();

    // Browser dropdown has only system Chrome and CloakBrowser, never Apple WebKit
    const browserSelect = screen.getByLabelText("浏览器") as HTMLSelectElement;
    expect(browserSelect.value).toBe("cloakbrowser");
    expect(within(browserSelect).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "稳定原生（系统 Chrome）",
      "防检测浏览器（CloakBrowser）",
    ]);

    // Device dropdown offers only Windows models, never iPhone or MacBook/Apple M*
    const deviceSelect = screen.getByLabelText("设备型号") as HTMLSelectElement;
    expect(deviceSelect.value).toBe("win_desktop_uhd_770_1080");
    const deviceOptionNames = within(deviceSelect).getAllByRole("option").map((o) => o.textContent ?? "");
    expect(deviceOptionNames.some((n) => /iPhone|MacBook|iMac|Mac mini|Mac Studio/i.test(n))).toBe(false);
    expect(deviceOptionNames.some((n) => n.includes("Windows 台式机 · Intel UHD 770"))).toBe(true);

    // GPU preset dropdown offers only Windows D3D11 GPUs, never Apple M1..M5
    const gpuPresetSelect = screen.getByLabelText("GPU 预设");
    const gpuOptionNames = within(gpuPresetSelect)
      .getAllByRole("option")
      .map((o) => o.textContent ?? "")
      .filter((n) => n !== "选择预设…");
    expect(gpuOptionNames.length).toBeGreaterThan(0);
    expect(gpuOptionNames.every((n) => !n.startsWith("Apple "))).toBe(true);

    // Screen follows host 1920x1080 display by default; extensions placeholder uses Windows backslash path
    expect(screen.getByRole("combobox", { name: "分辨率" })).toHaveValue("real");
    expect(screen.getByRole("option", { name: "跟随电脑屏幕 1920 × 1080（推荐）" })).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/C:\\Extensions\\MyExtension/)).toBeInTheDocument();

    await expectNoAxeViolations(container);

    setName("Windows 主力店 #1");
    const body = await create(fetchMock);
    expect(body).toMatchObject({
      name: "Windows 主力店 #1",
      platform: "windows",
      browser_engine: "cloakbrowser",
      device_profile: "win_desktop_uhd_770_1080",
      screen_width: 1920,
      screen_height: 1080,
      hardware_concurrency: 16,
      device_memory: 8,
      gpu_vendor: "Google Inc. (Intel)",
      fingerprint_options: {
        noise: false,
        storage_quota_mb: 50000,
        portable_cookies: true,
      },
    });
    expect(body.gpu_renderer).toContain("Direct3D11");
    expect(body.gpu_renderer).not.toContain("Apple");
  });

  it("creates Windows nursery profiles (/nursery/new) with Windows D3D11 defaults and switches cleanly to native_windows for system_chrome", async () => {
    const { fetchMock } = await openEditor("/nursery/new", "windows", [1920, 1080]);
    expect(screen.getByLabelText("设备型号")).toHaveValue("win_desktop_uhd_770_1080");

    fireEvent.change(screen.getByLabelText("浏览器"), { target: { value: "system_chrome" } });
    expect(screen.getByLabelText("设备型号")).toHaveValue("native_windows");

    fireEvent.change(screen.getByLabelText("浏览器"), { target: { value: "cloakbrowser" } });
    expect(screen.getByLabelText("设备型号")).toHaveValue("win_desktop_uhd_770_1080");

    setName("Gmail Windows 产房-1");
    const body = await create(fetchMock);
    expect(body).toMatchObject({
      name: "Gmail Windows 产房-1",
      group_name: "Gmail 专用产房",
      platform: "windows",
      device_profile: "win_desktop_uhd_770_1080",
      browser_engine: "cloakbrowser",
    });
  });

  it("explains with a warning banner when an imported iOS profile is opened on a Windows host and coerces it to Windows desktop", async () => {
    profiles = [
      makeProfile({
        ...EXISTING,
        platform: "ios",
        device_profile: "iphone_15",
        browser_engine: "webkit",
        screen_width: 393,
        screen_height: 852,
      }),
    ];
    const { container } = await openEditor("/profiles/profile-1/edit", "windows", [1920, 1080]);
    expect(screen.getByText("iPhone（iOS）环境仅支持在 macOS 上运行")).toBeInTheDocument();
    expect(screen.getByText(/当前电脑是 Windows，不支持 Apple WebKit 手机环境/)).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /Apple WebKit/ })).not.toBeInTheDocument();
    await expectNoAxeViolations(container);
  });

  it("allows upgrading an opened older Pro profile forward to the newest Pro kernel while keeping OSS 145 locked", async () => {
    profiles = [
      makeProfile({
        ...EXISTING,
        browser_engine: "cloakbrowser",
        kernel_version: "158.0.8127.36.1",
        last_opened_at: "2026-12-27T10:00:00+00:00",
      }),
    ];
    const kernelRoute = {
      path: "/api/kernel",
      respond: {
        version: "159.0.8154.58.1",
        license: { tier: "free", plan: "free", can_pin: false, key_stored: true },
        installed_kernels: [
          { name: "chromium-159.0.8154.58.1-pro", version: "159.0.8154.58.1", pro: true, size_bytes: 100, in_use: true, profiles_count: 11 },
          { name: "chromium-158.0.8127.36.1-pro", version: "158.0.8127.36.1", pro: true, size_bytes: 100, in_use: true, profiles_count: 32 },
          { name: "chromium-145.0.7632.109.2", version: "145.0.7632.109.2", pro: false, size_bytes: 100, in_use: false, profiles_count: 0 },
        ],
      },
    };
    const { fetchMock } = await openEditor("/profiles/profile-1/edit", "macos", [2560, 1440], [kernelRoute]);

    const upgradeBtn = await screen.findByRole("button", { name: "升级到 159.0.8154.58.1" });
    fireEvent.click(upgradeBtn);
    expect(screen.getByText(/保存后升级到新版 Pro/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "恢复原版本" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /^保存/ }));
    await waitFor(() => expect(saved(fetchMock, "PUT")).toBeDefined());
    expect(saved(fetchMock, "PUT").kernel_version).toBe("159.0.8154.58.1");
  });
});
