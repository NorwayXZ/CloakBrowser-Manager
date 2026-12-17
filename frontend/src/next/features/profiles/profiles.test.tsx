import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetConnectionForTests } from "../../shared/api/connection";
import { formatShortcut } from "../../shared/lib/hotkeys";
import { expectNoAxeViolations, mockFetch, renderApp, shellRoutes, STATUS, type MockRoute } from "../../test/utils";
import { makeProfile } from "./testing";
import type { Preflight, Profile } from "./types";

vi.mock("@novnc/novnc/core/rfb.js", () => ({
  default: class {
    scaleViewport = false;
    resizeSession = false;
    showDotCursor = false;
    addEventListener() {}
    removeEventListener() {}
    disconnect() {}
    sendKey() {}
  },
}));

const PASS: Preflight = {
  status: "pass",
  browser_engine: "cloakbrowser",
  launch_mode: "manual",
  can_launch: true,
  issues: [],
  capabilities: { external_cdp: false, fingerprint_args: true, proxy_dns_policy: "proxy_host_resolver" },
};

const WARN: Preflight = {
  ...PASS,
  status: "warning",
  issues: [{ severity: "warning", code: "geo", message: "还没有保存的代理 GeoIP 结果；启动时会重新检测。" }],
};

const FAIL: Preflight = {
  ...PASS,
  status: "fail",
  can_launch: false,
  issues: [{ severity: "error", code: "os", message: "当前电脑是 macos，不能启动 windows 设备型号。" }],
};

const AMAZON = makeProfile({ id: "a", name: "Amazon Seller #1", group_name: "美国账号", proxy: "socks5://u:p@203.0.113.24:1080", notes: "主店铺" });
const ETSY = makeProfile({ id: "e", name: "Etsy UK", proxy: "https://192.0.2.55:443", user_agent: "Mozilla/5.0 Special" });
const TEMP = makeProfile({ id: "d1", name: "临时甲", disposable: true });

let profiles: Profile[];

function routes(extra: MockRoute[] = []): MockRoute[] {
  return shellRoutes([
    ...extra,
    { path: "/api/profiles", respond: () => profiles },
    { path: "/api/groups", respond: [{ id: "g1", name: "美国账号", color: "#2f5bff", created_at: "2026-10-01T00:00:00Z", updated_at: "2026-10-01T00:00:00Z" }] },
  ]);
}

function row(name: string) {
  return screen.getByRole("row", { name });
}

function openMenu(button: HTMLElement) {
  fireEvent.keyDown(button, { key: "Enter" });
}

async function renderList(extra: MockRoute[] = [], path = "/profiles") {
  const fetchMock = mockFetch(routes(extra));
  const utils = renderApp(path);
  // Wait for the profile query to settle (ListSkeleton unmounts once loaded, even when a URL dialog is open).
  if (!path.includes("/viewer")) {
    await waitFor(() => expect(utils.container.querySelector('[aria-label="正在读取环境列表"]')).toBeNull());
  }
  return { fetchMock, ...utils };
}

function calls(fetchMock: ReturnType<typeof mockFetch>, method: string, pattern: RegExp) {
  return fetchMock.mock.calls.filter(([url, init]) => (init?.method ?? "GET") === method && pattern.test(String(url)));
}

function bodyOf(call: unknown[] | undefined) {
  const init = call?.[1] as RequestInit | undefined;
  return init?.body ? JSON.parse(String(init.body)) : undefined;
}

beforeEach(() => {
  profiles = [AMAZON, ETSY, TEMP];
  window.localStorage.clear();
  resetConnectionForTests();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("environment list", () => {
  it("shows only ungrouped environments on the homepage and keeps grouped ones inside their group tabs", async () => {
    await renderList();
    expect(screen.getByText("共 3 个 · 运行中 0")).toBeInTheDocument();
    const rail = screen.getByRole("navigation", { name: "分组" });
    expect(within(rail).queryByRole("button", { name: /^全部/ })).not.toBeInTheDocument();
    expect(within(rail).getByRole("button", { name: /^未分组/ })).toHaveAttribute("aria-current", "true");

    // Homepage shows ONLY ungrouped profiles (Etsy UK, 临时甲) and hides grouped Amazon Seller #1
    expect(screen.getByRole("row", { name: "Etsy UK" })).toBeInTheDocument();
    expect(within(row("临时甲")).getByText("一次性")).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: "Amazon Seller #1" })).not.toBeInTheDocument();

    // Clicking the group tab shows ONLY grouped profiles in that group
    fireEvent.click(within(rail).getByRole("button", { name: /^美国账号/ }));
    expect(screen.queryByRole("row", { name: "Etsy UK" })).not.toBeInTheDocument();
    expect(screen.queryByRole("row", { name: "临时甲" })).not.toBeInTheDocument();
    const amazon = row("Amazon Seller #1");
    expect(within(amazon).getByText("203.0.113.24:1080")).toBeInTheDocument();
    expect(within(amazon).getByText("SOCKS5")).toBeInTheDocument();
    expect(within(amazon).queryByText(/u:p/)).not.toBeInTheDocument();
    expect(within(amazon).queryByText("一次性")).not.toBeInTheDocument();
  });

  it("explains a failed launch, translating the license exit code", async () => {
    profiles = [makeProfile({ id: "f", name: "失败号", last_exit_reason: "异常退出（代码 76）" })];
    await renderList();
    expect(within(row("失败号")).getByText("上次启动失败")).toBeInTheDocument();
    expect(within(row("失败号")).getByText("授权并发已满，请先关闭其他防检测浏览器")).toBeInTheDocument();
  });

  it("searches within the active group, hints at cross-group matches without polluting homepage, and clears search", async () => {
    await renderList();
    const search = screen.getByRole("textbox", { name: "搜索环境" });
    fireEvent.change(search, { target: { value: "special" } });
    expect(screen.getByRole("row", { name: "Etsy UK" })).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: "临时甲" })).not.toBeInTheDocument();

    // "主店铺" belongs to grouped Amazon Seller #1 — never shown on homepage, but offers 1-click jump to its group
    fireEvent.change(search, { target: { value: "主店铺" } });
    expect(screen.queryByRole("row", { name: "Amazon Seller #1" })).not.toBeInTheDocument();
    expect(screen.getByText("没有匹配的环境")).toBeInTheDocument();
    expect(screen.getByText(/在其他分组找到匹配：美国账号（1）/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "查看「美国账号」（1）" }));
    expect(screen.getByRole("row", { name: "Amazon Seller #1" })).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: "Etsy UK" })).not.toBeInTheDocument();

    // Return to homepage and verify clearing a no-match search
    const rail = screen.getByRole("navigation", { name: "分组" });
    fireEvent.click(within(rail).getByRole("button", { name: /^未分组/ }));
    fireEvent.change(search, { target: { value: "没有这个" } });
    expect(screen.getByText("没有匹配的环境")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "清除筛选" }));
    expect(screen.getByRole("row", { name: "Etsy UK" })).toBeInTheDocument();
  });

  it("filters by group, including 未分组", async () => {
    await renderList();
    const rail = screen.getByRole("navigation", { name: "分组" });
    fireEvent.click(within(rail).getByRole("button", { name: /^美国账号/ }));
    expect(screen.queryByRole("row", { name: "Etsy UK" })).not.toBeInTheDocument();
    expect(screen.getByRole("row", { name: "Amazon Seller #1" })).toBeInTheDocument();
    fireEvent.click(within(rail).getByRole("button", { name: /^未分组/ }));
    expect(screen.getByRole("row", { name: "Etsy UK" })).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: "Amazon Seller #1" })).not.toBeInTheDocument();
  });

  it("creates and deletes groups; deleting the active group returns to 未分组 homepage", async () => {
    const { fetchMock, router } = await renderList([
      { method: "POST", path: "/api/groups", respond: { id: "g2", name: "日本账号", color: null, created_at: "", updated_at: "" } },
      {
        method: "DELETE",
        path: "/api/groups/g1",
        respond: () => {
          profiles = profiles.map((p) => (p.group_name === "美国账号" ? { ...p, group_name: "未分组" } : p));
          return { ok: true };
        },
      },
    ]);
    fireEvent.click(screen.getByRole("button", { name: "新建分组" }));
    fireEvent.change(screen.getByRole("textbox", { name: "新分组名称" }), { target: { value: "日本账号" } });
    fireEvent.click(screen.getByRole("button", { name: "添加" }));
    await waitFor(() => expect(bodyOf(calls(fetchMock, "POST", /\/api\/groups$/)[0])).toEqual({ name: "日本账号" }));

    const rail = screen.getByRole("navigation", { name: "分组" });
    fireEvent.click(within(rail).getByRole("button", { name: /^美国账号/ }));
    expect(router.state.location.search).toBe("?g=%E7%BE%8E%E5%9B%BD%E8%B4%A6%E5%8F%B7");

    fireEvent.click(screen.getByRole("button", { name: "删除分组「美国账号」" }));
    const dialog = await screen.findByRole("dialog", { name: "删除分组「美国账号」？" });
    expect(dialog).toHaveTextContent("其中 1 个环境会回到“未分组”");
    fireEvent.click(within(dialog).getByRole("button", { name: "删除分组" }));
    await waitFor(() => expect(calls(fetchMock, "DELETE", /\/api\/groups\/g1$/)).toHaveLength(1));
    await waitFor(() => expect(router.state.location.search).toBe(""));
    expect(await screen.findByRole("row", { name: "Amazon Seller #1" })).toBeInTheDocument();
  });

  it("moves environments into a group from the homepage and back to 未分组 via row menu and batch toolbar", async () => {
    const putProfile = (id: string): MockRoute => ({
      method: "PUT",
      path: `/api/profiles/${id}`,
      respond: (body: unknown) => {
        const patch = body as { group_name: string };
        let saved: Profile | undefined;
        profiles = profiles.map((p) => {
          if (p.id !== id) return p;
          saved = { ...p, group_name: patch.group_name };
          return saved;
        });
        return saved!;
      },
    });
    const { fetchMock, container } = await renderList([putProfile("e"), putProfile("d1"), putProfile("a")]);

    // 1. Single-row move from homepage (未分组) -> 美国账号
    openMenu(screen.getByRole("button", { name: "「Etsy UK」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "移入分组「美国账号」" }));
    await waitFor(() => expect(bodyOf(calls(fetchMock, "PUT", /\/api\/profiles\/e$/)[0])).toEqual({ group_name: "美国账号" }));
    expect(await screen.findByText("已将「Etsy UK」移入分组「美国账号」")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("row", { name: "Etsy UK" })).not.toBeInTheDocument());
    expect(screen.getByRole("row", { name: "临时甲" })).toBeInTheDocument();

    // 2. Batch move remaining ungrouped row from homepage -> 美国账号
    fireEvent.click(screen.getByRole("checkbox", { name: "选择「临时甲」" }));
    const bar = screen.getByRole("toolbar", { name: "批量操作" });
    openMenu(within(bar).getByRole("button", { name: /移入分组/ }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "美国账号" }));
    await waitFor(() => expect(bodyOf(calls(fetchMock, "PUT", /\/api\/profiles\/d1$/)[0])).toEqual({ group_name: "美国账号" }));
    await waitFor(() => expect(screen.queryByRole("toolbar", { name: "批量操作" })).not.toBeInTheDocument());
    expect(await screen.findByText(/“未分组”里还没有环境/)).toBeInTheDocument();

    // 3. Switch to 美国账号 -> all 3 profiles are inside the group; move Etsy UK back to 未分组（主页）
    const rail = screen.getByRole("navigation", { name: "分组" });
    fireEvent.click(within(rail).getByRole("button", { name: /^美国账号/ }));
    expect(screen.getByRole("row", { name: "Amazon Seller #1" })).toBeInTheDocument();
    expect(screen.getByRole("row", { name: "Etsy UK" })).toBeInTheDocument();
    expect(screen.getByRole("row", { name: "临时甲" })).toBeInTheDocument();

    openMenu(screen.getByRole("button", { name: "「Etsy UK」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "移回未分组（主页）" }));
    await waitFor(() => expect(bodyOf(calls(fetchMock, "PUT", /\/api\/profiles\/e$/).at(-1))).toEqual({ group_name: "未分组" }));
    expect(await screen.findByText("已将「Etsy UK」移回未分组（主页）")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("row", { name: "Etsy UK" })).not.toBeInTheDocument());

    // 4. Switch back to 未分组 homepage -> Etsy UK is back on homepage while grouped profiles remain in 美国账号
    fireEvent.click(within(rail).getByRole("button", { name: /^未分组/ }));
    expect(screen.getByRole("row", { name: "Etsy UK" })).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: "Amazon Seller #1" })).not.toBeInTheDocument();
    expect(screen.queryByRole("row", { name: "临时甲" })).not.toBeInTheDocument();
    await expectNoAxeViolations(container);
  });

  it("surfaces implicit API/agent group names as group tabs so grouped profiles stay off homepage without becoming unreachable", async () => {
    profiles = [
      ETSY,
      makeProfile({ id: "orphan-1", name: "Agent 备用号", group_name: "备用组" }),
    ];
    await renderList();
    expect(screen.getByRole("row", { name: "Etsy UK" })).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: "Agent 备用号" })).not.toBeInTheDocument();

    const rail = screen.getByRole("navigation", { name: "分组" });
    fireEvent.click(within(rail).getByRole("button", { name: /^备用组/ }));
    expect(screen.getByRole("row", { name: "Agent 备用号" })).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: "Etsy UK" })).not.toBeInTheDocument();
  });

  it("shows an empty state with all three ways to create", async () => {
    profiles = [];
    await renderList();
    expect(await screen.findByText("还没有环境")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "自定义创建" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "一句话建号" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "一次性身份" })).toBeInTheDocument();
  });

  it("shows why the list could not load and retries", async () => {
    let fail = true;
    mockFetch(routes([{ path: "/api/profiles", status: 500, respond: () => (fail ? { detail: "数据库被锁定" } : profiles) }]));
    renderApp("/profiles");
    expect(await screen.findByText("数据库被锁定")).toBeInTheDocument();
    fail = false;
    mockFetch(routes());
    fireEvent.click(screen.getByRole("button", { name: "重试" }));
    expect(await screen.findByRole("row", { name: "Etsy UK" })).toBeInTheDocument();
  });

  it("shows device, screen and time zone in the row, and has no accessibility violations", async () => {
    profiles = [
      makeProfile({ id: "w", name: "Win 号", platform: "windows", device_profile: "Dell XPS 13", screen_width: 1920, screen_height: 1080, geoip: false, timezone: "America/New_York", locale: "en-US" }),
      { ...AMAZON, group_name: "未分组" },
    ];
    const { container } = await renderList([], "/profiles?p=a");
    expect(within(row("Win 号")).getByText("Dell XPS 13")).toBeInTheDocument();
    expect(within(row("Win 号")).getByText("Windows · 1920 × 1080 · America/New_York · en-US")).toBeInTheDocument();
    expect(within(row("Amazon Seller #1")).getByText("macOS · 跟随电脑屏幕 · 时区跟随 IP")).toBeInTheDocument();
    expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
    await expectNoAxeViolations(container);
  });
});

describe("selection and keyboard", () => {
  it("selects rows and offers batch actions; Esc clears", async () => {
    await renderList();
    fireEvent.click(screen.getByRole("checkbox", { name: "选择「Etsy UK」" }));
    const bar = screen.getByRole("toolbar", { name: "批量操作" });
    expect(bar).toHaveTextContent("已选 1 个");
    fireEvent.click(screen.getByRole("checkbox", { name: "全选当前列表" }));
    expect(bar).toHaveTextContent("已选 2 个");
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("toolbar", { name: "批量操作" })).not.toBeInTheDocument();
  });

  it("closes, copies and trashes the selection in one go", async () => {
    profiles = [{ ...AMAZON, group_name: "未分组", status: "running" }, { ...ETSY, status: "running" }, TEMP];
    const { fetchMock } = await renderList([
      { method: "POST", path: /\/stop$/, respond: { ok: true } },
      { method: "POST", path: "/api/profiles", respond: (body: unknown) => ({ ...AMAZON, id: "copy", ...(body as object) }) },
      { method: "DELETE", path: /\/api\/profiles\/[a-z0-9]+$/, respond: { ok: true } },
    ]);
    fireEvent.click(screen.getByRole("checkbox", { name: "选择「Amazon Seller #1」" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "选择「Etsy UK」" }));
    const bar = screen.getByRole("toolbar", { name: "批量操作" });

    fireEvent.click(within(bar).getByRole("button", { name: /关闭/ }));
    await waitFor(() => expect(calls(fetchMock, "POST", /stop$/)).toHaveLength(2));
    expect(await screen.findByText("已关闭 2 个浏览器")).toBeInTheDocument();

    fireEvent.click(within(bar).getByRole("button", { name: "复制" }));
    await waitFor(() => expect(calls(fetchMock, "POST", /\/api\/profiles$/)).toHaveLength(2));
    expect(calls(fetchMock, "POST", /\/api\/profiles$/).map((call) => bodyOf(call).name)).toEqual(["Amazon Seller #1 副本", "Etsy UK 副本"]);

    fireEvent.click(within(bar).getByRole("button", { name: "移到回收站" }));
    const dialog = await screen.findByRole("dialog", { name: "把 2 个环境移到回收站？" });
    fireEvent.click(within(dialog).getByRole("button", { name: "移到回收站" }));
    await waitFor(() => expect(calls(fetchMock, "DELETE", /\/api\/profiles\//)).toHaveLength(2));
    await waitFor(() => expect(screen.queryByRole("toolbar", { name: "批量操作" })).not.toBeInTheDocument());
  });

  it("refreshes on demand", async () => {
    const { fetchMock } = await renderList();
    const before = calls(fetchMock, "GET", /\/api\/profiles$/).length;
    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    await waitFor(() => expect(calls(fetchMock, "GET", /\/api\/profiles$/).length).toBeGreaterThan(before));
  });

  it("moves with the arrow keys, selects with Space and edits with Enter", async () => {
    const { router } = await renderList();
    const first = row("Etsy UK");
    first.focus();
    fireEvent.keyDown(first, { key: "ArrowDown" });
    expect(row("临时甲")).toHaveFocus();
    fireEvent.keyDown(row("临时甲"), { key: "ArrowUp" });
    expect(row("Etsy UK")).toHaveFocus();
    fireEvent.keyDown(row("Etsy UK"), { key: " " });
    expect(screen.getByRole("checkbox", { name: "选择「Etsy UK」" })).toBeChecked();
    fireEvent.keyDown(row("Etsy UK"), { key: "Enter" });
    await waitFor(() => expect(router.state.location.pathname).toBe("/profiles/e/edit"));
  });

  it("focuses the search with / and ⌘/Ctrl+F", async () => {
    await renderList();
    fireEvent.keyDown(window, { key: "/" });
    expect(screen.getByRole("textbox", { name: "搜索环境" })).toHaveFocus();
  });
});

describe("launching", () => {
  it("opens immediately in one click when daily check can launch and no seat conflict exists", async () => {
    const { fetchMock } = await renderList([
      { path: /\/api\/profiles\/e\/preflight/, respond: WARN },
      { method: "POST", path: "/api/profiles/e/launch", respond: () => {
        profiles = profiles.map((p) => (p.id === "e" ? { ...p, status: "running", launch_mode: "manual" } : p));
        return { profile_id: "e", status: "running", runtime_mode: "native", viewer_mode: "native-window", launch_mode: "manual" };
      } },
    ]);
    fireEvent.click(screen.getByRole("button", { name: "打开「Etsy UK」" }));
    await waitFor(() => expect(bodyOf(calls(fetchMock, "POST", /\/e\/launch$/)[0])).toEqual({ launch_mode: "manual" }));
    expect(screen.queryByRole("dialog", { name: "打开前检查" })).not.toBeInTheDocument();
    expect(await screen.findByText("已打开「Etsy UK」")).toBeInTheDocument();
    expect(await screen.findByText("运行中", { selector: "span" })).toBeInTheDocument();
  });

  it("shows preflight dialog when explicitly chosen from the more-actions menu", async () => {
    const { fetchMock } = await renderList([
      { path: /\/api\/profiles\/e\/preflight/, respond: WARN },
      { method: "POST", path: "/api/profiles/e/launch", respond: () => {
        profiles = profiles.map((p) => (p.id === "e" ? { ...p, status: "running", launch_mode: "manual" } : p));
        return { profile_id: "e", status: "running", runtime_mode: "native", viewer_mode: "native-window", launch_mode: "manual" };
      } },
    ]);
    openMenu(screen.getByRole("button", { name: "「Etsy UK」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "打开前检查" }));
    const dialog = await screen.findByRole("dialog", { name: "打开前检查" });
    expect(String(calls(fetchMock, "GET", /preflight/)[0]?.[0])).toContain("launch_mode=manual");
    expect(dialog).toHaveTextContent("还没有保存的代理 GeoIP 结果");
    expect(dialog).toHaveTextContent("1 项提示不会阻止启动");
    expect(calls(fetchMock, "POST", /launch$/)).toHaveLength(0);
    fireEvent.click(within(dialog).getByRole("button", { name: "继续启动" }));
    await waitFor(() => expect(bodyOf(calls(fetchMock, "POST", /\/e\/launch$/)[0])).toEqual({ launch_mode: "manual" }));
    expect(await screen.findByText("已打开「Etsy UK」")).toBeInTheDocument();
    expect(await screen.findByText("运行中", { selector: "span" })).toBeInTheDocument();
  });

  it("will not continue when the check fails", async () => {
    const { fetchMock } = await renderList([{ path: /\/api\/profiles\/d1\/preflight/, respond: FAIL }]);
    fireEvent.click(screen.getByRole("button", { name: "打开「临时甲」" }));
    const dialog = await screen.findByRole("dialog", { name: "打开前检查" });
    expect(dialog).toHaveTextContent("不能启动 windows 设备型号");
    expect(within(dialog).getByRole("button", { name: "继续启动" })).toBeDisabled();
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    expect(calls(fetchMock, "POST", /launch$/)).toHaveLength(0);
  });

  it("debug launch asks for debug mode", async () => {
    const { fetchMock } = await renderList([
      { path: /\/api\/profiles\/e\/preflight/, respond: { ...PASS, launch_mode: "debug" } },
      { method: "POST", path: "/api/profiles/e/launch", respond: { profile_id: "e", status: "running", runtime_mode: "native", viewer_mode: "native-window", launch_mode: "debug" } },
    ]);
    openMenu(screen.getByRole("button", { name: "「Etsy UK」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "调试启动（开启 CDP）" }));
    await waitFor(() => expect(String(calls(fetchMock, "GET", /preflight/)[0]?.[0])).toContain("launch_mode=debug"));
    fireEvent.click(within(await screen.findByRole("dialog", { name: "打开前检查" })).getByRole("button", { name: "继续启动" }));
    await waitFor(() => expect(bodyOf(calls(fetchMock, "POST", /\/e\/launch$/)[0])).toEqual({ launch_mode: "debug" }));
  });

  it("opens the remote viewer for a single VNC launch", async () => {
    const { router } = await renderList([
      { path: /\/api\/profiles\/e\/preflight/, respond: PASS },
      { method: "POST", path: "/api/profiles/e/launch", respond: () => {
        profiles = profiles.map((p) => (p.id === "e" ? { ...p, status: "running", viewer_mode: "vnc" } : p));
        return { profile_id: "e", status: "running", runtime_mode: "docker", viewer_mode: "vnc", launch_mode: "manual" };
      } },
    ]);
    fireEvent.click(screen.getByRole("button", { name: "打开「Etsy UK」" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/profiles/e/viewer"));
    expect(await screen.findByRole("button", { name: "关闭浏览器" })).toBeInTheDocument();
  });

  it("leaves the remote viewer when the browser stops elsewhere", async () => {
    profiles = [{ ...ETSY, status: "running", viewer_mode: "vnc" }];
    const { router, client } = await renderList([], "/profiles/e/viewer");
    expect(await screen.findByRole("button", { name: "关闭浏览器" })).toBeInTheDocument();
    profiles = [{ ...ETSY, status: "stopped", viewer_mode: "vnc" }];
    await client.refetchQueries({ queryKey: ["profiles", "list"] });
    await waitFor(() => expect(router.state.location.pathname).toBe("/profiles"));
    expect(router.state.location.search).toBe("?p=e");
    expect(await screen.findByText("「Etsy UK」已关闭")).toBeInTheDocument();
  });

  it("batch launch checks every selected environment and stays on the list", async () => {
    const { fetchMock, router } = await renderList([
      { path: /\/preflight/, respond: PASS },
      { method: "POST", path: /\/launch$/, respond: { profile_id: "x", status: "running", runtime_mode: "docker", viewer_mode: "vnc", launch_mode: "manual" } },
    ]);
    fireEvent.click(screen.getByRole("checkbox", { name: "选择「Etsy UK」" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "选择「临时甲」" }));
    fireEvent.click(within(screen.getByRole("toolbar", { name: "批量操作" })).getByRole("button", { name: /打开/ }));
    const dialog = await screen.findByRole("dialog", { name: "打开前检查（2 个环境）" });
    fireEvent.click(within(dialog).getByRole("button", { name: "继续启动" }));
    await waitFor(() => expect(calls(fetchMock, "POST", /launch$/)).toHaveLength(2));
    expect(await screen.findByText("已打开 2 个浏览器")).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/profiles");
  });

  it("reports a launch the backend refuses", async () => {
    await renderList([
      { path: /\/preflight/, respond: PASS },
      { method: "POST", path: "/api/profiles/e/launch", status: 409, respond: { detail: "CloakBrowser 授权服务器连接失败" } },
    ]);
    fireEvent.click(screen.getByRole("button", { name: "打开「Etsy UK」" }));
    expect(await screen.findByText("「Etsy UK」没能打开")).toBeInTheDocument();
    expect(screen.getByText("CloakBrowser 授权服务器连接失败")).toBeInTheDocument();
  });

  it("closes a running browser", async () => {
    profiles = [{ ...ETSY, status: "running" }];
    const { fetchMock } = await renderList([{ method: "POST", path: "/api/profiles/e/stop", respond: { ok: true } }]);
    fireEvent.click(screen.getByRole("button", { name: "关闭「Etsy UK」" }));
    await waitFor(() => expect(calls(fetchMock, "POST", /\/e\/stop$/)).toHaveLength(1));
    expect(await screen.findByText("已关闭「Etsy UK」")).toBeInTheDocument();
  });
});

describe("row details", () => {
  it("copies the CDP address and runs the fingerprint self-check of a debug launch from the menu", async () => {
    profiles = [{ ...ETSY, status: "running", launch_mode: "debug", cdp_url: "/api/profiles/e/cdp" }];
    await renderList([
      {
        path: "/api/profiles/e/fingerprint-report",
        respond: {
          profile_id: "e",
          expected: { browser_engine: "cloakbrowser", launch_mode: "debug", external_cdp: true, locale: "en-GB", timezone: "Europe/London" },
          collection: "active",
          proxy_geo: null,
          network: { dns_externally_verified: false },
          analysis: { status: "warning", error_count: 0, warning_count: 1, issues: [{ severity: "warning", signal: "timezone", scope: "worker", expected: "Europe/London", actual: "Asia/Tokyo", message: "Worker 时区和主页面不一致" }] },
          raw: {},
        },
      },
    ]);
    expect(within(row("Etsy UK")).getByText("调试模式（CDP）")).toBeInTheDocument();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    openMenu(screen.getByRole("button", { name: "「Etsy UK」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "复制 CDP 地址" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(`${window.location.origin}/api/profiles/e/cdp`));
    openMenu(screen.getByRole("button", { name: "「Etsy UK」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "指纹自检" }));
    const report = await screen.findByRole("dialog", { name: "指纹自检 · Etsy UK" });
    expect(await within(report).findByText("Worker · timezone")).toBeInTheDocument();
    expect(within(report).getByText("Asia/Tokyo")).toBeInTheDocument();
    expect(within(report).getByText("没有收到外部探针结果，TLS 和出口 IP 不能算作已验证。")).toBeInTheDocument();
  });

  it("saves notes on blur and keeps the draft when saving fails", async () => {
    let fail = false;
    const { fetchMock } = await renderList([
      { method: "PUT", path: "/api/profiles/e", status: 200, respond: (body: unknown) => (fail ? undefined : { ...ETSY, ...(body as object) }) },
    ]);
    const notes = await screen.findAllByRole("textbox", { name: "「Etsy UK」的备注" });
    const field = notes[notes.length - 1]!;
    fireEvent.focus(field);
    fireEvent.change(field, { target: { value: "  备用号  " } });
    fireEvent.blur(field);
    await waitFor(() => expect(bodyOf(calls(fetchMock, "PUT", /\/api\/profiles\/e$/)[0])).toEqual({ notes: "备用号" }));

    fail = true;
    mockFetch(routes([{ method: "PUT", path: "/api/profiles/e", status: 500, respond: { detail: "磁盘已满" } }]));
    fireEvent.focus(field);
    fireEvent.change(field, { target: { value: "新的备注" } });
    fireEvent.blur(field);
    expect(await screen.findByText("备注没有保存：磁盘已满")).toBeInTheDocument();
    expect(field).toHaveValue("新的备注");
  });

  it("copies an environment as 「名称 副本」 with a fresh seed", async () => {
    const { fetchMock } = await renderList([{ method: "POST", path: "/api/profiles", respond: { ...AMAZON, id: "a2", name: "Amazon Seller #1 副本" } }], "/profiles?g=美国账号");
    openMenu(screen.getByRole("button", { name: "「Amazon Seller #1」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "复制" }));
    await waitFor(() => expect(calls(fetchMock, "POST", /\/api\/profiles$/)).toHaveLength(1));
    const body = bodyOf(calls(fetchMock, "POST", /\/api\/profiles$/)[0]);
    expect(body).toMatchObject({ name: "Amazon Seller #1 副本", fingerprint_seed: null, auto_launch: false, notes: "主店铺" });
    expect(await screen.findByText("已复制为「Amazon Seller #1 副本」")).toBeInTheDocument();
  });
});

describe("agent lease", () => {
  const LEASE = { holder: "codex", kind: "agent", acquired_at: "2026-10-26T01:00:00Z", expires_at: "2026-10-26T01:10:00Z", seconds_left: 540 };

  it("shows who drives a running environment and takes it over", async () => {
    profiles = [{ ...AMAZON, group_name: "未分组", status: "running", agent_lease: LEASE }, ETSY];
    const { fetchMock } = await renderList([
      {
        method: "POST",
        path: "/api/profiles/a/lease/takeover",
        respond: () => {
          profiles = profiles.map((p) => (p.id === "a" ? { ...p, agent_lease: { ...LEASE, holder: "human", kind: "human" } } : p));
          return { lease: null, cdp_connections_closed: 1 };
        },
      },
    ]);
    const amazon = row("Amazon Seller #1");
    expect(within(amazon).getByText("AI 控制中：codex")).toHaveAttribute("title", "AI 控制中：codex（9 分钟内有效）");
    expect(within(row("Etsy UK")).queryByTestId("agent-lease")).not.toBeInTheDocument();
    // One line: the action may not wrap.
    expect(within(amazon).getByRole("button", { name: "接管「Amazon Seller #1」" })).toHaveClass("whitespace-nowrap", "shrink-0");
    await expectNoAxeViolations(document.body);

    fireEvent.click(within(amazon).getByRole("button", { name: "接管「Amazon Seller #1」" }));
    await waitFor(() => expect(calls(fetchMock, "POST", /\/api\/profiles\/a\/lease\/takeover$/)).toHaveLength(1));
    expect(await within(row("Amazon Seller #1")).findByText(/你已接管，AI 暂不能操作/)).toBeInTheDocument();
  });

  it("hands a taken-over environment back to the AI", async () => {
    profiles = [{ ...AMAZON, status: "running", agent_lease: { ...LEASE, holder: "human", kind: "human" } }];
    const { fetchMock } = await renderList([
      {
        method: "DELETE",
        path: "/api/profiles/a/lease",
        respond: () => {
          profiles = profiles.map((p) => ({ ...p, agent_lease: null }));
          return { released: true };
        },
      },
    ], "/profiles?g=美国账号");
    fireEvent.click(within(row("Amazon Seller #1")).getByRole("button", { name: "把「Amazon Seller #1」归还给 AI" }));
    await waitFor(() => expect(calls(fetchMock, "DELETE", /\/lease$/)).toHaveLength(1));
    await waitFor(() => expect(within(row("Amazon Seller #1")).queryByTestId("agent-lease")).not.toBeInTheDocument());
  });

  it("says why a takeover failed and does not open the details", async () => {
    profiles = [{ ...AMAZON, status: "running", agent_lease: LEASE }];
    await renderList([{ method: "POST", path: "/api/profiles/a/lease/takeover", status: 409, respond: { detail: "租约已过期" } }], "/profiles?g=美国账号");
    fireEvent.click(within(row("Amazon Seller #1")).getByRole("button", { name: "接管「Amazon Seller #1」" }));
    expect(await screen.findByText("没能接管「Amazon Seller #1」")).toBeInTheDocument();
    expect(screen.getByText("租约已过期")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("shows no lease on a stopped environment", async () => {
    profiles = [{ ...AMAZON, agent_lease: LEASE }];
    await renderList([], "/profiles?g=美国账号");
    expect(screen.queryByTestId("agent-lease")).not.toBeInTheDocument();
  });
});

describe("trash and burn", () => {
  it("moves a stopped environment to the trash at once, with undo", async () => {
    const { fetchMock } = await renderList([
      { method: "DELETE", path: "/api/profiles/e", respond: { ok: true } },
      { method: "POST", path: "/api/profiles/e/restore", respond: ETSY },
    ]);
    openMenu(screen.getByRole("button", { name: "「Etsy UK」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "移到回收站" }));
    await waitFor(() => expect(calls(fetchMock, "DELETE", /\/api\/profiles\/e$/)).toHaveLength(1));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "撤销" }));
    await waitFor(() => expect(calls(fetchMock, "POST", /\/e\/restore$/)).toHaveLength(1));
    expect(await screen.findByText("已恢复")).toBeInTheDocument();
  });

  it("asks first when the browser is running", async () => {
    profiles = [{ ...ETSY, status: "running" }];
    const { fetchMock } = await renderList([{ method: "DELETE", path: "/api/profiles/e", respond: { ok: true } }]);
    openMenu(screen.getByRole("button", { name: "「Etsy UK」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "移到回收站" }));
    const dialog = await screen.findByRole("dialog", { name: "把「Etsy UK」移到回收站？" });
    expect(dialog).toHaveTextContent("会先被关闭");
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(calls(fetchMock, "DELETE", /\/api\/profiles\/e$/)).toHaveLength(0);
  });

  it("burns a disposable identity only after confirmation", async () => {
    const { fetchMock } = await renderList([{ method: "POST", path: "/api/profiles/d1/burn", respond: { ok: true, profile_id: "d1", user_data_dir: "", files_removed: 3, was_running: false } }]);
    openMenu(screen.getByRole("button", { name: "「临时甲」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "永久删除" }));
    const dialog = await screen.findByRole("dialog", { name: "永久删除「临时甲」？" });
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(calls(fetchMock, "POST", /burn$/)).toHaveLength(0);

    openMenu(screen.getByRole("button", { name: "「临时甲」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "永久删除" }));
    fireEvent.click(within(await screen.findByRole("dialog", { name: "永久删除「临时甲」？" })).getByRole("button", { name: "永久删除" }));
    await waitFor(() => expect(bodyOf(calls(fetchMock, "POST", /\/d1\/burn$/)[0])).toEqual({ confirm: true }));
  });

  it("offers no burn for a normal environment", async () => {
    await renderList();
    openMenu(screen.getByRole("button", { name: "「Etsy UK」的更多操作" }));
    expect(await screen.findByRole("menuitem", { name: "移到回收站" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "永久删除" })).not.toBeInTheDocument();
  });
});

describe("one-click reset", () => {
  const RESET = {
    ok: true, was_running: false, files_removed: 12, old_fingerprint_seed: 11111, new_fingerprint_seed: 54321,
    device_profile: "mbp_14_m3_2023", bindings: "unbind", mail_addresses: 0, vault_entries: 0,
  };

  it("says what is deleted and what stays, and resets only after confirmation", async () => {
    const { fetchMock } = await renderList([
      { path: "/api/mail/addresses?profile_id=a", respond: [] },
      { path: "/api/profiles/a/vault", respond: { ok: true, entries: [] } },
      { method: "POST", path: "/api/profiles/a/reset", respond: { ...RESET, profile: AMAZON } },
    ], "/profiles?g=美国账号");
    openMenu(screen.getByRole("button", { name: "「Amazon Seller #1」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "一键重置环境" }));
    const dialog = await screen.findByRole("dialog", { name: "把「Amazon Seller #1」重置为全新环境？" });
    expect(dialog).toHaveTextContent("Cookie、登录状态、历史全部删除，不可恢复；代理保留。");
    expect(dialog).toHaveTextContent("203.0.113.24");
    await waitFor(() => expect(within(dialog).queryByText(/正在查看绑定/)).not.toBeInTheDocument());
    expect(within(dialog).queryByRole("radiogroup")).not.toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(calls(fetchMock, "POST", /\/reset$/)).toHaveLength(0);

    openMenu(screen.getByRole("button", { name: "「Amazon Seller #1」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "一键重置环境" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "重置环境" }));
    await waitFor(() => expect(bodyOf(calls(fetchMock, "POST", /\/a\/reset$/)[0])).toEqual({ confirm: true, bindings: "unbind" }));
    expect(await screen.findByText("「Amazon Seller #1」已重置为全新环境")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("asks what to do with bound mail addresses and vault accounts", async () => {
    profiles = [{ ...AMAZON, status: "running" }];
    const { fetchMock } = await renderList([
      { path: "/api/mail/addresses?profile_id=a", respond: [{ address: "x@mail.test" }, { address: "y@mail.test" }] },
      { path: "/api/profiles/a/vault", respond: { ok: true, entries: [{ id: "v1" }] } },
      { method: "POST", path: "/api/profiles/a/reset", respond: { ...RESET, bindings: "delete", profile: AMAZON } },
    ], "/profiles?g=美国账号");
    openMenu(screen.getByRole("button", { name: "「Amazon Seller #1」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "一键重置环境" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("会先正常关闭浏览器");
    expect(await within(dialog).findByText(/2 个邮箱地址、1 个保险库账号/)).toBeInTheDocument();
    expect(within(dialog).getByRole("radio", { name: "保留并解绑" })).toHaveAttribute("aria-checked", "true");
    fireEvent.click(within(dialog).getByRole("radio", { name: "删除记录" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "重置环境" }));
    await waitFor(() => expect(bodyOf(calls(fetchMock, "POST", /\/a\/reset$/)[0])).toEqual({ confirm: true, bindings: "delete" }));
  });

  it("keeps the dialog open and explains a refused reset", async () => {
    await renderList([
      { path: "/api/mail/addresses?profile_id=e", respond: [] },
      { path: "/api/profiles/e/vault", respond: { ok: true, entries: [] } },
      { method: "POST", path: "/api/profiles/e/reset", status: 409, respond: { detail: "环境正在启动，等它启动完或关掉后再重置" } },
    ]);
    openMenu(screen.getByRole("button", { name: "「Etsy UK」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "一键重置环境" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "重置环境" }));
    expect(await within(dialog).findByText(/环境正在启动/)).toBeInTheDocument();
  });
});

describe("one-click creation", () => {
  const OPTIONS = {
    countries: [
      { code: "JP", name: "日本", locale: "ja-JP", timezone: "Asia/Tokyo" },
      { code: "US", name: "美国", locale: "en-US", timezone: "America/New_York" },
    ],
    cities: {
      US: [
        { name: "Seattle", name_zh: "西雅图", timezone: "America/Los_Angeles" },
        { name: "New York", name_zh: "纽约", timezone: "America/New_York" },
      ],
      JP: [{ name: "Tokyo", name_zh: "东京", timezone: "Asia/Tokyo" }],
    },
    interests: [{ id: "camping", name: "露营户外", targets: ["youtube"] }],
    targets: [{ id: "youtube", name: "YouTube" }],
  };
  const TEMPLATES = [{ id: "tpl-a", name: "模板甲", family: "intel", cpu: "Intel i5", gpu_vendor: "Intel", gpu_renderer: "ANGLE (Intel)", screen_width: 1920, screen_height: 1080, hardware_concurrency: 12, device_memory: 8, device_scale_factor: 1 }];
  const draft = (overrides: Record<string, unknown> = {}) => ({
    source: "fallback",
    spec: { country: "US", city: "Seattle", interests: ["camping"], persona_notes: null, purpose: null, disposable: false },
    assembled: {
      name: "西雅图 · 露营 10-23-a1b2", platform: "macos", device_profile: "tpl-a", screen_width: 1920, screen_height: 1080,
      gpu_vendor: "Intel", gpu_renderer: "ANGLE (Intel)", hardware_concurrency: 12, device_memory: 8,
      timezone: "America/Los_Angeles", locale: "en-US", warmup_targets: ["youtube"], warmup_enabled: true,
      warmup_persona: "西雅图，喜欢露营", notes: "一句话建号：建个美国号", disposable: false, fingerprint_options: {},
    },
    warnings: ["未配置 AI，已用关键词解析（理解有限）"],
    ...overrides,
  });
  const sentenceRoutes = (draftResult: unknown = draft()): MockRoute[] => [
    { method: "POST", path: "/api/profiles/from-sentence/draft", respond: draftResult },
    { path: "/api/profiles/from-sentence/options", respond: OPTIONS },
    { path: "/api/device-templates", respond: TEMPLATES },
    { method: "POST", path: "/api/profiles/from-sentence", respond: { ...AMAZON, id: "new-1", name: "我的西雅图号", warnings: [] } },
  ];

  async function parse(sentence = "建个美国号，西雅图，喜欢露营") {
    fireEvent.change(await screen.findByRole("textbox", { name: "一句话描述" }), { target: { value: sentence } });
    fireEvent.click(screen.getByRole("button", { name: "解析" }));
  }

  it("parses, previews with a fallback badge, and creates with the edits", async () => {
    const { fetchMock, router } = await renderList(sentenceRoutes(), "/profiles?create=sentence");
    await parse();
    const dialog = await screen.findByRole("dialog", { name: /一句话建号预览/ });
    expect(within(dialog).getByText("关键词解析")).toBeInTheDocument();
    expect(within(dialog).getByText("未配置 AI，已用关键词解析（理解有限）")).toBeInTheDocument();
    expect(within(dialog).getByLabelText("城市")).toHaveValue("Seattle");
    fireEvent.change(within(dialog).getByLabelText(/^名称/), { target: { value: "我的西雅图号" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "确认创建" }));
    await waitFor(() => expect(calls(fetchMock, "POST", /from-sentence$/)).toHaveLength(1));
    const body = bodyOf(calls(fetchMock, "POST", /from-sentence$/)[0]);
    expect(body.sentence).toBe("建个美国号，西雅图，喜欢露营");
    expect(body.assembled).toMatchObject({ name: "我的西雅图号", device_profile: "tpl-a", timezone: "America/Los_Angeles" });
    await waitFor(() => expect(router.state.location.search).toBe("?p=new-1"));
  });

  it("links country → cities, language and timezone, and city → timezone", async () => {
    await renderList(sentenceRoutes(), "/profiles?create=sentence");
    await parse();
    const dialog = await screen.findByRole("dialog", { name: /一句话建号预览/ });
    await within(dialog).findByRole("option", { name: "纽约（New York）" });
    const timezone = within(dialog).getByLabelText("时区");
    fireEvent.change(within(dialog).getByLabelText("城市"), { target: { value: "New York" } });
    expect(timezone).toHaveValue("America/New_York");
    fireEvent.change(within(dialog).getByLabelText("国家"), { target: { value: "JP" } });
    expect(within(dialog).getByLabelText("城市")).toHaveValue("");
    expect(within(dialog).queryByRole("option", { name: "西雅图（Seattle）" })).not.toBeInTheDocument();
    expect(timezone).toHaveValue("Asia/Tokyo");
    expect(within(dialog).getByLabelText("语言区域")).toHaveValue("ja-JP");
  });

  it("marks AI drafts and says the sentence went to the model", async () => {
    await renderList(sentenceRoutes(draft({ source: "llm", warnings: [] })), "/profiles?create=sentence");
    await parse();
    const dialog = await screen.findByRole("dialog", { name: /一句话建号预览/ });
    expect(within(dialog).getByText("AI 解析")).toBeInTheDocument();
    expect(within(dialog).getByText(/发送到你配置的模型接口/)).toBeInTheDocument();
  });

  it("pre-ticks 一次性 when the sentence asked for it", async () => {
    const base = draft();
    await renderList(sentenceRoutes({ ...base, assembled: { ...base.assembled, disposable: true } }), "/profiles?create=sentence");
    await parse();
    const dialog = await screen.findByRole("dialog", { name: /一句话建号预览/ });
    expect(within(dialog).getByRole("checkbox", { name: /一次性身份/ })).toBeChecked();
  });

  it("shows the backend's reason and opens no preview", async () => {
    await renderList([{ method: "POST", path: "/api/profiles/from-sentence/draft", status: 422, respond: { detail: "没认出国家，请在句子里写明国家" } }], "/profiles?create=sentence");
    await parse("来个号");
    expect(await screen.findByText("没认出国家，请在句子里写明国家")).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: /一句话建号预览/ })).not.toBeInTheDocument();
  });

  it("blocks a second submit while parsing", async () => {
    let release: () => void = () => undefined;
    const pending = new Promise<void>((resolve) => (release = resolve));
    const fetchMock = mockFetch(routes(sentenceRoutes()));
    const base = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (input, init) => {
      if (String(input).endsWith("/from-sentence/draft")) await pending;
      return base(input, init);
    });
    renderApp("/profiles?create=sentence");
    await parse();
    const button = await screen.findByRole("button", { name: "解析中…" });
    expect(button).toBeDisabled();
    expect(screen.getByRole("textbox", { name: "一句话描述" })).toBeDisabled();
    release();
    expect(await screen.findByRole("dialog", { name: /一句话建号预览/ })).toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/draft"))).toHaveLength(1);
  });

  it("creates a disposable identity for the chosen region and opens it", async () => {
    const { fetchMock, router } = await renderList([{ method: "POST", path: "/api/profiles/disposable", respond: { ...TEMP, id: "d9", name: "一次性身份 JP" } }], "/profiles?create=disposable");
    const dialog = await screen.findByRole("dialog", { name: "新建一次性身份" });
    fireEvent.change(within(dialog).getByLabelText(/地区/), { target: { value: "JP" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "创建" }));
    await waitFor(() => expect(bodyOf(calls(fetchMock, "POST", /disposable$/)[0])).toEqual({ region: "JP" }));
    await waitFor(() => expect(router.state.location.search).toBe("?p=d9"));
  });
});

describe("nursery isolation", () => {
  it("excludes nursery profiles and groups from /profiles and shows them on /nursery with desktop/ios filters", async () => {
    profiles = [
      AMAZON,
      ETSY,
      makeProfile({ id: "n-mac", name: "Gmail电脑产房-1", group_name: "Gmail 专用产房", platform: "macos", created_at: "2026-11-20T01:00:00Z" }),
      makeProfile({ id: "n-ios", name: "Gmail产房-1", group_name: "Gmail 专用产房", platform: "ios", browser_engine: "webkit", created_at: "2026-11-20T01:00:00Z" }),
    ];
    const extraGroups: MockRoute = {
      path: "/api/groups",
      respond: [
        { id: "g1", name: "美国账号", color: "#3b82f6" },
        { id: "g2", name: "Gmail 专用产房", color: "#10b981" },
      ],
    };
    const warmupRoute: MockRoute = {
      path: "/api/profiles/n-mac/warmup",
      respond: {
        enabled: false,
        daily_max: 1,
        targets: ["youtube"],
        warming: false,
        runs: [
          { id: "r1", started_at: "2026-11-21T10:00:00+08:00", pages_visited: 5, status: "ok" },
          { id: "r2", started_at: "2026-11-22T10:00:00+08:00", pages_visited: 4, status: "ok" },
          { id: "r3", started_at: "2026-11-22T18:00:00+08:00", pages_visited: 6, status: "ok" },
        ],
      },
    };

    const { router } = await renderList([extraGroups, warmupRoute], "/profiles");
    expect(await screen.findByText("Etsy UK")).toBeInTheDocument();
    expect(screen.queryByText("Amazon Seller #1")).not.toBeInTheDocument();
    expect(screen.queryByText("Gmail电脑产房-1")).not.toBeInTheDocument();
    expect(screen.queryByText("Gmail产房-1")).not.toBeInTheDocument();
    const groupNav = screen.getByRole("navigation", { name: "分组" });
    expect(within(groupNav).queryByText("Gmail 专用产房")).not.toBeInTheDocument();
    fireEvent.click(within(groupNav).getByRole("button", { name: /^美国账号/ }));
    expect(screen.getByText("Amazon Seller #1")).toBeInTheDocument();
    expect(screen.queryByText("Gmail电脑产房-1")).not.toBeInTheDocument();

    const pageNav = screen.getByRole("navigation", { name: "页面" });
    fireEvent.click(within(pageNav).getByRole("link", { name: "产房" }));
    expect(router.state.location.pathname).toBe("/nursery");
    expect(await screen.findByRole("heading", { name: "产房" })).toBeInTheDocument();
    expect(await screen.findByText("Gmail电脑产房-1")).toBeInTheDocument();
    expect(await screen.findByText("可注册 Gmail")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "暖一轮「Gmail电脑产房-1」" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "新一轮重置「Gmail电脑产房-1」" })).toBeInTheDocument();
    expect(screen.getByText("Gmail产房-1")).toBeInTheDocument();
    expect(screen.queryByText("Amazon Seller #1")).not.toBeInTheDocument();

    const kindNav = screen.getByRole("navigation", { name: "产房分类" });
    fireEvent.click(within(kindNav).getByRole("button", { name: /电脑版/ }));
    expect(screen.getByText("Gmail电脑产房-1")).toBeInTheDocument();
    expect(screen.queryByText("Gmail产房-1")).not.toBeInTheDocument();

    fireEvent.click(within(kindNav).getByRole("button", { name: /手机版/ }));
    expect(screen.getByText("Gmail产房-1")).toBeInTheDocument();
    expect(screen.queryByText("Gmail电脑产房-1")).not.toBeInTheDocument();
  });

  it("switches a running profile's proxy with honest fingerprint sync copy and no misleading hot-swap claims", async () => {
    const runningAmazon = makeProfile({
      ...AMAZON,
      status: "running",
      launch_mode: "manual",
      proxy: "socks5://hk:pass@198.51.100.10:1080",
      proxy_geo: { ip: "198.51.100.10", country: "Hong Kong", country_code: "HK" },
      has_google_session_binding: true,
    });
    profiles = [runningAmazon];
    const switchedProfile = makeProfile({
      ...runningAmazon,
      proxy: "socks5://sg:pass@203.0.113.88:1080",
      proxy_geo: { ip: "203.0.113.88", country: "Singapore", country_code: "SG" },
    });
    const { fetchMock } = await renderList([
      { path: "/api/proxy-presets", respond: [] },
      { path: "/api/relay-nodes", respond: [] },
      {
        method: "POST",
        path: "/api/profiles/a/switch-proxy",
        respond: () => {
          profiles = [switchedProfile];
          return {
            ok: true,
            applied_live: false,
            relaunched: true,
            was_reset: false,
            region_changed: true,
            requires_restart: false,
            proxy_geo: { ip: "203.0.113.88", country: "Singapore", country_code: "SG" },
            profile: switchedProfile,
          };
        },
      },
    ], "/profiles?g=美国账号");

    const switchBtn = screen.getByRole("button", { name: "切换「Amazon Seller #1」的代理" });
    expect(switchBtn).toHaveAttribute("title", "切换代理并同步 WebRTC / 时区指纹");
    fireEvent.click(switchBtn);

    const dialog = await screen.findByRole("dialog", { name: /切换代理 · Amazon Seller #1/ });
    expect(dialog).toHaveTextContent("切换并自动同步指纹");
    expect(dialog).toHaveTextContent("切换后会自动重开窗口并恢复当前标签页");
    expect(dialog).toHaveTextContent("LSID");
    expect(dialog).toHaveTextContent("__Host-GAPS");
    expect(dialog).not.toHaveTextContent("免关窗实时切换");
    expect(dialog).not.toHaveTextContent("立即热切");
    expect(dialog).not.toHaveTextContent("⌘R");

    // Paste full Singapore SOCKS5 URL directly into Host input -> auto-splits host/port/auth
    const hostInput = within(dialog).getByPlaceholderText("例如 sg.proxy.example.com");
    fireEvent.change(hostInput, { target: { value: "socks5://sg:pass@203.0.113.88:1080" } });

    fireEvent.click(within(dialog).getByRole("button", { name: "切换并同步指纹" }));

    await waitFor(() => {
      const postCalls = calls(fetchMock, "POST", /\/api\/profiles\/a\/switch-proxy$/);
      expect(postCalls).toHaveLength(1);
      expect(bodyOf(postCalls[0])).toMatchObject({
        proxy: "socks5://sg:pass@203.0.113.88:1080",
        proxy_connection_mode: "direct",
        reset_identity: false,
      });
    });
    expect(await screen.findByText("已切换代理并同步「Amazon Seller #1」指纹")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    const updatedRow = await screen.findByRole("row", { name: "Amazon Seller #1" });
    expect(await within(updatedRow).findByText("203.0.113.88")).toBeInTheDocument();
  });

  it("renders IP quality / rotating-IP warnings and supports two-step reset_identity when switching proxy for a new account", async () => {
    const usedProfile = makeProfile({
      ...AMAZON,
      status: "stopped",
      google_account_count: 2,
      has_google_session_binding: true,
    });
    profiles = [usedProfile];
    const resetSwitched = makeProfile({
      ...usedProfile,
      proxy: "socks5://us:pass@198.51.100.77:1080",
      proxy_geo: { ip: "198.51.100.77", country: "United States", country_code: "US" },
      google_account_count: 0,
      has_google_session_binding: false,
    });
    const { fetchMock } = await renderList([
      { path: "/api/proxy-presets", respond: [] },
      { path: "/api/relay-nodes", respond: [] },
      {
        method: "POST",
        path: "/api/proxy/test",
        respond: {
          ok: true,
          ip: "198.51.100.77",
          country: "United States",
          country_code: "US",
          suggested_locale: "en-US",
          region: "New York",
          city: "Sayville",
          timezone: "America/New_York",
          org: "AS12345 Datacenter",
          asn: "AS12345",
          source: "ipapi.co",
          handshake_ms: 140,
          rotating_ip: true,
          exit_ips: ["198.51.100.77", "198.51.100.99"],
          ip_quality: {
            verdict: "flagged",
            summary: "该出口被标记为高风险机房代理 / Shadowsocks 节点",
            signals: [{ source: "IPQS", status: "flagged", detail: "Shadowsocks / Datacenter Proxy" }],
            links: [{ name: "Scamalytics", url: "https://scamalytics.com/ip/198.51.100.77" }],
          },
        },
      },
      {
        method: "POST",
        path: "/api/profiles/a/switch-proxy",
        respond: () => {
          profiles = [resetSwitched];
          return {
            ok: true,
            applied_live: false,
            relaunched: false,
            was_reset: true,
            region_changed: true,
            requires_restart: false,
            proxy_geo: { ip: "198.51.100.77", country: "United States", country_code: "US" },
            profile: resetSwitched,
          };
        },
      },
    ], "/profiles?g=美国账号");

    fireEvent.click(screen.getByRole("button", { name: "切换「Amazon Seller #1」的代理" }));
    const dialog = await screen.findByRole("dialog", { name: /切换代理 · Amazon Seller #1/ });
    expect(dialog).toHaveTextContent("防串联警告：当前环境已登录 2 个 Gmail 账号");

    const hostInput = within(dialog).getByPlaceholderText("例如 sg.proxy.example.com");
    fireEvent.change(hostInput, { target: { value: "socks5://us:pass@198.51.100.77:1080" } });

    fireEvent.click(within(dialog).getByRole("button", { name: "先测一下新代理" }));
    const qualityPanel = await within(dialog).findByTestId("ip-quality");
    expect(qualityPanel).toHaveTextContent("IP 质量：已被标记");
    expect(qualityPanel).toHaveTextContent("该出口被标记为高风险机房代理 / Shadowsocks 节点");
    expect(within(dialog).getByText("检测到出口跳 IP（轮换代理）")).toBeInTheDocument();
    expect(within(dialog).getByText(/198\.51\.100\.77、198\.51\.100\.99/)).toBeInTheDocument();
    const summaryBox = within(dialog).getByTestId("proxy-test-summary");
    expect(summaryBox).not.toHaveClass("bg-success-soft");
    expect(summaryBox).toHaveClass("bg-danger-soft");

    // Step 1 of reset_identity: expands inline confirmation without firing request yet
    fireEvent.click(within(dialog).getByRole("button", { name: "换代理并重置全新指纹（登新号）" }));
    expect(calls(fetchMock, "POST", /\/api\/profiles\/a\/switch-proxy$/)).toHaveLength(0);
    expect(within(dialog).getByText(/确认清空当前浏览器全部历史 Cookie/)).toBeInTheDocument();

    // Step 2: confirm reset_identity
    fireEvent.click(within(dialog).getByRole("button", { name: "确认换代理并重置" }));
    await waitFor(() => {
      const postCalls = calls(fetchMock, "POST", /\/api\/profiles\/a\/switch-proxy$/);
      expect(postCalls).toHaveLength(1);
      expect(bodyOf(postCalls[0])).toMatchObject({
        proxy: "socks5://us:pass@198.51.100.77:1080",
        reset_identity: true,
      });
    });
    expect(await screen.findByText("已换代理并重置「Amazon Seller #1」为全新环境")).toBeInTheDocument();
  });

  it("shows the 多号同窗 warning badge only when google_account_count >= 2", async () => {
    profiles = [
      makeProfile({ id: "jp", name: "日本", google_account_count: 8, has_google_session_binding: true }),
      makeProfile({ id: "one", name: "单号环境", google_account_count: 1, has_google_session_binding: true }),
      makeProfile({ id: "zero", name: "空环境", google_account_count: 0 }),
    ];
    const { container } = await renderList();

    const jpRow = row("日本");
    const badge = within(jpRow).getByText("多号同窗 · 8");
    expect(badge).toBeInTheDocument();
    expect(badge.closest("[title]")).toHaveAttribute(
      "title",
      "该浏览器同时登录了 8 个 Gmail 账号，共用同一 Google 会话袋极易连坐触发手机验证，建议一环境一账号",
    );
    expect(within(row("单号环境")).queryByText(/多号同窗/)).not.toBeInTheDocument();
    expect(within(row("空环境")).queryByText(/多号同窗/)).not.toBeInTheDocument();
    await expectNoAxeViolations(container);
  });

  it("offers relay launch to serially close a running CloakBrowser window before opening the next one", async () => {
    const order: string[] = [];
    profiles = [
      makeProfile({ ...AMAZON, status: "running", browser_engine: "cloakbrowser" }),
      makeProfile({ ...ETSY, status: "stopped", browser_engine: "cloakbrowser" }),
    ];
    const { fetchMock } = await renderList([
      { path: /\/api\/profiles\/e\/preflight/, respond: PASS },
      {
        method: "POST",
        path: "/api/profiles/a/stop",
        respond: () => {
          order.push("stop:a");
          profiles = profiles.map((p) => (p.id === "a" ? { ...p, status: "stopped" } : p));
          return { ok: true };
        },
      },
      {
        method: "POST",
        path: "/api/profiles/e/launch",
        respond: () => {
          order.push("launch:e");
          profiles = profiles.map((p) => (p.id === "e" ? { ...p, status: "running", launch_mode: "manual" } : p));
          return { profile_id: "e", status: "running", runtime_mode: "native", viewer_mode: "native-window", launch_mode: "manual" };
        },
      },
    ]);

    fireEvent.click(screen.getByRole("button", { name: "打开「Etsy UK」" }));
    const dialog = await screen.findByRole("dialog", { name: "打开前检查" });
    expect(dialog).toHaveTextContent("检测到已有防检测窗口正在运行");
    const relayBtn = within(dialog).getByRole("button", { name: "先关闭「Amazon Seller #1」并接力打开" });
    expect(relayBtn).toBeInTheDocument();

    fireEvent.click(relayBtn);
    await waitFor(() => expect(order).toEqual(["stop:a", "launch:e"]));
    expect(calls(fetchMock, "POST", /\/api\/profiles\/a\/stop$/)).toHaveLength(1);
    expect(calls(fetchMock, "POST", /\/api\/profiles\/e\/launch$/)).toHaveLength(1);
    expect(await screen.findByText("已打开「Etsy UK」")).toBeInTheDocument();
    expect(screen.getByText(/已先关闭「Amazon Seller #1」释放并发座位/)).toBeInTheDocument();
  });

  it("explains relay launch in the error toast if the user clicks normal launch and hits the concurrency limit", async () => {
    profiles = [
      makeProfile({ ...AMAZON, status: "running", browser_engine: "cloakbrowser" }),
      makeProfile({ ...ETSY, status: "stopped", browser_engine: "cloakbrowser" }),
    ];
    await renderList([
      { path: /\/api\/profiles\/e\/preflight/, respond: PASS },
      {
        method: "POST",
        path: "/api/profiles/e/launch",
        status: 409,
        respond: { detail: "授权并发已满，请先关闭其他伪装画像" },
      },
    ]);

    fireEvent.click(screen.getByRole("button", { name: "打开「Etsy UK」" }));
    const dialog = await screen.findByRole("dialog", { name: "打开前检查" });
    fireEvent.click(within(dialog).getByRole("button", { name: "继续启动" }));

    expect(await screen.findByText("「Etsy UK」没能打开")).toBeInTheDocument();
    expect(screen.getByText(/当前「Amazon Seller #1」正在运行.*接力打开/)).toBeInTheDocument();
  });
});

describe("homepage inline name, exit proxy & IP rotation dashboard", () => {
  it("renames a profile directly inline on the homepage without opening the editor", async () => {
    const { fetchMock } = await renderList([
      {
        method: "PUT",
        path: "/api/profiles/a",
        respond: (body: unknown) => {
          const patch = body as { name: string };
          const updated = { ...AMAZON, name: patch.name };
          profiles = profiles.map((p) => (p.id === "a" ? updated : p));
          return updated;
        },
      },
    ], "/profiles?g=美国账号");

    fireEvent.click(screen.getByRole("button", { name: "修改「Amazon Seller #1」的名称" }));
    const input = screen.getByRole("textbox", { name: "「Amazon Seller #1」的名称" });
    fireEvent.change(input, { target: { value: "eoocc3@gmail.com 美国" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => {
      const puts = calls(fetchMock, "PUT", /\/api\/profiles\/a$/);
      expect(puts).toHaveLength(1);
      expect(bodyOf(puts[0])).toEqual({ name: "eoocc3@gmail.com 美国" });
    });
    expect(await screen.findByRole("row", { name: "eoocc3@gmail.com 美国" })).toBeInTheDocument();
  });

  it("opens proxy switcher by clicking the exit IP directly on the homepage and updates exit GeoIP immediately", async () => {
    const { fetchMock } = await renderList([
      {
        path: "/api/proxy-presets",
        respond: [{ id: "p-ca", name: "美国加州家宽", proxy: "socks5://ca:pw@107.127.25.30:1080", mode: "socks5", created_at: "2026-12-14", updated_at: "2026-12-14" }],
      },
      { path: "/api/relay-nodes", respond: [] },
      {
        method: "POST",
        path: "/api/profiles/a/switch-proxy",
        respond: (body: unknown) => {
          const req = body as { proxy: string; save_preset_name?: string };
          const updated = makeProfile({
            ...AMAZON,
            proxy: req.proxy,
            proxy_geo: { ip: "107.127.25.30", country: "United States", country_code: "US", region: "California", city: "San Jose" },
          });
          profiles = profiles.map((p) => (p.id === "a" ? updated : p));
          return {
            ok: true,
            applied_live: false,
            relaunched: false,
            was_reset: false,
            region_changed: false,
            requires_restart: false,
            proxy_geo: updated.proxy_geo,
            profile: updated,
          };
        },
      },
    ], "/profiles?g=美国账号");

    // Click the exit IP display itself right in the homepage row
    fireEvent.click(within(row("Amazon Seller #1")).getByText("203.0.113.24:1080"));
    const dialog = await screen.findByRole("dialog", { name: /切换代理 · Amazon Seller #1/ });

    // 1-click quick preset chip works directly
    fireEvent.click(await within(dialog).findByRole("button", { name: /美国加州家宽/ }));
    fireEvent.click(within(dialog).getByRole("button", { name: "保存代理" }));

    await waitFor(() => {
      const posts = calls(fetchMock, "POST", /\/api\/profiles\/a\/switch-proxy$/);
      expect(posts).toHaveLength(1);
      expect(bodyOf(posts[0])).toMatchObject({ proxy: "socks5://ca:pw@107.127.25.30:1080", proxy_id: "p-ca" });
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    const updatedRow = await screen.findByRole("row", { name: "Amazon Seller #1" });
    expect(await within(updatedRow).findByText("107.127.25.30")).toBeInTheDocument();
  });

  it("navigates to the dedicated IP rotation page on clicking 一键换 IP and only rotates after clicking 开始换 IP on that page", async () => {
    let rotateTriggered = false;
    const { fetchMock } = await renderList([
      {
        path: "/api/profiles/a/proxy-capabilities",
        respond: { proxy_id: "p1", name: "美国 SOCKS5", can_rotate_ip: true, shared: true, affected_profile_ids: ["a", "e"] },
      },
      {
        path: "/api/proxy-presets/p1/capabilities",
        respond: { proxy_id: "p1", name: "美国 SOCKS5", can_rotate_ip: true, shared: true, affected_profile_ids: ["a", "e"] },
      },
      {
        path: "/api/proxy-presets/p1/rotations",
        respond: [
          {
            id: "job-old",
            state: "verified",
            before_ip: "66.117.131.10",
            after_ip: "66.117.131.115",
          },
        ],
      },
      {
        method: "POST",
        path: "/api/proxy-presets/p1/rotate",
        respond: () => {
          rotateTriggered = true;
          return {
            id: "job-slow",
            state: "accepted_unverified",
            before_ip: "66.117.131.115",
            after_ip: "66.117.131.115",
            message: "换 IP 接口响应超时，实测当前出口仍为原 IP",
          };
        },
      },
      {
        method: "POST",
        path: "/api/proxy-rotations/job-slow/recheck",
        respond: {
          id: "job-slow",
          state: "verified",
          before_ip: "66.117.131.115",
          after_ip: "107.127.25.30",
          after_geo: { ip: "107.127.25.30", country: "United States", country_code: "US", city: "San Jose" },
          requires_reconnect: true,
        },
      },
    ], "/profiles?g=美国账号");

    // Step 1: Clicking "一键换 IP" enters the dedicated page WITHOUT triggering any rotation request
    fireEvent.click(within(row("Amazon Seller #1")).getByRole("button", { name: "一键换 IP「Amazon Seller #1」" }));
    expect(await screen.findByRole("heading", { name: "一键换 IP · Amazon Seller #1" })).toBeInTheDocument();
    expect(await screen.findByText("准备就绪 · 点击下方按钮才开始换 IP")).toBeInTheDocument();
    const startBtn = await screen.findByRole("button", { name: "开始换 IP" });
    await waitFor(() => expect(startBtn).not.toBeDisabled());
    expect(rotateTriggered).toBe(false);
    expect(calls(fetchMock, "POST", /\/api\/proxy-presets\/p1\/rotate$/)).toHaveLength(0);

    // Step 2: Only after clicking "开始换 IP" on the dedicated page does rotation start
    fireEvent.click(startBtn);
    expect(await screen.findByText("未切换成功 · 当前出口仍是原 IP")).toBeInTheDocument();
    expect(calls(fetchMock, "POST", /\/api\/proxy-presets\/p1\/rotate$/)).toHaveLength(1);

    // Step 3: Live recheck upgrades verdict to green success
    fireEvent.click(screen.getByRole("button", { name: "重新实测当前出口" }));
    expect(await screen.findByText("切换成功 · 新出口 IP 已生效")).toBeInTheDocument();
    expect(screen.getByText("已换新 ✓")).toBeInTheDocument();
    expect(calls(fetchMock, "POST", /\/api\/proxy-rotations\/job-slow\/recheck$/)).toHaveLength(1);
  });

  it("highlights the most recently opened and most recently modified rows with colored frames, badges, and top locator pills", async () => {
    profiles = [
      makeProfile({
        ...AMAZON,
        last_opened_at: "2026-12-14T10:15:00Z",
        last_edited_at: null,
      }),
      makeProfile({
        ...ETSY,
        last_opened_at: "2026-12-10T08:00:00Z",
        last_edited_at: "2026-12-14T10:20:00Z",
      }),
      TEMP,
    ];

    await renderList();

    // Homepage initially shows ungrouped Etsy UK & 临时甲; grouped Amazon Seller #1 stays in 美国账号
    expect(screen.queryByRole("row", { name: "Amazon Seller #1" })).not.toBeInTheDocument();
    const etsyRow = row("Etsy UK");
    const tempRow = row("临时甲");

    expect(etsyRow).toHaveAttribute("data-recent", "edited");
    expect(within(etsyRow).getByText("最近修改")).toBeInTheDocument();
    expect(tempRow).not.toHaveAttribute("data-recent");

    // Clicking "最近打开 · Amazon Seller #1" automatically switches into its "美国账号" group tab and focuses it
    fireEvent.click(screen.getByRole("button", { name: "最近打开 · Amazon Seller #1" }));
    const amazonRow = await screen.findByRole("row", { name: "Amazon Seller #1" });
    expect(amazonRow).toHaveAttribute("data-recent", "opened");
    expect(within(amazonRow).getByText("最近打开")).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: "Etsy UK" })).not.toBeInTheDocument();

    // Clicking "最近修改 · Etsy UK" jumps back to the 未分组 homepage
    fireEvent.click(screen.getByRole("button", { name: "最近修改 · Etsy UK" }));
    expect(await screen.findByRole("row", { name: "Etsy UK" })).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: "Amazon Seller #1" })).not.toBeInTheDocument();
  });

  it("displays real-time license seat status in the top bar and notifies when a cooling cloud seat becomes ready", async () => {
    let seatPayload = {
      tier: "free",
      plan: "free",
      active: 1,
      limit: 1,
      local_running: 0,
      local_headless: 0,
      releasing: true,
      can_open_now: false,
      state: "releasing_cloud",
      label: "云端名额释放中 1/1 · 自动检测中…",
      detail: "本地窗口已全部关闭，正在等待 CloakBrowser 云端归还名额。",
    };

    const { fetchMock } = await renderList([
      {
        path: /^\/api\/license\/seat/,
        respond: () => seatPayload,
      },
    ]);

    const releasingBtn = await screen.findByRole("button", { name: /云端名额释放中 1\/1/ });
    expect(releasingBtn).toHaveAttribute("data-seat-state", "releasing_cloud");

    // User clicks the indicator to immediately recheck after the cloud seat clears
    seatPayload = {
      ...seatPayload,
      active: 0,
      releasing: false,
      can_open_now: true,
      state: "ready",
      label: "名额空闲 0/1 · 可立即开窗",
      detail: "本地与云端授权名额均已空闲。",
    };
    fireEvent.click(releasingBtn);

    const readyBtn = await screen.findByRole("button", { name: /名额空闲 0\/1 · 可立即开窗/ });
    expect(readyBtn).toHaveAttribute("data-seat-state", "ready");
    expect(await screen.findByText("授权名额已释放")).toBeInTheDocument();
    expect(calls(fetchMock, "GET", /\/api\/license\/seat\?force=true$/)).toHaveLength(1);
  });

  it("marks seat-free browsers (145 open-source CloakBrowser, Apple WebKit, System Chrome) with an unmistakable 不占名额 badge on the homepage", async () => {
    profiles = [
      makeProfile({ ...AMAZON, id: "pro-158", name: "主力 Pro 号", group_name: "未分组", browser_engine: "cloakbrowser", kernel_version: "158.0.8127.36.1" }),
      makeProfile({ ...ETSY, id: "oss-145", name: "开源多开 145 号", browser_engine: "cloakbrowser", kernel_version: "145.0.7632.109.2" }),
      makeProfile({ id: "ios-wk", name: "苹果手机 WebKit 号", browser_engine: "auto", platform: "ios", device_profile: null, screen_width: 1920, screen_height: 1080 }),
      makeProfile({ id: "sys-ch", name: "系统 Chrome 辅助号", browser_engine: "system_chrome" }),
    ];

    await renderList();

    expect(within(row("主力 Pro 号")).queryByText("不占名额")).not.toBeInTheDocument();
    expect(row("主力 Pro 号")).not.toHaveAttribute("data-seat-free");
    expect(within(row("苹果手机 WebKit 号")).getByText("Apple WebKit")).toBeInTheDocument();
    expect(within(row("苹果手机 WebKit 号")).queryByText("稳定原生")).not.toBeInTheDocument();
    expect(within(row("苹果手机 WebKit 号")).getByText(/iPhone · 393 × 852/)).toBeInTheDocument();

    for (const freeName of ["开源多开 145 号", "苹果手机 WebKit 号", "系统 Chrome 辅助号"]) {
      const freeRow = row(freeName);
      expect(freeRow).toHaveAttribute("data-seat-free", "true");
      expect(within(freeRow).getByText("不占名额")).toBeInTheDocument();
    }

    // Searching "不占名额" filters straight down to the 3 seat-free browsers
    fireEvent.change(screen.getByRole("textbox", { name: "搜索环境" }), { target: { value: "不占名额" } });
    expect(screen.queryByRole("row", { name: "主力 Pro 号" })).not.toBeInTheDocument();
    expect(screen.getByRole("row", { name: "开源多开 145 号" })).toBeInTheDocument();
    expect(screen.getByRole("row", { name: "苹果手机 WebKit 号" })).toBeInTheDocument();
    expect(screen.getByRole("row", { name: "系统 Chrome 辅助号" })).toBeInTheDocument();
  });

  it("virtualizes large 217-row lists so only visible rows are mounted in the DOM and scrolling mounts deeper rows", async () => {
    profiles = Array.from({ length: 217 }, (_, idx) =>
      makeProfile({ id: `virt-${idx + 1}`, name: `账号-${idx + 1}` }),
    );
    const clientHeightSpy = vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(540);
    try {
      await renderList();
      const table = screen.getByRole("table", { name: "环境列表" });
      const scroller = table.parentElement as HTMLDivElement;

      const mountedInitial = table.querySelectorAll("tr[data-row]");
      expect(mountedInitial.length).toBeGreaterThanOrEqual(10);
      expect(mountedInitial.length).toBeLessThanOrEqual(22);
      expect(screen.getByRole("row", { name: "账号-1" })).toBeInTheDocument();
      expect(screen.queryByRole("row", { name: "账号-190" })).not.toBeInTheDocument();

      // Scroll down to row ~190 (190 * 54 = 10260px)
      Object.defineProperty(scroller, "scrollTop", { value: 9900, writable: true, configurable: true });
      fireEvent.scroll(scroller);

      expect(await screen.findByRole("row", { name: "账号-190" })).toBeInTheDocument();
      expect(screen.queryByRole("row", { name: "账号-1" })).not.toBeInTheDocument();
      expect(table.querySelectorAll("tr[data-row]").length).toBeLessThanOrEqual(22);
    } finally {
      clientHeightSpy.mockRestore();
    }
  });

  it("labels Apple WebKit accurately in PreflightDialog and FingerprintReportDialog instead of 系统 Chrome 原生", async () => {
    const iosStopped = makeProfile({
      id: "ios-preflight",
      name: "iPhone 16 测试机",
      platform: "ios",
      device_profile: "iphone_16",
      browser_engine: "webkit",
      status: "stopped",
    });
    const iosRunning = makeProfile({
      id: "ios-running",
      name: "iPhone 16 运行中",
      platform: "ios",
      device_profile: "iphone_16",
      browser_engine: "webkit",
      status: "running",
      launch_mode: "manual",
    });
    profiles = [iosStopped, iosRunning];
    await renderList([
      {
        path: /\/api\/profiles\/ios-preflight\/preflight/,
        respond: {
          status: "warning",
          browser_engine: "webkit",
          launch_mode: "manual",
          can_launch: true,
          issues: [{ severity: "warning", code: "macos_rosetta_mismatch", message: "检测到 Rosetta 2 运行环境" }],
          capabilities: { external_cdp: false, fingerprint_args: false, proxy_dns_policy: "proxy_host_resolver", tls_externally_verified: false },
        },
      },
      {
        path: /\/api\/profiles\/ios-running\/fingerprint-report/,
        respond: {
          profile_id: "ios-running",
          expected: { browser_engine: "webkit", launch_mode: "manual", external_cdp: false, locale: "en-US", timezone: "America/Los_Angeles" },
          collection: "passive",
          proxy_geo: null,
          network: { dns_externally_verified: false },
          analysis: { status: "pass", error_count: 0, warning_count: 0, issues: [] },
          raw: {},
        },
      },
    ]);

    openMenu(screen.getByRole("button", { name: "「iPhone 16 测试机」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "打开前检查" }));
    const dialog = await screen.findByRole("dialog", { name: "打开前检查" });
    expect(within(dialog).getByText(/Apple WebKit（Safari 真机引擎）/)).toBeInTheDocument();
    expect(within(dialog).getByText("Apple WebKit（iOS 模拟）")).toBeInTheDocument();
    expect(within(dialog).queryByText(/系统 Chrome 原生/)).not.toBeInTheDocument();
    expect(within(dialog).queryByText("本机真实硬件")).not.toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());

    openMenu(screen.getByRole("button", { name: "「iPhone 16 运行中」的更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "指纹自检" }));
    const report = await screen.findByRole("dialog", { name: "指纹自检 · iPhone 16 运行中" });
    expect(await within(report).findByText("Apple WebKit（Safari）")).toBeInTheDocument();
  });
});

describe("Windows host parity on homepage and nursery", () => {
  const WINDOWS_STATUS: MockRoute = {
    path: "/api/status",
    respond: { ...STATUS, host_os: "windows", host_screen: [1920, 1080] },
  };

  it("hides the macOS-only 手机版 / 产房分类 filter bar on /nursery when running on a Windows host with no iOS profiles", async () => {
    profiles = [
      makeProfile({
        id: "n-win-1",
        name: "Gmail Windows 产房-1",
        group_name: "Gmail 专用产房",
        platform: "windows",
        device_profile: "win_desktop_uhd_770_1080",
        screen_width: 1920,
        screen_height: 1080,
      }),
    ];
    const { container } = await renderList(
      [
        WINDOWS_STATUS,
        {
          path: "/api/profiles/n-win-1/warmup",
          respond: { enabled: false, daily_max: 1, targets: [], warming: false, runs: [] },
        },
      ],
      "/nursery",
    );

    expect(await screen.findByRole("heading", { name: "产房" })).toBeInTheDocument();
    expect(await screen.findByText("Gmail Windows 产房-1")).toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "产房分类" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /手机版/ })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "暖一轮「Gmail Windows 产房-1」" })).toBeInTheDocument();
    await expectNoAxeViolations(container);
  });

  it("renders ungrouped homepage isolation, 145 seat-free badge, recent activity pills, Windows device preset names, and Ctrl shortcuts cleanly on Windows", async () => {
    const platformSpy = vi.spyOn(window.navigator, "platform", "get").mockReturnValue("Win32");
    const uaSpy = vi
      .spyOn(window.navigator, "userAgent", "get")
      .mockReturnValue("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/145.0.0.0 Safari/537.36");
    try {
      expect(formatShortcut("mod+n")).toBe("Ctrl+N");
      expect(formatShortcut("mod+f")).toBe("Ctrl+F");

      profiles = [
        makeProfile({
          id: "win-pro",
          name: "Windows 主力店",
          group_name: "未分组",
          platform: "windows",
          device_profile: "win_desktop_uhd_770_1080",
          browser_engine: "cloakbrowser",
          kernel_version: "158.0.8127.36.1",
          fingerprint_options: { screen: "real", noise: false, portable_cookies: true },
          last_opened_at: "2026-12-16T12:00:00Z",
        }),
        makeProfile({
          id: "win-145",
          name: "Windows 145 多开号",
          group_name: "未分组",
          platform: "windows",
          device_profile: "win_laptop_iris_xe_1920",
          browser_engine: "cloakbrowser",
          kernel_version: "145.0.7632.109.2",
          screen_width: 1920,
          screen_height: 1200,
          last_opened_at: "2026-12-10T08:00:00Z",
          last_edited_at: "2026-12-16T14:00:00Z",
        }),
        makeProfile({
          id: "win-grouped",
          name: "美国专线店",
          group_name: "美国账号",
          platform: "windows",
          device_profile: "win_desktop_rtx_4060_1440",
        }),
      ];

      const { container } = await renderList([
        WINDOWS_STATUS,
        {
          path: /^\/api\/license\/seat/,
          respond: {
            tier: "free",
            plan: "free",
            active: 0,
            limit: 1,
            local_running: 0,
            local_headless: 0,
            releasing: false,
            can_open_now: true,
            state: "ready",
            label: "名额空闲 0/1 · 可立即开窗",
            detail: "本地与云端授权名额均已空闲。",
          },
        },
      ]);

      // Homepage shows ungrouped Windows profiles only; grouped profile stays in its group tab
      expect(screen.queryByRole("row", { name: "美国专线店" })).not.toBeInTheDocument();
      const proRow = row("Windows 主力店");
      const ossRow = row("Windows 145 多开号");

      // Human-readable Windows preset names + 跟随电脑屏幕
      expect(within(proRow).getByText("Windows 台式机 · Intel UHD 770 · 1920×1080")).toBeInTheDocument();
      expect(within(proRow).getByText("Windows · 跟随电脑屏幕 · 时区跟随 IP")).toBeInTheDocument();
      expect(proRow).toHaveAttribute("data-recent", "opened");
      expect(within(proRow).getByText("最近打开")).toBeInTheDocument();

      // 145 open-source CloakBrowser shows 不占名额 badge + 最近修改
      expect(ossRow).toHaveAttribute("data-seat-free", "true");
      expect(within(ossRow).getByText("不占名额")).toBeInTheDocument();
      expect(within(ossRow).getByText(/防检测浏览器 · 145 开源多开/)).toBeInTheDocument();
      expect(ossRow).toHaveAttribute("data-recent", "edited");
      expect(within(ossRow).getByText("最近修改")).toBeInTheDocument();

      // License seat indicator renders cleanly
      expect(await screen.findByRole("button", { name: /名额空闲 0\/1 · 可立即开窗/ })).toBeInTheDocument();

      await expectNoAxeViolations(container);
    } finally {
      platformSpy.mockRestore();
      uaSpy.mockRestore();
    }
  });
});
