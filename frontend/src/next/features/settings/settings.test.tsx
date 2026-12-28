import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetConnectionForTests } from "../../shared/api/connection";
import { expectNoAxeViolations, mockFetch, renderApp, shellRoutes, STATUS, type MockRoute } from "../../test/utils";
import type { AppUpdateState, KernelOverview } from "./api";
import { page } from "../../shared/lib/page";

const MB = 1024 * 1024;

function overview(patch: Partial<KernelOverview> = {}): KernelOverview {
  return {
    wrapper_version: "0.6.2",
    platform: "darwin-arm64",
    cache_dir: "/Users/me/.cloakbrowser",
    license: { tier: "free", plan: "free", expires: null, can_pin: false, key_stored: true },
    settings: { auto_update: true, release_channel: "stable", pinned_version: null },
    version: "154.0.8037.57.1",
    installed: true,
    pinned: false,
    bundled_version: "146.0.7680.177.5",
    installed_kernels: [
      { name: "chromium-154.0.8037.57.1-pro", version: "154.0.8037.57.1", pro: true, size_bytes: 408 * MB, in_use: true },
      { name: "chromium-145.0.7632.109.2", version: "145.0.7632.109.2", pro: false, size_bytes: 367 * MB, in_use: false },
    ],
    running_count: 0,
    ...patch,
  };
}

const NO_LICENSE = { tier: "none" as const, plan: null, expires: null, can_pin: true, key_stored: false };

function updateState(patch: Partial<AppUpdateState> = {}): AppUpdateState {
  return { phase: "idle", supported: true, current_version: "0.7.2", last_result: null, ...patch };
}

let running: number;

function routes(extra: MockRoute[] = []): MockRoute[] {
  return shellRoutes([...extra, { path: "/api/status", respond: () => ({ ...STATUS, running_count: running }) }]);
}

async function open(path: string, extra: MockRoute[] = [], heading?: string) {
  const fetchMock = mockFetch(routes(extra));
  const utils = renderApp(path, undefined, { auth: true });
  await screen.findByRole("heading", { name: "设置" });
  if (heading) await screen.findByRole("heading", { name: heading });
  return { fetchMock, ...utils };
}

function bodies(fetchMock: ReturnType<typeof mockFetch>, method: string, url: string) {
  return fetchMock.mock.calls
    .filter(([u, init]) => String(u) === url && (init?.method ?? "GET") === method)
    .map(([, init]) => (typeof init?.body === "string" ? JSON.parse(init.body) : init?.body));
}

async function confirmWith(label: string) {
  const dialog = await screen.findByRole("dialog");
  fireEvent.click(within(dialog).getByRole("button", { name: label }));
}

async function cancelDialog() {
  const dialog = await screen.findByRole("dialog");
  fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
}

beforeEach(() => {
  running = 0;
  resetConnectionForTests();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("settings landing", () => {
  it("lists every section as a card, with 检测 and 数据 first and no appearance card", async () => {
    await open("/settings", [{ path: "/api/kernel", respond: overview() }]);
    const nav = await screen.findByRole("navigation", { name: "设置分类" });
    expect(within(nav).getAllByRole("link").map((link) => link.getAttribute("href"))).toEqual([
      "/settings/checks",
      "/settings/data",
      "/settings/kernel",
      "/settings/ai",
      "/settings/agent",
      "/settings/vault",
      "/settings/automation",
      "/settings/account",
      "/settings/about",
    ]);
    expect(within(nav).getByRole("link", { name: /浏览器内核/ })).toHaveTextContent("145.0.7632.159.1");
    expect(within(nav).getByRole("link", { name: /关于与更新/ })).toHaveTextContent("v0.7.2");
    expect(screen.queryByRole("radio", { name: "深色" })).not.toBeInTheDocument();
    await expectNoAxeViolations(document.body);
  });

  it("opens a section with a way back to the cards", async () => {
    const { router } = await open("/settings", [{ path: "/api/kernel", respond: overview() }]);
    fireEvent.click(await screen.findByRole("link", { name: /浏览器内核/ }));
    expect(await screen.findByRole("heading", { name: "浏览器内核" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/settings/kernel");
    expect(screen.queryByRole("navigation", { name: "设置分类" })).not.toBeInTheDocument();
    fireEvent.click(within(document.getElementById("main")!).getByRole("link", { name: /^设置$/ }));
    expect(await screen.findByRole("navigation", { name: "设置分类" })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/settings");
  });
});

describe("settings › kernel", () => {
  it("shows the kernel in use, the license and reclaimable versions", async () => {
    await open("/settings/kernel", [{ path: "/api/kernel", respond: overview() }], "浏览器内核");
    expect(await screen.findByText("免费 GitHub 密钥")).toBeInTheDocument();
    expect(screen.getAllByText("154.0.8037.57.1").length).toBeGreaterThan(0);
    expect(screen.getByText(/1 个旧版本没在用，共 367.0 MB/)).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /删除内核/ })).toHaveLength(1);
    expect(screen.getByText("位置：/Users/me/.cloakbrowser")).toBeInTheDocument();
    await expectNoAxeViolations(document.body);
  });

  it("does not let a free key pin a version", async () => {
    await open("/settings/kernel", [{ path: "/api/kernel", respond: overview() }], "浏览器内核");
    expect(await screen.findByLabelText("锁定版本")).toBeDisabled();
    expect(screen.getByText(/官方不允许锁定版本/)).toBeInTheDocument();
  });

  it("checks for a newer kernel and updates it", async () => {
    const { fetchMock } = await open(
      "/settings/kernel",
      [
        { path: "/api/kernel", respond: overview() },
        { method: "POST", path: "/api/kernel/check", respond: { current_version: "154.0.8037.57.1", latest_version: "155.0.1.1.1", update_available: true, pinned: false } },
        {
          method: "POST",
          path: "/api/kernel/update",
          respond: { ok: true, updated: true, wrapper_version: "0.6.2", current_version: "154.0.8037.57.1", available_version: "155.0.1.1.1", installed_version: "155.0.1.1.1", platform: "darwin-arm64", binary_verified: true, restart_required: true, message: "CloakBrowser 内核已更新并验证为 155.0.1.1.1" },
        },
      ],
      "浏览器内核",
    );
    fireEvent.click(await screen.findByRole("button", { name: "检查更新" }));
    expect(await screen.findByText(/发现新内核 155.0.1.1.1/)).toBeInTheDocument();
    expect(screen.getByText("155.0.1.1.1")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "立即更新" }));
    expect(await screen.findByText(/已更新并验证为 155.0.1.1.1/)).toBeInTheDocument();
    expect(bodies(fetchMock, "POST", "/api/kernel/update")).toHaveLength(1);
  });

  it("saves update settings only after a change", async () => {
    const { fetchMock } = await open(
      "/settings/kernel",
      [
        { path: "/api/kernel", respond: overview() },
        { method: "PUT", path: "/api/kernel/settings", respond: (settings: unknown) => overview({ settings: settings as KernelOverview["settings"] }) },
      ],
      "浏览器内核",
    );
    const save = await screen.findByRole("button", { name: "保存设置" });
    expect(save).toBeDisabled();
    fireEvent.click(screen.getByRole("switch", { name: /自动下载新内核/ }));
    fireEvent.change(screen.getByLabelText("更新渠道"), { target: { value: "preview" } });
    fireEvent.click(save);
    expect(await screen.findByText("内核设置已保存")).toBeInTheDocument();
    expect(bodies(fetchMock, "PUT", "/api/kernel/settings")).toEqual([{ auto_update: false, release_channel: "preview", pinned_version: null }]);
    expect(await screen.findByText("预览渠道")).toBeInTheDocument();
  });

  it("saves a typed license key and clears the field", async () => {
    const { fetchMock } = await open(
      "/settings/kernel",
      [
        { path: "/api/kernel", respond: overview({ license: NO_LICENSE }) },
        { method: "POST", path: "/api/kernel/license", respond: overview() },
      ],
      "浏览器内核",
    );
    const input = (await screen.findByLabelText("CloakBrowser 授权密钥")) as HTMLInputElement;
    expect(input.type).toBe("password");
    expect(screen.getByRole("button", { name: "保存密钥" })).toBeDisabled();
    fireEvent.change(input, { target: { value: "cb_test_fixture_000" } });
    fireEvent.click(screen.getByRole("button", { name: "保存密钥" }));
    expect(await screen.findByText(/授权密钥已保存并通过验证/)).toBeInTheDocument();
    expect(bodies(fetchMock, "POST", "/api/kernel/license")).toEqual([{ license_key: "cb_test_fixture_000" }]);
    expect(input.value).toBe("");
    expect(screen.getByRole("button", { name: "更换密钥" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "移除密钥" })).toBeInTheDocument();
  });

  it("keeps the typed key and shows the error when the key is rejected", async () => {
    await open(
      "/settings/kernel",
      [
        { path: "/api/kernel", respond: overview({ license: NO_LICENSE }) },
        { method: "POST", path: "/api/kernel/license", status: 400, respond: { detail: "这个授权密钥没有通过官方验证，已恢复之前的设置。请核对密钥后重新输入。" } },
      ],
      "浏览器内核",
    );
    const input = (await screen.findByLabelText("CloakBrowser 授权密钥")) as HTMLInputElement;
    fireEvent.change(input, { target: { value: "cb_test_fixture_999" } });
    fireEvent.click(screen.getByRole("button", { name: "保存密钥" }));
    expect(await screen.findByText(/没有通过官方验证/)).toBeInTheDocument();
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input.value).toBe("cb_test_fixture_999");
  });

  it("removes a stored license key after confirmation", async () => {
    const { fetchMock } = await open(
      "/settings/kernel",
      [
        { path: "/api/kernel", respond: overview() },
        { method: "DELETE", path: "/api/kernel/license", respond: overview({ license: NO_LICENSE }) },
      ],
      "浏览器内核",
    );
    expect(await screen.findByText(/已保存授权密钥/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "移除密钥" }));
    await cancelDialog();
    expect(bodies(fetchMock, "DELETE", "/api/kernel/license")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "移除密钥" }));
    await confirmWith("移除密钥");
    expect(await screen.findByText(/已移除保存的授权密钥/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "保存密钥" })).toBeInTheDocument();
  });

  it("does not delete old kernels while a browser runs", async () => {
    running = 1;
    await open("/settings/kernel", [{ path: "/api/kernel", respond: overview() }], "浏览器内核");
    const button = await screen.findByRole("button", { name: "删除内核 145.0.7632.109.2" });
    await waitFor(() => expect(button).toBeDisabled());
    expect(screen.getByText(/关闭全部浏览器后才能删除旧内核/)).toBeInTheDocument();
  });

  it("deletes an old kernel only after confirmation", async () => {
    const { fetchMock } = await open(
      "/settings/kernel",
      [
        { path: "/api/kernel", respond: overview() },
        { method: "DELETE", path: "/api/kernel/versions/chromium-145.0.7632.109.2", respond: { ok: true, freed_bytes: 367 * MB } },
      ],
      "浏览器内核",
    );
    const button = await screen.findByRole("button", { name: "删除内核 145.0.7632.109.2" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await cancelDialog();
    expect(bodies(fetchMock, "DELETE", "/api/kernel/versions/chromium-145.0.7632.109.2")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "删除内核 145.0.7632.109.2" }));
    await confirmWith("删除");
    expect(await screen.findByText(/释放 367.0 MB/)).toBeInTheDocument();
  });

  it("explains a failed load and retries", async () => {
    let fail = true;
    mockFetch(routes([{ path: "/api/kernel", respond: () => (fail ? new Error() : overview()) }]));
    const real = (globalThis.fetch as ReturnType<typeof vi.fn>).getMockImplementation()!;
    vi.mocked(globalThis.fetch).mockImplementation(async (input, init) =>
      String(input) === "/api/kernel" && fail ? new Response(JSON.stringify({ detail: "读取内核目录失败" }), { status: 500 }) : real(input, init),
    );
    renderApp("/settings/kernel");
    expect(await screen.findByText("读取内核目录失败")).toBeInTheDocument();
    expect(screen.getByText("内核信息没有读出来")).toBeInTheDocument();
    fail = false;
    fireEvent.click(screen.getByRole("button", { name: "重试" }));
    expect(await screen.findByText("免费 GitHub 密钥")).toBeInTheDocument();
  });
});

describe("settings › AI", () => {
  const LLM = { configured: true, base_url: "https://api.example.com/v1", model: "gpt-4o-mini", has_api_key: true, executor_model: null, executor_effort: null };

  it("shows the saved endpoint without the key and saves edits", async () => {
    const { fetchMock } = await open(
      "/settings/ai",
      [
        { path: "/api/settings/llm", respond: LLM },
        { method: "PUT", path: "/api/settings/llm", respond: (body: { base_url: string; model: string; executor_model: string; executor_effort: string }) => ({ ...LLM, ...body, executor_effort: body.executor_effort || null, executor_model: body.executor_model || null }) },
      ],
      "AI 接口",
    );
    expect(await screen.findByLabelText("接口地址")).toHaveValue("https://api.example.com/v1");
    expect(screen.getByText("已配置")).toBeInTheDocument();
    const key = screen.getByLabelText("API 密钥");
    expect(key).toHaveValue("");
    expect(key).toHaveAttribute("placeholder", "已配置（留空表示不修改）");
    expect(screen.getByRole("button", { name: "保存设置" })).toBeDisabled();

    fireEvent.change(screen.getByLabelText("模型"), { target: { value: "deepseek-chat" } });
    fireEvent.change(screen.getByLabelText("执行强度"), { target: { value: "high" } });
    fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
    expect(await screen.findByText("AI 接口设置已保存")).toBeInTheDocument();
    // An empty key field means "keep the stored key".
    expect(bodies(fetchMock, "PUT", "/api/settings/llm")).toEqual([
      { base_url: "https://api.example.com/v1", model: "deepseek-chat", api_key: null, executor_model: "", executor_effort: "high" },
    ]);
    await expectNoAxeViolations(document.body);
  });

  it("sends a new key once and clears the field", async () => {
    const { fetchMock } = await open(
      "/settings/ai",
      [
        { path: "/api/settings/llm", respond: { ...LLM, configured: false, has_api_key: false } },
        { method: "PUT", path: "/api/settings/llm", respond: LLM },
      ],
      "AI 接口",
    );
    expect(await screen.findByText(/还没配置完整/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("API 密钥"), { target: { value: "sk-test-fixture" } });
    fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
    expect(await screen.findByText("已配置，AI 功能可用。")).toBeInTheDocument();
    expect(bodies(fetchMock, "PUT", "/api/settings/llm")[0].api_key).toBe("sk-test-fixture");
    expect(screen.getByLabelText("API 密钥")).toHaveValue("");
  });

  it("shows why saving failed", async () => {
    await open(
      "/settings/ai",
      [
        { path: "/api/settings/llm", respond: LLM },
        { method: "PUT", path: "/api/settings/llm", status: 422, respond: { detail: [{ msg: "接口地址必须以 http:// 或 https:// 开头" }] } },
      ],
      "AI 接口",
    );
    fireEvent.change(await screen.findByLabelText("接口地址"), { target: { value: "api.example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
    expect(await screen.findByText("接口地址必须以 http:// 或 https:// 开头")).toBeInTheDocument();
  });
});

describe("settings › API 与 MCP", () => {
  const NO_TOKENS = { enforced: true, scopes: ["read", "control", "cdp"], tokens: [] };
  const AUDIT = [{ id: "a1", ts: "2026-10-26T01:00:00+00:00", client_name: "codex", client_version: null, tool: "open_browser", args_summary: {}, ok: false, reason: "profile_leased", duration_ms: 12 }];
  let mode: string;

  function agentRoutes(extra: MockRoute[] = [], tokens: unknown = NO_TOKENS, audit: unknown = []): MockRoute[] {
    return [
      ...extra,
      { path: "/api/settings/mcp", respond: () => ({ mode }) },
      { method: "PUT", path: "/api/settings/mcp", respond: (body: { mode: string }) => ((mode = body.mode), { mode }) },
      { path: "/api/agent/tokens", respond: tokens },
      { path: "/api/mcp/audit?limit=30", respond: audit },
    ];
  }

  beforeEach(() => {
    mode = "automation";
  });

  it("shows the current mode and saves a change", async () => {
    const { fetchMock } = await open("/settings/agent", agentRoutes(), "AI agent 权限");
    expect(await screen.findByRole("radio", { name: "全部开放（默认）" })).toBeChecked();
    fireEvent.click(screen.getByRole("radio", { name: "可启停" }));
    expect(await screen.findByText("AI agent 权限已保存")).toBeInTheDocument();
    expect(screen.getByText(/MCP 客户端需要重启/)).toBeInTheDocument();
    expect(bodies(fetchMock, "PUT", "/api/settings/mcp")).toEqual([{ mode: "full" }]);
    expect(screen.getByRole("radio", { name: "可启停" })).toBeChecked();
    await expectNoAxeViolations(document.body);
  });

  it("goes back to everything open in one click, with no confirmation or warning", async () => {
    mode = "read-only";
    const { fetchMock } = await open("/settings/agent", agentRoutes(), "AI agent 权限");
    fireEvent.click(await screen.findByRole("radio", { name: "全部开放（默认）" }));
    expect(await screen.findByText("AI agent 权限已保存")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(bodies(fetchMock, "PUT", "/api/settings/mcp")).toEqual([{ mode: "automation" }]);
    expect(screen.queryByText(/当前允许 AI 操作页面/)).not.toBeInTheDocument();
  });

  it("shows why saving the mode failed", async () => {
    await open("/settings/agent", agentRoutes([{ method: "PUT", path: "/api/settings/mcp", status: 500, respond: { detail: "写不进去" } }]), "AI agent 权限");
    fireEvent.click(await screen.findByRole("radio", { name: "关闭" }));
    expect(await screen.findByText("写不进去")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "全部开放（默认）" })).toBeChecked();
  });

  it("gives a copyable command per client, filled with this Manager's address", async () => {
    await open("/settings/agent", agentRoutes(), "连接 AI 工具");
    const origin = window.location.origin;
    const claude = screen.getByLabelText("Claude Code配置");
    expect(claude).toHaveTextContent(`claude mcp add --transport http cloakbrowser-manager ${origin}/api/agent/mcp`);
    expect(claude).toHaveTextContent("Authorization: Bearer <你的 AUTH_TOKEN>");
    expect(screen.getByRole("button", { name: "复制Claude Code配置" })).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Codex" }), { button: 0 });
    expect(screen.getByLabelText("Codex配置")).toHaveTextContent(`url = "${origin}/api/agent/mcp"`);
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Cursor / 通用 JSON" }), { button: 0 });
    expect(screen.getByLabelText("Cursor / 通用 JSON配置")).toHaveTextContent('"mcpServers"');
    fireEvent.mouseDown(screen.getByRole("tab", { name: "命令行 / REST" }), { button: 0 });
    expect(screen.getByLabelText("命令行 / REST配置")).toHaveTextContent(`${origin}/api/agent/tools?format=openai`);
    expect(screen.getByLabelText("技能包安装命令")).toHaveTextContent("npx skills add https://github.com/NorwayXZ/CloakBrowser-Manager --skill cloakbrowser-manager");
    expect(screen.getByRole("button", { name: "复制HTTP MCP 地址" })).toBeInTheDocument();
    await expectNoAxeViolations(document.body);
  });

  it("leaves the token out of the commands when the Manager has no login protection", async () => {
    await open("/settings/agent", agentRoutes([], { ...NO_TOKENS, enforced: false }), "连接 AI 工具");
    const claude = screen.getByLabelText("Claude Code配置");
    expect(claude).not.toHaveTextContent("Authorization");
    expect(screen.queryByText(/AUTH_TOKEN/)).not.toBeInTheDocument();
  });

  it("has no agent-token section: nothing to issue, the commands need no token", async () => {
    await open("/settings/agent", agentRoutes([], { ...NO_TOKENS, enforced: false }), "连接 AI 工具");
    expect(screen.queryByRole("button", { name: "签发 token" })).not.toBeInTheDocument();
    expect(screen.queryByText("Agent token")).not.toBeInTheDocument();
    expect(screen.queryByText(/token 不会被检查/)).not.toBeInTheDocument();
  });

  it("tells the user to fill in AUTH_TOKEN when the Manager has login protection", async () => {
    await open("/settings/agent", agentRoutes(), "连接 AI 工具");
    expect(await screen.findByText(/换成你启动时设的 AUTH_TOKEN/)).toBeInTheDocument();
  });

  it("shows recent agent calls, failures with their reason", async () => {
    await open("/settings/agent", agentRoutes([], NO_TOKENS, AUDIT), "最近的 agent 操作");
    const table = await screen.findByRole("table", { name: "agent 操作记录" });
    expect(within(table).getByText("open_browser")).toBeInTheDocument();
    expect(within(table).getByText("profile_leased")).toBeInTheDocument();
    expect(within(table).getByText("codex")).toBeInTheDocument();
    expect(within(table).getByText("12 ms")).toBeInTheDocument();
    await expectNoAxeViolations(document.body);
  });

  it("says when there are no agent calls yet, and reloads on demand", async () => {
    const { fetchMock } = await open("/settings/agent", agentRoutes(), "最近的 agent 操作");
    expect(await screen.findByText("还没有 agent 调用记录。")).toBeInTheDocument();
    const before = fetchMock.mock.calls.filter(([u]) => String(u).startsWith("/api/mcp/audit")).length;
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    await waitFor(() => expect(fetchMock.mock.calls.filter(([u]) => String(u).startsWith("/api/mcp/audit")).length).toBe(before + 1));
  });

  it("shows why the mode could not be read", async () => {
    await open("/settings/agent", agentRoutes([{ path: "/api/settings/mcp", status: 500, respond: { detail: "读不到" } }]), "AI agent 权限");
    expect(await screen.findByText("AI 接入设置没有读出来")).toBeInTheDocument();
    expect(screen.getByText("读不到")).toBeInTheDocument();
  });
});

describe("settings › 保险库", () => {
  const ENTRY = { id: "abc123def4567890", profile_id: "p1", site: "acme.example", username: "kcarter61", email: "nina.shaw42@mail.example.com", status: "verified", notes: null, created_at: "2026-10-26T01:00:00+00:00", updated_at: "2026-10-26T01:05:00+00:00" };
  const NO_TOKENS = { enforced: true, scopes: ["read", "control", "cdp"], tokens: [] };

  function vaultRoutes(extra: MockRoute[] = [], opts: { entries?: unknown[]; tokens?: unknown } = {}): MockRoute[] {
    return [
      ...extra,
      { path: "/api/vault", respond: { entries: opts.entries ?? [] } },
      { path: "/api/agent/tokens", respond: opts.tokens ?? NO_TOKENS },
      { path: "/api/profiles", respond: [{ id: "p1", name: "店铺 A" }] },
    ];
  }

  it("lists entries with the environment name, status and no password", async () => {
    await open("/settings/vault", vaultRoutes([], { entries: [ENTRY] }), "保险库");
    const table = await screen.findByRole("table", { name: "保险库" });
    expect(within(table).getByText("acme.example")).toBeInTheDocument();
    expect(within(table).getByText("kcarter61")).toBeInTheDocument();
    expect(within(table).getByText("店铺 A")).toBeInTheDocument();
    expect(within(table).getByText("已验证")).toBeInTheDocument();
    expect(screen.queryByText(/Sup3r/)).not.toBeInTheDocument();
    await expectNoAxeViolations(document.body);
  });

  it("marks an entry whose environment was deleted", async () => {
    await open("/settings/vault", vaultRoutes([], { entries: [{ ...ENTRY, profile_id: "gone" }] }), "保险库");
    expect(await screen.findByText("（已删除）")).toBeInTheDocument();
  });

  it("says so when nothing was registered yet", async () => {
    await open("/settings/vault", vaultRoutes(), "保险库");
    expect(await screen.findByText(/还没有记录/)).toBeInTheDocument();
  });

  it("reveals a password only on request, then hides it again", async () => {
    const { fetchMock } = await open(
      "/settings/vault",
      vaultRoutes([{ method: "POST", path: "/api/vault/abc123def4567890/reveal", respond: { ok: true, password: "Sup3r-secret-pw!", username: "kcarter61", email: ENTRY.email } }], { entries: [ENTRY] }),
      "保险库",
    );
    fireEvent.click(await screen.findByRole("button", { name: "查看 acme.example 的密码" }));
    expect(await screen.findByText("Sup3r-secret-pw!")).toBeInTheDocument();
    expect(bodies(fetchMock, "POST", "/api/vault/abc123def4567890/reveal")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "隐藏" }));
    expect(screen.queryByText("Sup3r-secret-pw!")).not.toBeInTheDocument();
  });

  it("deletes an entry only after confirmation", async () => {
    let entries: unknown[] = [ENTRY];
    const { fetchMock } = await open(
      "/settings/vault",
      vaultRoutes([{ method: "DELETE", path: "/api/vault/abc123def4567890", respond: () => ((entries = []), { ok: true }) }, { path: "/api/vault", respond: () => ({ entries }) }]),
      "保险库",
    );
    fireEvent.click(await screen.findByRole("button", { name: "删除 acme.example 的记录" }));
    await cancelDialog();
    expect(bodies(fetchMock, "DELETE", "/api/vault/abc123def4567890")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "删除 acme.example 的记录" }));
    await confirmWith("删除");
    expect(await screen.findByText(/还没有记录/)).toBeInTheDocument();
  });

  it("warns when anyone on this computer could read the passwords", async () => {
    await open("/settings/vault", vaultRoutes([], { entries: [ENTRY], tokens: { ...NO_TOKENS, enforced: false } }), "保险库");
    expect(await screen.findByText("没有设置管理员密码")).toBeInTheDocument();
  });

  it("shows why the vault could not be read", async () => {
    await open("/settings/vault", vaultRoutes([{ path: "/api/vault", status: 500, respond: { detail: "读不出来" } }]), "保险库");
    expect(await screen.findByText("读不出来")).toBeInTheDocument();
  });
});

describe("settings › automation", () => {
  it("loads the current window and saves edits", async () => {
    const { fetchMock } = await open(
      "/settings/automation",
      [
        { path: "/api/automation/hours", respond: { hours: "09-18", open_now: true } },
        { method: "PUT", path: "/api/automation/hours", respond: (body: { hours: string | null }) => ({ hours: body.hours, open_now: false }) },
      ],
      "自动化时段",
    );
    const input = await screen.findByLabelText("允许的时段");
    expect(input).toHaveValue("09-18");
    expect(screen.getByText(/现在在时段（09-18）内/)).toBeInTheDocument();
    fireEvent.change(input, { target: { value: "23-07" } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    expect(await screen.findByText("自动化时段已设为 23-07")).toBeInTheDocument();
    expect(bodies(fetchMock, "PUT", "/api/automation/hours")).toEqual([{ hours: "23-07" }]);
    expect(await screen.findByText(/现在不在时段（23-07）内/)).toBeInTheDocument();
    await expectNoAxeViolations(document.body);
  });

  it("saves an empty value as no restriction", async () => {
    const { fetchMock } = await open(
      "/settings/automation",
      [
        { path: "/api/automation/hours", respond: { hours: "09-18", open_now: true } },
        { method: "PUT", path: "/api/automation/hours", respond: { hours: null, open_now: true } },
      ],
      "自动化时段",
    );
    fireEvent.change(await screen.findByLabelText("允许的时段"), { target: { value: "  " } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    expect(await screen.findByText("已取消自动化时段限制")).toBeInTheDocument();
    expect(bodies(fetchMock, "PUT", "/api/automation/hours")).toEqual([{ hours: null }]);
    expect(screen.getByText(/现在不限制时段/)).toBeInTheDocument();
  });

  it("keeps the input and shows the reason when the backend rejects it", async () => {
    await open(
      "/settings/automation",
      [
        { path: "/api/automation/hours", respond: { hours: null, open_now: true } },
        { method: "PUT", path: "/api/automation/hours", status: 400, respond: { detail: "时段格式应为 HH-HH，例如 09-18" } },
      ],
      "自动化时段",
    );
    const input = await screen.findByLabelText("允许的时段");
    fireEvent.change(input, { target: { value: "9点到6点" } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    expect(await screen.findByText("时段格式应为 HH-HH，例如 09-18")).toBeInTheDocument();
    expect(input).toHaveValue("9点到6点");
  });

  it("warns on the checks page when now is outside the window, and not inside it", async () => {
    for (const [hours, outside] of [["09-18", true], ["00-24", false]] as const) {
      mockFetch(
        routes([
          { path: "/api/automation/hours", respond: { hours, open_now: !outside } },
          { path: "/api/site-checks/sites", respond: [] },
          { path: "/api/site-checks/current", respond: { phase: "idle" } },
          { path: "/api/site-checks", respond: [] },
          { path: "/api/evolution/status", respond: { busy: false, pending_proposals: 0 } },
        ]),
      );
      const { unmount } = renderApp("/settings/checks");
      await screen.findByRole("heading", { name: "检测" });
      if (outside) expect(await screen.findByText(/当前不在自动化时段（09-18）内/)).toBeInTheDocument();
      else {
        await screen.findByText("检测一个环境");
        expect(screen.queryByText(/当前不在自动化时段/)).not.toBeInTheDocument();
      }
      unmount();
    }
  });
});

describe("settings › account", () => {
  const AUTH = { auth_required: true, authenticated: true, username: "boss" };

  it("explains how to turn sign-in on when it is off", async () => {
    await open("/settings/account", [], "账号与安全");
    expect(screen.getByText("没有开启登录保护")).toBeInTheDocument();
    expect(screen.getByText(/ADMIN_PASSWORD/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "退出登录" })).not.toBeInTheDocument();
  });

  it("checks that the new password is typed twice the same", async () => {
    const { fetchMock } = await open("/settings/account", [{ path: "/api/auth/status", respond: AUTH }], "管理员账号");
    expect(screen.getByLabelText("用户名")).toHaveValue("boss");
    fireEvent.change(screen.getByLabelText(/当前密码/), { target: { value: "old-password" } });
    fireEvent.change(screen.getByLabelText("新密码"), { target: { value: "short" } });
    expect(screen.getByText("新密码至少 8 个字符")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("新密码"), { target: { value: "new-password-1" } });
    fireEvent.change(screen.getByLabelText("确认新密码"), { target: { value: "new-password-2" } });
    expect(screen.getByText("两次输入的新密码不一致")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "保存" })).toBeDisabled();
    expect(bodies(fetchMock, "PUT", "/api/auth/account")).toHaveLength(0);
  });

  it("saves a new name and password, then clears the password fields", async () => {
    const { fetchMock } = await open(
      "/settings/account",
      [
        { path: "/api/auth/status", respond: AUTH },
        { method: "PUT", path: "/api/auth/account", respond: { ok: true, username: "chief" } },
      ],
      "管理员账号",
    );
    fireEvent.change(screen.getByLabelText("用户名"), { target: { value: "chief" } });
    fireEvent.change(screen.getByLabelText(/当前密码/), { target: { value: "old-password" } });
    fireEvent.change(screen.getByLabelText("新密码"), { target: { value: "new-password" } });
    fireEvent.change(screen.getByLabelText("确认新密码"), { target: { value: "new-password" } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    expect(await screen.findByText("用户名和密码已保存")).toBeInTheDocument();
    expect(bodies(fetchMock, "PUT", "/api/auth/account")).toEqual([{ current_password: "old-password", username: "chief", new_password: "new-password" }]);
    expect(screen.getByLabelText(/当前密码/)).toHaveValue("");
    expect(screen.getByLabelText("新密码")).toHaveValue("");
    await expectNoAxeViolations(document.body);
  });

  it("shows a wrong current password", async () => {
    await open(
      "/settings/account",
      [
        { path: "/api/auth/status", respond: AUTH },
        { method: "PUT", path: "/api/auth/account", status: 403, respond: { detail: "当前密码错误" } },
      ],
      "管理员账号",
    );
    fireEvent.change(screen.getByLabelText(/当前密码/), { target: { value: "nope" } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    expect(await screen.findByText("当前密码错误")).toBeInTheDocument();
  });

  it("signs out to the login page", async () => {
    let signedIn = true;
    const { fetchMock } = await open(
      "/settings/account",
      [
        { path: "/api/auth/status", respond: () => ({ ...AUTH, authenticated: signedIn }) },
        { method: "POST", path: "/api/auth/logout", respond: () => ((signedIn = false), { ok: true }) },
      ],
      "退出登录",
    );
    fireEvent.click(screen.getByRole("button", { name: "退出登录" }));
    expect(await screen.findByRole("heading", { name: "CloakBrowser Manager" })).toBeInTheDocument();
    expect(screen.getByLabelText("用户名")).toHaveValue("boss");
    expect(screen.queryByRole("navigation", { name: "页面" })).not.toBeInTheDocument();
    expect(bodies(fetchMock, "POST", "/api/auth/logout")).toHaveLength(1);
  });

  it("still signs out on this device when the Manager cannot be reached", async () => {
    await open("/settings/account", [{ path: "/api/auth/status", respond: AUTH }, { method: "POST", path: "/api/auth/logout", status: 500, respond: { detail: "boom" } }], "退出登录");
    fireEvent.click(screen.getByRole("button", { name: "退出登录" }));
    expect(await screen.findByRole("button", { name: "登录" })).toBeInTheDocument();
  });
});

describe("login", () => {
  it("rejects a wrong password, then signs in and shows the panel", async () => {
    let signedIn = false;
    const fetchMock = mockFetch(
      routes([
        { path: "/api/auth/status", respond: () => ({ auth_required: true, authenticated: signedIn, username: "admin" }) },
        {
          method: "POST",
          path: "/api/auth/login",
          respond: () => ((signedIn = true), { ok: true, username: "admin" }),
        },
      ]),
    );
    // The mock router cannot vary the status per call; answer the wrong password by hand.
    const real = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (input, init) => {
      if (String(input) === "/api/auth/login" && typeof init?.body === "string" && JSON.parse(init.body).password !== "right-password") {
        return new Response(JSON.stringify({ detail: "用户名或密码错误" }), { status: 401 });
      }
      return real(input, init);
    });
    renderApp("/profiles", undefined, { auth: true });
    const password = await screen.findByLabelText("密码");
    await expectNoAxeViolations(document.body);
    fireEvent.change(password, { target: { value: "wrong" } });
    fireEvent.click(screen.getByRole("button", { name: "登录" }));
    expect(await screen.findByText("用户名或密码错误")).toBeInTheDocument();
    expect(password).toHaveValue("");

    fireEvent.change(password, { target: { value: "right-password" } });
    fireEvent.click(screen.getByRole("button", { name: "登录" }));
    expect(await screen.findByRole("navigation", { name: "页面" })).toBeInTheDocument();
  });

  it("goes back to the login page when a request answers 401", async () => {
    let signedIn = true;
    mockFetch(
      routes([
        { path: "/api/auth/status", respond: () => ({ auth_required: true, authenticated: signedIn, username: "admin" }) },
        { path: "/api/settings/llm", status: 401, respond: () => ((signedIn = false), { detail: "Unauthorized" }) },
      ]),
    );
    renderApp("/settings/ai", undefined, { auth: true });
    expect(await screen.findByRole("button", { name: "登录" })).toBeInTheDocument();
  });
});

describe("settings › interface switch", () => {
  it("stores the choice of the old panel, then opens it", async () => {
    const assign = vi.spyOn(page, "assign").mockImplementation(() => undefined);
    const { fetchMock } = await open(
      "/settings/about",
      [{ path: "/api/settings/ui", respond: { theme: "dark", sidebar_collapsed: true, interface: "new" } }],
      "界面版本",
    );
    fireEvent.click(await screen.findByRole("button", { name: "切换回旧版界面" }));
    await cancelDialog();
    expect(assign).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "切换回旧版界面" }));
    await confirmWith("切换");
    await waitFor(() => expect(assign).toHaveBeenCalledWith("/legacy/"));
    // The theme and sidebar choices travel with it, so nothing else is reset.
    expect(bodies(fetchMock, "PUT", "/api/settings/ui")).toEqual([{ theme: "dark", sidebar_collapsed: true, interface: "legacy" }]);
  });

  it("stays in the new panel and says so when the choice cannot be stored", async () => {
    const assign = vi.spyOn(page, "assign").mockImplementation(() => undefined);
    await open(
      "/settings/about",
      [
        { path: "/api/settings/ui", respond: { theme: "system", sidebar_collapsed: false, interface: "new" } },
        { method: "PUT", path: "/api/settings/ui", status: 500, respond: { detail: "数据库被锁定" } },
      ],
      "界面版本",
    );
    fireEvent.click(await screen.findByRole("button", { name: "切换回旧版界面" }));
    await confirmWith("切换");
    expect(await screen.findByText("界面偏好没有保存")).toBeInTheDocument();
    expect(assign).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "切换回旧版界面" })).toBeEnabled();
  });

  it("keeps the saved choice of panel when only the theme changes", async () => {
    const { fetchMock } = await open(
      "/settings",
      [{ path: "/api/settings/ui", respond: { theme: "system", sidebar_collapsed: false, interface: "legacy" } }],
    );
    fireEvent.keyDown(await screen.findByRole("button", { name: /^外观：/ }), { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitemradio", { name: "深色" }));
    await waitFor(() => expect(bodies(fetchMock, "PUT", "/api/settings/ui")).toHaveLength(1));
    expect(bodies(fetchMock, "PUT", "/api/settings/ui")[0]).toEqual({ theme: "dark", sidebar_collapsed: false, interface: "legacy" });
  });
});

describe("settings › about and update", () => {
  const PACKAGED_CHECK = {
    ok: true,
    updated: false,
    before: "0.7.2",
    after: "0.8.0",
    branch: null,
    restart_required: false,
    message: "发现新版本 0.8.0（当前 0.7.2）。点击下方链接下载，打开后把新 App 拖到「应用程序」覆盖旧版即可；设备型号、Cookie 等数据不受影响。",
    log: [],
    download_url: "https://example.com/CloakBrowser-Manager-0.8.0.dmg",
  };
  const BROWSER = { ok: true, updated: false, wrapper_version: "0.6.2", current_version: "154.0.8037.57.1", available_version: "154.0.8037.57.1", installed_version: "154.0.8037.57.1", platform: "darwin-arm64", binary_verified: true, restart_required: false, message: "内核已是最新" };

  it("shows the versions", async () => {
    await open("/settings/about", [], "关于");
    expect(await screen.findByText("v0.7.2")).toBeInTheDocument();
    expect(screen.getAllByText("145.0.7632.159.1").length).toBeGreaterThan(0);
    expect(screen.getByText("macOS")).toBeInTheDocument();
    expect(screen.getByText("还没有检查过。")).toBeInTheDocument();
    await expectNoAxeViolations(document.body);
  });

  it("finds a new version, says it needs installing, and offers a one-click update with browsers closed", async () => {
    running = 1;
    const { fetchMock } = await open(
      "/settings/about",
      [
        { path: "/api/app/update", respond: updateState() },
        { method: "POST", path: "/api/update", respond: PACKAGED_CHECK },
        { method: "POST", path: "/api/browser/update", respond: BROWSER },
      ],
      "更新",
    );
    fireEvent.click(await screen.findByRole("button", { name: "检查更新" }));
    await confirmWith("继续");
    expect(await screen.findByText("发现新版本 0.8.0，需要下载安装")).toBeInTheDocument();
    expect(screen.queryByText(/已更新/)).not.toBeInTheDocument();
    expect(screen.getByText("内核：已验证")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "手动下载安装包" })).toHaveAttribute("href", PACKAGED_CHECK.download_url);
    expect(bodies(fetchMock, "POST", "/api/update")).toHaveLength(1);
    expect(bodies(fetchMock, "POST", "/api/browser/update")).toHaveLength(1);

    const button = await screen.findByRole("button", { name: "立即更新" });
    expect(button).toBeDisabled();
    expect(screen.getAllByText("请先关闭所有浏览器").length).toBeGreaterThan(0);
    // The toolbar mentions the new version on every page.
    expect(screen.getByRole("link", { name: "新版本 0.8.0" })).toHaveAttribute("href", "/settings/about");
  });

  it("does not offer the one-click update where it is unsupported", async () => {
    running = 0;
    await open(
      "/settings/about",
      [
        { path: "/api/app/update", respond: updateState({ supported: false }) },
        { method: "POST", path: "/api/update", respond: PACKAGED_CHECK },
        { method: "POST", path: "/api/browser/update", respond: BROWSER },
      ],
      "更新",
    );
    fireEvent.click(await screen.findByRole("button", { name: "检查更新" }));
    expect(await screen.findByText("发现新版本 0.8.0，需要下载安装")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "立即更新" })).not.toBeInTheDocument();
  });

  it("starts after confirmation and shows download progress", async () => {
    let state = updateState();
    const { fetchMock } = await open(
      "/settings/about",
      [
        { path: "/api/app/update", respond: () => state },
        { method: "POST", path: "/api/app/update", respond: () => ((state = updateState({ phase: "downloading", label: "正在下载新版本", target: "0.8.0", done: 50, total: 100 })), updateState({ phase: "checking", label: "正在检查新版本" })) },
        { method: "POST", path: "/api/update", respond: PACKAGED_CHECK },
        { method: "POST", path: "/api/browser/update", respond: BROWSER },
      ],
      "更新",
    );
    fireEvent.click(await screen.findByRole("button", { name: "检查更新" }));
    fireEvent.click(await screen.findByRole("button", { name: "立即更新" }));
    await cancelDialog();
    expect(bodies(fetchMock, "POST", "/api/app/update")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "立即更新" }));
    await confirmWith("开始更新");
    expect(await screen.findByText("正在下载新版本（0.8.0） 50%", {}, { timeout: 5000 })).toBeInTheDocument();
    expect(screen.getByRole("progressbar", { name: "更新进度" })).toHaveAttribute("aria-valuenow", "50");
    expect(bodies(fetchMock, "POST", "/api/app/update")).toHaveLength(1);
  });

  it("reloads once the new version answers", async () => {
    const reload = vi.spyOn(page, "reload").mockImplementation(() => undefined);
    let version = "0.7.2";
    mockFetch(
      shellRoutes([
        { path: "/api/app/update", respond: updateState({ phase: "restarting", label: "正在安装，应用会自动重启", target: "0.8.0" }) },
        { path: "/api/status", respond: () => ({ ...STATUS, running_count: 0, app_version: version }) },
      ]),
    );
    renderApp("/settings/about");
    expect(await screen.findByText(/新版本启动后这个页面会自动刷新/)).toBeInTheDocument();
    expect(reload).not.toHaveBeenCalled();
    version = "0.8.0";
    await waitFor(() => expect(reload).toHaveBeenCalledOnce(), { timeout: 5000 });
  });

  it("says the restart looks stuck after 3 minutes without the new version", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const reload = vi.spyOn(page, "reload").mockImplementation(() => undefined);
    mockFetch(shellRoutes([{ path: "/api/app/update", respond: updateState({ phase: "restarting", label: "正在安装，应用会自动重启", target: "0.8.0" }) }]));
    renderApp("/settings/about");
    expect(await screen.findByText(/新版本启动后这个页面会自动刷新/)).toBeInTheDocument();
    await vi.advanceTimersByTimeAsync(181_000);
    expect(await screen.findByText(/等了 3 分钟还没看到新版本/)).toBeInTheDocument();
    expect(reload).not.toHaveBeenCalled();
    vi.useRealTimers();
  });

  it("reports the previous update's outcome and can dismiss it", async () => {
    let result: AppUpdateState["last_result"] = {
      ok: false,
      from: "0.7.2",
      to: "0.8.0",
      running: "0.7.2",
      reason: "cannot move the current app aside (macOS App Management?)",
      finished_at: "2026-10-18T10:00:00+08:00",
    };
    const { fetchMock } = await open(
      "/settings/about",
      [
        { path: "/api/app/update", respond: () => updateState({ last_result: result }) },
        { method: "DELETE", path: "/api/app/update/result", respond: () => ((result = null), { ok: true }) },
      ],
      "更新",
    );
    expect(await screen.findByText("更新到 0.8.0 没有成功，仍在使用 0.7.2")).toBeInTheDocument();
    expect(screen.getByText(/App Management/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "更新没有成功" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "关闭更新结果" }));
    await waitFor(() => expect(screen.queryByText(/没有成功/)).not.toBeInTheDocument());
    expect(bodies(fetchMock, "DELETE", "/api/app/update/result")).toHaveLength(1);
  });

  it("shows why an update could not start", async () => {
    await open(
      "/settings/about",
      [
        { path: "/api/app/update", respond: updateState() },
        { method: "POST", path: "/api/app/update", status: 409, respond: { detail: "一键更新前请先关闭所有浏览器" } },
        { method: "POST", path: "/api/update", respond: PACKAGED_CHECK },
        { method: "POST", path: "/api/browser/update", respond: BROWSER },
      ],
      "更新",
    );
    fireEvent.click(await screen.findByRole("button", { name: "检查更新" }));
    fireEvent.click(await screen.findByRole("button", { name: "立即更新" }));
    await confirmWith("开始更新");
    expect(await screen.findByText(/一键更新前请先关闭所有浏览器/)).toBeInTheDocument();
    expect(screen.getByText("更新没有完成")).toBeInTheDocument();
  });

  it("on a Git install says new code was pulled and a restart is needed, not that it is upgraded", async () => {
    mockFetch(
      shellRoutes([
        { path: "/api/status", respond: { ...STATUS, running_count: 0, app_version: null } },
        { path: "/api/app/update", respond: updateState({ supported: false, current_version: null }) },
        { method: "POST", path: "/api/update", respond: { ok: true, updated: true, before: "abc1234", after: "def5678", branch: "main", restart_required: true, message: "已拉取 main：abc1234 → def5678，并重建了面板。", log: [] } },
        { method: "POST", path: "/api/browser/update", respond: BROWSER },
      ]),
    );
    renderApp("/settings/about");
    expect(await screen.findByText("源码版（Git 安装）")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "拉取更新" }));
    expect(await screen.findByText("已拉取更新，需要重启才生效")).toBeInTheDocument();
    expect(screen.getByText(/已拉取 main/)).toBeInTheDocument();
    expect(screen.getByText(/请关闭当前终端里的 Manager/)).toBeInTheDocument();
  });

  it("shows why the check failed", async () => {
    await open("/settings/about", [{ method: "POST", path: "/api/update", status: 409, respond: { detail: "当前目录有未提交的修改，没有拉取。" } }], "更新");
    fireEvent.click(await screen.findByRole("button", { name: "检查更新" }));
    expect(await screen.findByText("当前目录有未提交的修改，没有拉取。")).toBeInTheDocument();
    expect(screen.getByText("检查更新失败")).toBeInTheDocument();
  });

  it("adapts update, tray, kernel seat-free, backup Explorer hint, and PowerShell MCP snippets cleanly on a Windows host", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mockFetch(
      shellRoutes([
        { path: "/api/status", respond: { ...STATUS, host_os: "windows", running_count: 0, app_version: "0.10.52" } },
        { path: "/api/app/update", respond: updateState({ phase: "restarting", label: "正在安装，应用会自动重启", target: "0.10.53" }) },
      ]),
    );
    const first = renderApp("/settings/about");
    expect(await screen.findByText("Windows")).toBeInTheDocument();
    await vi.advanceTimersByTimeAsync(181_000);
    expect(await screen.findByText(/请从系统托盘确认应用是否在运行/)).toBeInTheDocument();
    expect(screen.queryByText(/菜单栏/)).not.toBeInTheDocument();
    vi.useRealTimers();
    await expectNoAxeViolations(first.container);
    first.unmount();

    mockFetch(
      shellRoutes([
        { path: "/api/status", respond: { ...STATUS, host_os: "windows", running_count: 0, app_version: "0.10.52" } },
        {
          path: "/api/kernel",
          respond: overview({
            platform: "windows-x64",
            cache_dir: "C:\\Users\\me\\AppData\\Local\\cloakbrowser",
          }),
        },
        { path: "/api/backups", respond: { backups: [], location: "C:\\Users\\me\\AppData\\Local\\CloakBrowser Manager\\backups" } },
        { path: "/api/backups/auto", respond: { enabled: false, interval_days: 7, keep: 4, copy_dir: null, default_copy_dir: "C:\\Backups", last_at: null, next_due_at: null, last_error: null, last_copy: null, waiting_for_browsers: false } },
        { path: "/api/profiles", respond: [] },
        { path: "/api/profiles/trash", respond: [] },
        { path: "/api/settings/mcp", respond: { mode: "automation" } },
        { path: "/api/agent/tokens", respond: { enforced: true, scopes: ["read"], tokens: [] } },
        { path: "/api/mcp/audit", respond: [] },
      ]),
    );

    const kernelView = renderApp("/settings/kernel");
    expect(await screen.findByText("windows-x64")).toBeInTheDocument();
    expect(screen.getByText("不占名额")).toBeInTheDocument();
    await expectNoAxeViolations(kernelView.container);
    kernelView.unmount();

    const dataView = renderApp("/settings/data");
    const revealBtn = await screen.findByRole("button", { name: "打开备份文件夹" });
    expect(revealBtn.getAttribute("title")).toContain("在资源管理器中打开");
    expect(revealBtn.getAttribute("title")).not.toContain("访达");
    await expectNoAxeViolations(dataView.container);
    dataView.unmount();

    const agentView = renderApp("/settings/agent");
    fireEvent.mouseDown(await screen.findByRole("tab", { name: "Codex" }), { button: 0 });
    expect(screen.getByLabelText("Codex配置")).toHaveTextContent('$env:CLOAK_AUTH_TOKEN="<你的 AUTH_TOKEN>"');
    fireEvent.mouseDown(screen.getByRole("tab", { name: "命令行 / REST" }), { button: 0 });
    expect(screen.getByLabelText("命令行 / REST配置")).toHaveTextContent("curl.exe -s");
    expect(screen.getByLabelText("命令行 / REST配置")).not.toHaveTextContent("./bin/cloak");
    await expectNoAxeViolations(agentView.container);
  });

  it("displays Intel x86_64 arch, manual DMG arch label, and handles missing arch asset without saying 已是最新", async () => {
    mockFetch(
      shellRoutes([
        { path: "/api/status", respond: { ...STATUS, running_count: 0, host_os: "macos", host_arch: "x86_64", rosetta: false } },
        { path: "/api/app/update", respond: updateState({ supported: true }) },
        {
          method: "POST",
          path: "/api/update",
          respond: {
            ok: true,
            updated: false,
            before: "0.7.2",
            after: "0.8.0",
            branch: null,
            restart_required: false,
            message: "发现新版本 0.8.0，但当前发布中未找到 x86_64.dmg。",
            log: [],
            download_url: "https://github.com/NorwayXZ/CloakBrowser-Manager/releases/tag/v0.8.0",
            asset_keyword: "x86_64.dmg",
            asset_matched: false,
          },
        },
        { method: "POST", path: "/api/browser/update", respond: { ...BROWSER, platform: "darwin-x64" } },
      ]),
    );
    renderApp("/settings/about");
    expect(await screen.findByText("macOS (Intel x86_64)")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "检查更新" }));
    expect(await screen.findByText("发现新版本 0.8.0，当前架构暂无对应安装包")).toBeInTheDocument();
    expect(screen.getByText("当前架构暂无对应安装包，请前往发布页查看。")).toBeInTheDocument();
    expect(screen.queryByText("已是最新")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "立即更新" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "前往发布页查看" })).toHaveAttribute(
      "href",
      "https://github.com/NorwayXZ/CloakBrowser-Manager/releases/tag/v0.8.0",
    );
  });

  it("shows Rosetta 2 warning on Apple Silicon running x86_64 and labels arch-matched DMG download", async () => {
    mockFetch(
      shellRoutes([
        { path: "/api/status", respond: { ...STATUS, running_count: 0, host_os: "macos", host_arch: "arm64", rosetta: true } },
        { path: "/api/app/update", respond: updateState({ supported: true }) },
        {
          method: "POST",
          path: "/api/update",
          respond: {
            ...PACKAGED_CHECK,
            download_url: "https://example.com/CloakBrowser-Manager-0.8.0-arm64.dmg",
            asset_keyword: "arm64.dmg",
            asset_matched: true,
          },
        },
        { method: "POST", path: "/api/browser/update", respond: BROWSER },
      ]),
    );
    renderApp("/settings/about");
    expect(await screen.findByText("macOS (Apple Silicon arm64)")).toBeInTheDocument();
    expect(screen.getByText("当前正通过 Rosetta 2 运行 Intel 版本")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "检查更新" }));
    expect(await screen.findByRole("link", { name: "手动下载安装包（Apple Silicon arm64）" })).toHaveAttribute(
      "href",
      "https://example.com/CloakBrowser-Manager-0.8.0-arm64.dmg",
    );
  });

  it("formats darwin-x64 cleanly in KernelSection", async () => {
    await open("/settings/kernel", [{ path: "/api/kernel", respond: overview({ platform: "darwin-x64" }) }], "浏览器内核");
    expect(await screen.findByText("macOS Intel (darwin-x64)")).toBeInTheDocument();
  });

  it("shows one-click upgrade banner for outdated Pro kernels and unlocks deletion after migration", async () => {
    const before = overview({
      version: "159.0.8154.58.1",
      license: { tier: "free", plan: "free", can_pin: false, key_stored: true, expires: null, key_source: "file" },
      installed_kernels: [
        { name: "chromium-159.0.8154.58.1-pro", version: "159.0.8154.58.1", pro: true, size_bytes: 400 * MB, in_use: true, profiles_count: 11 },
        { name: "chromium-158.0.8127.36.1-pro", version: "158.0.8127.36.1", pro: true, size_bytes: 390 * MB, in_use: true, profiles_count: 32 },
        { name: "chromium-145.0.7632.109.2", version: "145.0.7632.109.2", pro: false, size_bytes: 350 * MB, in_use: true, profiles_count: 2 },
      ],
    });
    const after = overview({
      version: "159.0.8154.58.1",
      license: { tier: "free", plan: "free", can_pin: false, key_stored: true, expires: null, key_source: "file" },
      installed_kernels: [
        { name: "chromium-159.0.8154.58.1-pro", version: "159.0.8154.58.1", pro: true, size_bytes: 400 * MB, in_use: true, profiles_count: 43 },
        { name: "chromium-158.0.8127.36.1-pro", version: "158.0.8127.36.1", pro: true, size_bytes: 390 * MB, in_use: false, profiles_count: 0 },
        { name: "chromium-145.0.7632.109.2", version: "145.0.7632.109.2", pro: false, size_bytes: 350 * MB, in_use: true, profiles_count: 2 },
      ],
    });
    let current = before;
    const { fetchMock } = await open(
      "/settings/kernel",
      [
        { path: "/api/kernel", respond: () => current },
        {
          method: "POST",
          path: "/api/kernel/upgrade-profiles",
          respond: () => {
            current = after;
            return {
              ok: true,
              target_version: "159.0.8154.58.1",
              upgraded_count: 32,
              skipped_running_count: 0,
              message: "已将 32 个旧版 Pro 环境升级到 159.0.8154.58.1（登录态与 Cookie 均已保留）。",
              overview: after,
            };
          },
        },
      ],
      "浏览器内核",
    );

    expect(await screen.findByText("有 32 个环境仍绑定在旧版 Pro 内核")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "迁移内核 158.0.8127.36.1 的环境到 159.0.8154.58.1" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /迁移内核 145\.0\.7632\.109\.2/ })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "一键升级全部旧环境到 159.0.8154.58.1" }));
    await confirmWith("升级到 159.0.8154.58.1");

    expect(await screen.findByText(/已将 32 个旧版 Pro 环境升级到 159\.0\.8154\.58\.1/)).toBeInTheDocument();
    expect(bodies(fetchMock, "POST", "/api/kernel/upgrade-profiles")).toEqual([
      { from_version: null, target_version: "159.0.8154.58.1" },
    ]);
    expect(await screen.findByRole("button", { name: "删除内核 158.0.8127.36.1" })).toBeInTheDocument();
  });
});
