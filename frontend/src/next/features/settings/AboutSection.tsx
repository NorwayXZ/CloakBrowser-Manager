import { useQueryClient } from "@tanstack/react-query";
import { Download, History, RefreshCw, X } from "lucide-react";
import { useState } from "react";
import { Badge, Banner, Button, buttonClass, IconButton, KeyValueList, ProgressBar, Section, Skeleton, useConfirm } from "../../ui";
import { LEGACY_PANEL_URL } from "../../app/nav";
import { page } from "../../shared/lib/page";
import { useManagerStatus } from "../app/api";
import { usePreferences } from "./preferences";
import { APP_UPDATE_ACTIVE, message, settingsApi, settingsKeys, useAppUpdate, useUpdateCheck, type AppUpdateState, type UpdateCheck } from "./api";
import { useRestartStalled } from "./updateWatcher";

function formatHostSystem(hostOS?: string | null, hostArch?: string | null): string {
  const arch = (hostArch ?? "").trim().toLowerCase();
  if (hostOS === "macos") {
    if (arch === "x86_64" || arch === "amd64" || arch === "x64") return "macOS (Intel x86_64)";
    if (arch === "arm64" || arch === "aarch64") return "macOS (Apple Silicon arm64)";
    return "macOS";
  }
  if (hostOS === "windows") return "Windows";
  return hostOS ?? "未知";
}

function parseVersionParts(version?: string | null): number[] | null {
  const match = (version ?? "").trim().match(/^v?(\d+(?:\.\d+)*)/);
  if (!match) return null;
  return match[1]!.split(".").map((part) => Number.parseInt(part, 10));
}

function isNewerVersion(after?: string | null, before?: string | null): boolean {
  const a = parseVersionParts(after);
  const b = parseVersionParts(before);
  if (!a || !b) return false;
  const width = Math.max(a.length, b.length);
  for (let i = 0; i < width; i += 1) {
    const av = a[i] ?? 0;
    const bv = b[i] ?? 0;
    if (av !== bv) return av > bv;
  }
  return false;
}

function downloadArchLabel(
  assetKeyword?: string | null,
  downloadUrl?: string | null,
  hostOS?: string | null,
  hostArch?: string | null,
): string | null {
  const kw = (assetKeyword ?? "").trim().toLowerCase();
  const url = (downloadUrl ?? "").trim().toLowerCase();
  if (kw.includes("x86_64") || url.includes("x86_64.dmg")) return "Intel x86_64";
  if (kw.includes("arm64") || url.includes("arm64.dmg")) return "Apple Silicon arm64";
  if (hostOS === "macos" && url.endsWith(".dmg")) {
    const arch = (hostArch ?? "").trim().toLowerCase();
    if (arch === "x86_64" || arch === "amd64" || arch === "x64") return "Intel x86_64";
    if (arch === "arm64" || arch === "aarch64") return "Apple Silicon arm64";
  }
  return null;
}

/** 设置 › 关于与更新: versions, the update check and the packaged app's one-click update. */
export function AboutSection() {
  const status = useManagerStatus();
  const packaged = Boolean(status.data?.app_version);

  return (
    <div className="flex flex-col gap-5">
      <Section id="about" title="关于">
        {status.isPending ? (
          <Skeleton className="h-16 w-full" />
        ) : (
          <div className="flex flex-col gap-3">
            <KeyValueList
              items={[
                { label: "Manager", value: status.data ? (status.data.app_version ? `v${status.data.app_version}` : "源码版（Git 安装）") : "读不到" },
                { label: "浏览器内核", value: <span className="font-mono">{status.data?.binary_version || "未下载"}</span> },
                { label: "这台电脑", value: formatHostSystem(status.data?.host_os, status.data?.host_arch) },
              ]}
            />
            {status.data?.rosetta && (
              <Banner tone="warning" title="当前正通过 Rosetta 2 运行 Intel 版本">
                这台 Apple Silicon Mac 当前运行的是 Intel（x86_64）安装包，会带来额外性能损耗。建议安装原生 Apple Silicon（arm64）DMG；一键更新也会自动为你下载原生 Apple Silicon 版本。
              </Banner>
            )}
          </div>
        )}
      </Section>
      {status.data && (
        <UpdateSection
          packaged={packaged}
          running={status.data.running_count}
          hostOS={status.data.host_os}
          hostArch={status.data.host_arch ?? null}
        />
      )}
      <LegacySwitch />
    </div>
  );
}

/** One release keeps the previous panel at /legacy/ as a way back. */
function LegacySwitch() {
  const confirm = useConfirm();
  const { setInterface } = usePreferences();
  const [busy, setBusy] = useState(false);

  const switchBack = async () => {
    const ok = await confirm({
      title: "切换回旧版界面？",
      description: "窗口会改用旧版界面，之后每次打开也是旧版，直到你在旧版里点“试用新界面”。数据和设置不受影响。",
      confirmLabel: "切换",
    });
    if (!ok) return;
    setBusy(true);
    try {
      await setInterface("legacy");
      page.assign(LEGACY_PANEL_URL);
    } catch {
      // The preference provider already told the user why it was not saved.
      setBusy(false);
    }
  };

  return (
    <Section id="interface" title="界面版本" description="新界面已经是默认界面。旧版界面只在这个版本里保留，用来应对新界面里遇到的问题；下个版本会删除。">
      <Button icon={<History className="h-4 w-4" />} loading={busy} disabled={busy} onClick={() => void switchBack()}>
        切换回旧版界面
      </Button>
    </Section>
  );
}

function UpdateSection({
  packaged,
  running,
  hostOS,
  hostArch,
}: {
  packaged: boolean;
  running: number;
  hostOS?: string | null;
  hostArch?: string | null;
}) {
  const queryClient = useQueryClient();
  const confirm = useConfirm();
  const check = useUpdateCheck();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const runCheck = async () => {
    if (running > 0) {
      const ok = await confirm({
        title: packaged ? "有浏览器正在运行，仍然检查更新？" : "有浏览器正在运行，仍然拉取更新？",
        description: packaged
          ? "检查时会顺便下载新内核；已经打开的浏览器要关掉重开才会用上。"
          : "会拉取新代码并重建面板，建议先关闭浏览器。",
        confirmLabel: "继续",
      });
      if (!ok) return;
    }
    setBusy(true);
    setError(null);
    queryClient.setQueryData(settingsKeys.updateCheck, null);
    try {
      const manager = await settingsApi.checkManager();
      let browser: UpdateCheck["browser"] = null;
      let browserError: string | null = null;
      try {
        browser = await settingsApi.updateBrowser();
      } catch (err) {
        browserError = message(err);
      }
      queryClient.setQueryData<UpdateCheck>(settingsKeys.updateCheck, { manager, browser, browserError });
      void queryClient.invalidateQueries({ queryKey: ["manager", "status"] });
      void queryClient.invalidateQueries({ queryKey: settingsKeys.kernel });
    } catch (err) {
      setError(message(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Section
      id="update"
      title="更新"
      description={
        packaged
          ? "检查 GitHub 上有没有新版本，同时检查并下载新的浏览器内核。"
          : "源码版：从 GitHub 拉取最新代码并重建面板，同时检查并下载新的浏览器内核。"
      }
      actions={
        <Button variant="primary" icon={<RefreshCw className="h-4 w-4" />} loading={busy} disabled={busy} onClick={() => void runCheck()}>
          {busy ? (packaged ? "检查中…" : "拉取中…") : packaged ? "检查更新" : "拉取更新"}
        </Button>
      }
    >
      <div className="flex flex-col gap-3">
        <AppUpdatePanel
          available={check.data?.manager.download_url && check.data.manager.asset_matched !== false ? (check.data.manager.after ?? null) : null}
          downloadUrl={check.data?.manager.download_url ?? null}
          running={running}
          hostOS={hostOS}
        />
        {error && <Banner tone="danger" title={packaged ? "检查更新失败" : "拉取更新失败"}>{error}</Banner>}
        {check.data && (
          <CheckResult
            result={check.data}
            hostOS={hostOS}
            hostArch={hostArch}
            onDismiss={() => queryClient.setQueryData(settingsKeys.updateCheck, null)}
          />
        )}
        {!check.data && !error && !busy && <p className="text-sm text-fg-2">还没有检查过。</p>}
      </div>
    </Section>
  );
}

/** Says what the check found, without claiming an upgrade that only needs a download or a restart. */
function CheckResult({
  result,
  hostOS,
  hostArch,
  onDismiss,
}: {
  result: UpdateCheck;
  hostOS?: string | null;
  hostArch?: string | null;
  onDismiss: () => void;
}) {
  const { manager, browser, browserError } = result;
  const isWindows = hostOS === "windows";
  const restart = manager.restart_required;
  const newerRelease = isNewerVersion(manager.after, manager.before);
  const assetMissing = !restart && !manager.updated && (manager.asset_matched === false || (newerRelease && !manager.download_url));
  const hasInstallableDownload = Boolean(manager.download_url) && !assetMissing;
  const checkFailed = !manager.download_url && !restart && !manager.updated && !assetMissing && manager.after === null;
  const managerMessage = isWindows
    ? manager.message?.replace(/打开后把新 App 拖到「应用程序」覆盖旧版即可/g, "运行下载的安装包即可覆盖升级")
    : manager.message;
  const title = assetMissing
    ? `发现新版本${manager.after ? ` ${manager.after}` : ""}，当前架构暂无对应安装包`
    : hasInstallableDownload
      ? `发现新版本${manager.after ? ` ${manager.after}` : ""}，需要下载安装`
      : restart || browser?.restart_required
        ? "已拉取更新，需要重启才生效"
        : manager.updated || browser?.updated
          ? "已更新"
          : checkFailed
            ? "未能连接 GitHub 检查新版本"
            : "已是最新";
  const tone = checkFailed || assetMissing ? "warning" : hasInstallableDownload || restart || browser?.restart_required ? "info" : "success";
  const archLabel = downloadArchLabel(manager.asset_keyword, manager.download_url, hostOS, hostArch);
  return (
    <Banner
      tone={tone}
      title={title}
      action={<IconButton label="关闭检查结果" size="sm" icon={<X className="h-4 w-4" />} onClick={onDismiss} />}
    >
      <div className="flex flex-col gap-2">
        <p className="whitespace-pre-line">{[managerMessage, browser?.message].filter(Boolean).join("\n")}</p>
        {assetMissing && <p className="font-medium text-fg">当前架构暂无对应安装包，请前往发布页查看。</p>}
        {browserError && <p className="text-danger">内核检查失败：{browserError}</p>}
        {browser && (
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs">
            <span>Wrapper：{browser.wrapper_version || "未知"}</span>
            <span>平台：{browser.platform || "未知"}</span>
            <span>已安装：{browser.installed_version || browser.available_version || "未知"}</span>
            <span className={browser.binary_verified ? "font-medium text-success" : "font-medium text-danger"}>内核：{browser.binary_verified ? "已验证" : "未验证"}</span>
          </div>
        )}
        {restart && (
          <p className="font-medium text-fg">
            {isWindows
              ? "请关闭当前终端里的 Manager，然后重新运行启动命令（如 python -m uvicorn backend.main:app --port 8080）。"
              : "请关闭当前终端里的 Manager，然后重新运行启动命令（或 ./bin/cloak restart）。"}
          </p>
        )}
        {!restart && browser?.restart_required && <p className="font-medium text-fg">请关闭正在运行的浏览器，重新打开后使用新内核。</p>}
        {manager.download_url && !manager.updated && (
          <a className={buttonClass("secondary", "sm")} href={manager.download_url} target="_blank" rel="noreferrer">
            <Download className="h-3.5 w-3.5" aria-hidden />
            {assetMissing ? "前往发布页查看" : archLabel ? `手动下载安装包（${archLabel}）` : "手动下载安装包"}
          </a>
        )}
      </div>
    </Banner>
  );
}

function percent(state: AppUpdateState): number | null {
  if (!state.total) return null;
  return Math.min(100, Math.round(((state.done ?? 0) / state.total) * 100));
}

/** The packaged app's one-click update: offer, progress, and the last result. */
function AppUpdatePanel({ available, downloadUrl, running, hostOS }: { available: string | null; downloadUrl: string | null; running: number; hostOS?: string | null }) {
  const isWindows = hostOS === "windows";
  const queryClient = useQueryClient();
  const confirm = useConfirm();
  const update = useAppUpdate();
  const stalled = useRestartStalled();
  const [error, setError] = useState<string | null>(null);
  const state = update.data;
  if (!state) return null;

  const start = async () => {
    if (running > 0 || !available) return;
    const ok = await confirm({
      title: `更新到 ${available}？`,
      description: "会先做一次完整备份，下载校验后应用自动退出并重启，期间面板会断开几十秒。",
      confirmLabel: "开始更新",
    });
    if (!ok) return;
    setError(null);
    try {
      queryClient.setQueryData(settingsKeys.appUpdate, await settingsApi.startAppUpdate());
    } catch (err) {
      setError(message(err));
    }
  };

  const dismiss = async () => {
    await settingsApi.dismissAppUpdate().catch(() => undefined);
    await update.refetch();
  };

  const manual = downloadUrl ? (
    <a className="underline" href={downloadUrl} target="_blank" rel="noreferrer">
      手动下载
    </a>
  ) : null;

  if (APP_UPDATE_ACTIVE.has(state.phase)) {
    const value = state.phase === "downloading" ? percent(state) : null;
    return (
      <div className="flex flex-col gap-2 rounded-md border border-accent/30 bg-accent-soft p-3" role="status">
        <div className="text-sm font-medium text-fg">
          {state.label ?? "正在更新"}
          {state.target ? `（${state.target}）` : ""}
          {value !== null ? ` ${value}%` : ""}
        </div>
        <ProgressBar value={value} label="更新进度" />
        {state.phase === "restarting" && (
          <p className="text-xs text-fg-2">
            {stalled
              ? isWindows
                ? "等了 3 分钟还没看到新版本。请从系统托盘确认应用是否在运行，必要时从开始菜单或桌面快捷方式重新打开。"
                : "等了 3 分钟还没看到新版本。请从菜单栏确认应用是否在运行，必要时手动重新打开。"
              : "应用正在退出并替换为新版本，新版本启动后这个页面会自动刷新。"}
          </p>
        )}
      </div>
    );
  }

  const result = state.last_result;
  return (
    <>
      {result && (
        <Banner
          tone={result.ok ? "success" : "danger"}
          title={result.ok ? `已更新到 ${result.to}` : `更新到 ${result.to} 没有成功，仍在使用 ${result.running}`}
          action={<IconButton label="关闭更新结果" size="sm" icon={<X className="h-4 w-4" />} onClick={() => void dismiss()} />}
        >
          {!result.ok && `${result.reason ? `原因：${result.reason}。` : ""}可以稍后再试，或手动下载安装包覆盖。`}
        </Banner>
      )}
      {available && state.supported && (
        <div className="flex flex-wrap items-center gap-3 rounded-md border border-info/30 bg-info-soft p-3 text-sm">
          <Download className="h-4 w-4 shrink-0 text-info" aria-hidden />
          <span className="font-medium text-fg">新版本 {available} 可以一键更新</span>
          <Button size="sm" variant="primary" disabled={running > 0} title={running > 0 ? "请先关闭所有浏览器" : undefined} onClick={() => void start()}>
            立即更新
          </Button>
          {running > 0 && <Badge tone="warning">请先关闭所有浏览器</Badge>}
          {manual && <span className="text-xs text-fg-2">{manual}</span>}
        </div>
      )}
      {(error || state.phase === "failed") && (
        <Banner tone="danger" title="更新没有完成">
          {error || state.error} {manual}
        </Banner>
      )}
    </>
  );
}
