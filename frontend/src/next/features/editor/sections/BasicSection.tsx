import { Download, FileDown, Plus } from "lucide-react";
import { forwardRef, useState } from "react";
import { Badge, Banner, Button, FormField, Hint, Input, Section, Segmented, Select, Textarea } from "../../../ui";
import type { ProfileGroup } from "../../profiles/types";
import { downloadCookieExport, editorApi, type KernelChoicesOverview } from "../api";
import { getDeviceProfileFamiliesForExactPlatform, getDeviceProfilesForExactPlatform, getDevicePlatformForHost, isIntelMacHost } from "../deviceProfiles";
import { ACCOUNT_PLATFORM_OPTIONS, defaultCookieDomain, normalizeFormEngine, platformLabel, selectedDevice } from "../model";
import type { CookieExportFormat, HostArch, HostOS } from "../types";
import type { Editor } from "../useEditor";

const COOKIE_FORMAT_LABELS = { json: "JSON", netscape: "Netscape", header: "Name=Value" } as const;

function message(error: unknown) {
  return error instanceof Error ? error.message : String(error);
}

export const BasicSection = forwardRef<HTMLInputElement, {
  editor: Editor;
  profileId: string | null;
  kernelVersion?: string | null;
  hasBeenOpened?: boolean;
  kernelChoices?: KernelChoicesOverview | null;
  groups: ProfileGroup[];
  hostOS: HostOS | null;
  hostArch?: HostArch | null;
  webkitIosSupported?: boolean | null;
  webkitIosReason?: string | null;
  nameError: string | null;
  onNameChange: () => void;
  /** The Mac device the kernel builds from this seed, once a launch has seen it. */
  seedDeviceLabel?: string | null;
  seedDeviceApplies?: boolean | null;
}>(function BasicSection({ editor, profileId, kernelVersion, hasBeenOpened = false, kernelChoices = null, groups, hostOS, hostArch = null, webkitIosSupported = null, webkitIosReason = null, nameError, onNameChange, seedDeviceLabel, seedDeviceApplies = null }, nameRef) {
  const { form, set } = editor;
  const ios = form.platform === "ios";
  const legacyIosChromium = ios && form.browser_engine === "cloakbrowser";
  const engine = ios ? (legacyIosChromium ? "cloakbrowser" : "webkit") : normalizeFormEngine(form.browser_engine);
  const platform = getDevicePlatformForHost(hostOS);
  const selectedPlatform = ios ? "ios" : platform;
  const presets = getDeviceProfilesForExactPlatform(selectedPlatform, hostArch);
  const families = getDeviceProfileFamiliesForExactPlatform(selectedPlatform, hostArch);
  const device = selectedDevice(form, hostOS, hostArch);
  // On a Mac the kernel derives a whole Mac device from the seed and
  // ignores the template picked here.
  const seedDerived = hostOS === "macos" && platform === "macos" && engine === "cloakbrowser" && !ios && seedDeviceApplies !== false;
  const intelMac = hostOS === "macos" && isIntelMacHost(hostArch);

  return (
    <Section id="form-basic" title="基础设置" description="名称、分组、账号平台只用于管理；浏览器、设备型号、User-Agent、Cookie 和启动页面会影响实际打开的浏览器。">
      <div className="grid max-w-form grid-cols-1 gap-4 md:grid-cols-1">
        <FormField label="名称" required error={nameError ?? undefined} description="只用于你自己识别这个环境，不会写进网页指纹。" >
          <Input
            ref={nameRef}
            value={form.name}
            placeholder="例如 Amazon Seller #1"
            onChange={(event) => {
              set("name", event.target.value);
              onNameChange();
            }}
          />
        </FormField>
        <FormField label="分组" description="新增分组在环境列表左侧的分组栏里。">
          <Select value={form.group_name || "未分组"} onChange={(event) => set("group_name", event.target.value)}>
            <option value="未分组">未分组</option>
            {groups.filter((group) => group.name !== "未分组").map((group) => (
              <option key={group.id} value={group.name}>
                {group.name}
              </option>
            ))}
          </Select>
        </FormField>
        <FormField label="账号平台" description="在列表里显示这个环境对应哪个平台的账号，可以从建议里选，也可以自己写。">
          <Input list="account-platform-options" value={form.account_platform ?? ""} placeholder="例如 阿里云 / Amazon" onChange={(event) => set("account_platform", event.target.value || null)} />
        </FormField>
        <datalist id="account-platform-options">
          {ACCOUNT_PLATFORM_OPTIONS.map((option) => (
            <option key={option} value={option} />
          ))}
        </datalist>
        <FormField
          label="操作系统"
          description={
            platform === "macos"
              ? ios
                ? "已切换到 iPhone 手机浏览器环境：默认采用真正的苹果 WebKit（Safari 同源 JavaScriptCore 内核），下方均为手机专属配置。"
                : "当前为 Mac 桌面浏览器环境；需要手机环境时直接切到「iOS（iPhone 手机）」，下方会自动切换为全套手机配置。"
              : "按当前电脑锁定：只提供同系统的设备型号，避免跨系统设备型号互相矛盾。"
          }
        >
          {platform === "macos" ? (
            <Segmented
              label="操作系统"
              value={ios ? "ios" : "macos"}
              options={[
                ["macos", "macOS（电脑）"],
                ["ios", "iOS（iPhone 手机）"],
              ]}
              onChange={(next) => editor.changePlatform(next)}
            />
          ) : (
            <span className="inline-flex h-8 w-fit items-center rounded border border-border bg-surface-2 px-2.5 text-sm text-fg">{platformLabel(platform)}</span>
          )}
        </FormField>
        <FormField
          label="浏览器"
          description={
            <Hint>
              {engine === "webkit"
                ? "使用真正的苹果 WebKit（JavaScriptCore + Safari 渲染与网络栈），底层引擎、屏幕媒体查询、触摸和 Apple GPU 均与真 iPhone Safari 同源，且不占用防检测浏览器授权名额；首次启动若本机未缓存会自动下载。"
                : engine === "system_chrome"
                  ? "日常启动始终不打开外部 CDP。系统 Chrome 会使用语言参数和进程时区，但能否完整生效由本机 Chrome 决定，启动自检会如实报告。"
                  : ios
                    ? "当前旧配置使用 Chromium 内核模拟 iPhone 外观，深度检测能识别出 Chrome 引擎且占用授权名额；建议立即切回 Apple WebKit。"
                    : kernelVersion
                      ? `当前环境已固定绑定内核 ${kernelVersion}（新建环境跟最新内核，老环境始终保持原内核，保护已登录 Cookie 与指纹不变）。`
                      : "日常启动直接运行 CloakBrowser 二进制，不打开外部 CDP；首次打开后会自动固定当前内核版本，后续更新内核不会影响老环境。"}
            </Hint>
          }
        >
          <Select value={engine} onChange={(event) => editor.changeEngine(event.target.value as "system_chrome" | "cloakbrowser" | "webkit")}>
            {ios ? (
              legacyIosChromium ? (
                <>
                  <option value="webkit">Apple WebKit（Safari 真机引擎 · 不占名额）</option>
                  <option value="cloakbrowser">Chromium 仅外观（易穿帮且占名额，建议切回 Apple WebKit）</option>
                </>
              ) : (
                <option value="webkit">Apple WebKit（Safari 真机引擎 · 不占名额）</option>
              )
            ) : (
              <>
                <option value="system_chrome">稳定原生（系统 Chrome）</option>
                <option value="cloakbrowser">防检测浏览器（CloakBrowser）</option>
              </>
            )}
          </Select>
          {legacyIosChromium && (
            <Banner
              tone="warning"
              title="旧版 Chromium 仅外观模式风险提示"
              action={
                <Button size="sm" variant="primary" onClick={() => editor.changeEngine("webkit")}>
                  一键切回 Apple WebKit
                </Button>
              }
            >
              该 iPhone 环境当前仍使用 Chromium 内核模拟外观，会暴露 V8 / Blink / Chrome TLS 指纹且占用 1 个 Pro 授权名额；建议切回 Apple WebKit（Safari 真机引擎 · 不占名额）。
            </Banner>
          )}
          {ios && webkitIosSupported === false && (
            <Banner tone="warning" title="当前 macOS 版本不支持 Apple WebKit 手机引擎">
              {webkitIosReason || "iPhone 手机环境需要 macOS 14（Sonoma）及以上版本才能运行真正的 Apple WebKit 内核；当前系统版本过低，启动会被阻止。"}
            </Banner>
          )}
        </FormField>
        {engine === "cloakbrowser" && !ios && (
          <KernelVersionPicker
            selectedVersion={form.kernel_version ?? ""}
            lockedVersion={hasBeenOpened ? (kernelVersion || form.kernel_version || null) : null}
            kernelChoices={kernelChoices}
            onChange={(next) => editor.changeKernelVersion(next || null)}
          />
        )}
        <FormField
          label="设备型号"
          description={
            ios
              ? "选择具体的 iPhone 手机型号，屏幕尺寸、像素密度与手机硬件标识会同步切换。"
              : seedDerived
                ? `在这台${intelMac ? " Intel " : " "}Mac 上，内核按稳定种子生成整套 Mac 设备（GPU、核心数、内存），这里的选择只作记录、不会生效。网站实际看到：${seedDeviceLabel ?? "首次打开后显示"}。`
                : "一键套用同平台的屏幕、CPU、GPU 组合；稳定原生下主要用作记录，防检测浏览器会写入可控参数。"
          }
        >
          <Select value={device.id} onChange={(event) => editor.changeDevice(event.target.value)}>
            {families.map((family) => (
              <optgroup key={family} label={family}>
                {presets.filter((preset) => preset.family === family).map((preset) => (
                  <option key={preset.id} value={preset.id}>
                    {preset.name}
                  </option>
                ))}
              </optgroup>
            ))}
          </Select>
        </FormField>
        <FormField
          label="User-Agent"
          description={
            ios
              ? "默认已填入真实 iPhone iOS Safari 标识，建议保持默认不要手改；改成桌面浏览器标识会被拦截。"
              : "建议留空，跟随真实浏览器；手动改错版本、系统或架构，反而会和真实能力对不上。"
          }
        >
          <Input mono className="text-xs" value={form.user_agent ?? ""} placeholder={ios ? "跟随所选 iPhone 机型" : "留空则跟随真实浏览器"} onChange={(event) => set("user_agent", event.target.value || null)} />
        </FormField>
        <FormField label="启动页面"  description="没有恢复上次的标签页时打开这些网址；留空会打开本地的 IP、时间、语言自检页。">
          <Textarea
            mono
            rows={3}
            className="text-xs"
            spellCheck={false}
            value={editor.state.startupUrlsText}
            placeholder={"每行一个网址，例如：\nhttps://ip.skk.moe/\nhttps://pixelscan.net/fingerprint-check"}
            onChange={(event) => editor.setStartupUrlsText(event.target.value)}
          />
        </FormField>
        <div >
          <CookieField editor={editor} profileId={profileId} />
        </div>
        <FormField label="备注"  description="只保存在 Manager 里，记录账号用途、注意事项或代理来源。">
          <Textarea rows={3} value={form.notes ?? ""} placeholder="可选，写一些这个环境的用途…" onChange={(event) => set("notes", event.target.value || null)} />
        </FormField>
      </div>
    </Section>
  );
});

type Notice = { tone: "success" | "danger"; text: string } | null;

function CookieField({ editor, profileId }: { editor: Editor; profileId: string | null }) {
  const { form, set } = editor;
  const [merge, setMerge] = useState<{ text: string; domain: string } | null>(null);
  const [merging, setMerging] = useState(false);
  const [mergeNotice, setMergeNotice] = useState<Notice>(null);
  const [busy, setBusy] = useState<"pull" | "export" | null>(null);
  const [notice, setNotice] = useState<Notice>(null);
  const [format, setFormat] = useState<CookieExportFormat>("json");

  const pull = async () => {
    if (!profileId) return;
    setBusy("pull");
    setNotice(null);
    try {
      const result = await editorApi.pullCookies(profileId);
      set("cookies_json", result.cookies_json);
      setNotice({
        tone: "success",
        text: result.count > 0 ? `已从浏览器导回 ${result.count} 条 Cookie，已填入上方文本框；点保存后写入配置` : "浏览器里目前没有 Cookie",
      });
    } catch (error) {
      setNotice({ tone: "danger", text: message(error) });
    } finally {
      setBusy(null);
    }
  };

  const exportFile = async () => {
    if (!profileId) return;
    setBusy("export");
    setNotice(null);
    try {
      const safeName = (form.name || "profile").replace(/[^\w\- ]+/g, "_").trim() || "profile";
      await downloadCookieExport(profileId, format, `${safeName}-cookies.${format === "json" ? "json" : "txt"}`);
      setNotice({ tone: "success", text: "Cookie 文件已开始下载" });
    } catch (error) {
      setNotice({ tone: "danger", text: message(error) });
    } finally {
      setBusy(null);
    }
  };

  const runMerge = async () => {
    if (!merge) return;
    setMerging(true);
    setMergeNotice(null);
    try {
      const result = await editorApi.mergeCookies(merge.text, form.cookies_json ?? null, merge.domain.trim() || null);
      set("cookies_json", result.cookies_json);
      setMerge({ text: "", domain: merge.domain });
      setMergeNotice({ tone: "success", text: `已合并 ${result.added} 条（${COOKIE_FORMAT_LABELS[result.format]}），现在共 ${result.total} 条` });
    } catch (error) {
      setMergeNotice({ tone: "danger", text: message(error) });
    } finally {
      setMerging(false);
    }
  };

  return (
    <div className="flex flex-col gap-2">
      <FormField
        label="Cookie"
        description={
          <Hint>
            Cookie 随配置保存；日常启动通过环境专用的本地扩展导入一次，调试启动通过浏览器上下文导入，之后由同一个用户数据目录保存登录状态。浏览器里新产生的 Cookie 不会自动出现在这里，可以用“从浏览器导回 Cookie”读回（浏览器需要正在运行）。
          </Hint>
        }
      >
        <Textarea
          mono
          rows={4}
          className="text-xs"
          spellCheck={false}
          value={form.cookies_json ?? ""}
          placeholder={"支持 JSON、Netscape（cookies.txt）格式，保存时自动转成 JSON。\nName=Value 格式要指定网站，请用下面的「合并 Cookie」。"}
          onChange={(event) => set("cookies_json", event.target.value || null)}
        />
      </FormField>
      <div className="flex flex-wrap items-center gap-2">
        <Button
          size="sm"
          icon={<Plus className="h-3.5 w-3.5" />}
          aria-expanded={merge !== null}
          onClick={() => {
            setMerge((current) => (current ? null : { text: "", domain: defaultCookieDomain(form) }));
            setMergeNotice(null);
          }}
        >
          合并 Cookie
        </Button>
        {profileId && (
          <>
            <Button size="sm" icon={<Download className="h-3.5 w-3.5" />} loading={busy === "pull"} disabled={busy !== null} onClick={() => void pull()}>
              从浏览器导回 Cookie
            </Button>
            <span className="ml-auto flex items-center gap-2">
              <Select aria-label="导出格式" className="w-44" value={format} onChange={(event) => setFormat(event.target.value as CookieExportFormat)}>
                <option value="json">Cookie-Editor JSON</option>
                <option value="netscape">cookies.txt</option>
              </Select>
              <Button size="sm" icon={<FileDown className="h-3.5 w-3.5" />} loading={busy === "export"} disabled={busy !== null} onClick={() => void exportFile()}>
                导出 Cookie
              </Button>
            </span>
          </>
        )}
      </div>
      {notice && <p className={notice.tone === "danger" ? "text-sm text-danger" : "text-sm text-success"} role={notice.tone === "danger" ? "alert" : "status"}>{notice.text}</p>}
      {merge && (
        <div className="flex flex-col gap-2 rounded-md border border-border bg-surface-2 p-3">
          <Textarea
            mono
            rows={3}
            className="text-xs"
            spellCheck={false}
            aria-label="要合并的 Cookie"
            value={merge.text}
            placeholder="粘贴要加进来的 Cookie：JSON、Netscape 或 Name=Value（如 sid=abc; lang=zh）"
            onChange={(event) => {
              setMerge({ ...merge, text: event.target.value });
              setMergeNotice(null);
            }}
          />
          <div className="flex flex-wrap items-center gap-2">
            <Input className="w-64" aria-label="Cookie 所属网站" value={merge.domain} placeholder="网站域名（Name=Value 格式必填）" onChange={(event) => setMerge({ ...merge, domain: event.target.value })} />
            <Button size="sm" variant="primary" loading={merging} disabled={!merge.text.trim()} onClick={() => void runMerge()}>
              合并
            </Button>
          </div>
          {mergeNotice &&
            (mergeNotice.tone === "danger" ? <Banner tone="danger">{mergeNotice.text}</Banner> : <p className="text-sm text-success" role="status">{mergeNotice.text}</p>)}
          <p className="text-xs text-fg-3">同一网站、路径和名称的 Cookie 会被新的替换，其余保留。</p>
        </div>
      )}
    </div>
  );
}

function compareKernelVersions(a: string, b: string): number {
  const pa = a.split(".").map((part) => Number.parseInt(part, 10) || 0);
  const pb = b.split(".").map((part) => Number.parseInt(part, 10) || 0);
  const len = Math.max(pa.length, pb.length);
  for (let i = 0; i < len; i += 1) {
    const diff = (pa[i] ?? 0) - (pb[i] ?? 0);
    if (diff !== 0) return diff;
  }
  return 0;
}

function KernelVersionPicker({
  selectedVersion,
  lockedVersion,
  kernelChoices,
  onChange,
}: {
  selectedVersion: string;
  lockedVersion: string | null;
  kernelChoices: KernelChoicesOverview | null;
  onChange: (version: string) => void;
}) {
  const installed = kernelChoices?.installed_kernels ?? [];
  const openSourceKernels = installed.filter((k) => !k.pro);
  const proKernels = [...installed.filter((k) => k.pro)].sort((a, b) => compareKernelVersions(b.version, a.version));
  const defaultActiveVer = kernelChoices?.version || installed.find((k) => k.in_use)?.version || "";
  const isFreeTier = kernelChoices?.license?.tier === "free";

  if (lockedVersion) {
    const matched = installed.find((k) => k.version === lockedVersion);
    const isOss = matched ? !matched.pro : Number.parseInt(lockedVersion, 10) > 0 && Number.parseInt(lockedVersion, 10) < 150;
    const newestPro = proKernels[0] ?? null;
    const canUpgradePro = !isOss && newestPro !== null && compareKernelVersions(newestPro.version, lockedVersion) > 0;
    const pendingUpgrade =
      canUpgradePro &&
      selectedVersion !== "" &&
      selectedVersion !== lockedVersion &&
      compareKernelVersions(selectedVersion, lockedVersion) > 0;

    return (
      <FormField
        label="防检测内核版本"
        description={
          canUpgradePro
            ? "已打开的环境默认固定原内核（禁止降级以防 Cookie 损坏）。若旧版 Pro 内核已被官方停用导致启动报 78，可升级到新版 Pro 内核，所有登录态与 Cookie 会完整保留。"
            : "已经打开使用过的环境会固定原内核版本，防止跨版本降级导致已登录 Cookie 失效或指纹突变。"
        }
      >
        <div className="flex flex-wrap items-center gap-2 rounded-md border border-border bg-surface-2 px-3 py-2 text-xs text-fg">
          {pendingUpgrade ? (
            <>
              <span className="font-mono text-fg-3 line-through">{lockedVersion}</span>
              <span aria-hidden className="text-fg-3">→</span>
              <span className="font-mono font-semibold text-success">{selectedVersion}</span>
              <Badge tone="success">保存后升级到新版 Pro（保留登录态与 Cookie）</Badge>
              <Button type="button" size="sm" variant="ghost" onClick={() => onChange(lockedVersion)}>
                恢复原版本
              </Button>
            </>
          ) : (
            <>
              <span className="font-mono font-semibold">{lockedVersion}</span>
              <Badge tone={isOss ? "success" : "info"}>
                {isOss ? "开源免授权 · 不占名额 · 可无限多开" : "Pro 授权内核 · 已锁定保护"}
              </Badge>
              {canUpgradePro && newestPro && (
                <Button type="button" size="sm" variant="primary" onClick={() => onChange(newestPro.version)}>
                  {`升级到 ${newestPro.version}`}
                </Button>
              )}
            </>
          )}
        </div>
      </FormField>
    );
  }

  if (installed.length === 0 && !selectedVersion) {
    return null;
  }

  const primaryOss = openSourceKernels[0] ?? null;
  const selectedMatched = installed.find((k) => k.version === selectedVersion);
  const selectedIsOss =
    selectedVersion !== "" &&
    (selectedMatched ? !selectedMatched.pro : Number.parseInt(selectedVersion, 10) > 0 && Number.parseInt(selectedVersion, 10) < 150);

  return (
    <FormField
      label="防检测内核版本"
      description={
        selectedIsOss
          ? `已选开源免授权内核 ${selectedVersion}：完全不走授权码校验，不占用免费版那 1 个并发名额，可同时无限多开多个窗口（甚至可与 Pro 窗口同时并排打开）。`
          : primaryOss
            ? `默认跟随最新 Pro 内核${isFreeTier ? "（免费授权同时限开 1 窗）" : ""}；如果你想同时多开多个窗口、不占授权名额，可直接切到本机已安装的 ${primaryOss.version} 开源版内核。`
            : "新建环境在首次打开前可指定本机已安装的内核版本；首次打开后会自动固定以保护登录状态。"
      }
    >
      <div className="flex flex-col gap-2">
        <Select
          aria-label="防检测内核版本"
          value={selectedVersion}
          onChange={(event) => onChange(event.target.value)}
        >
          <option value="">
            {defaultActiveVer
              ? `跟随当前默认最新内核（${defaultActiveVer}${isFreeTier ? " · Pro 免费授权限同时 1 窗" : ""}）`
              : "跟随当前默认最新内核"}
          </option>
          {openSourceKernels.map((k) => (
            <option key={k.name} value={k.version}>
              {`${k.version}（开源免授权版 · 不占名额 · 可无限同时多开 ★）`}
            </option>
          ))}
          {proKernels
            .filter((k) => k.version !== defaultActiveVer)
            .map((k) => (
              <option key={k.name} value={k.version}>
                {`${k.version}（历史 Pro 内核 · 共享授权名额）`}
              </option>
            ))}
          {selectedVersion && !installed.some((k) => k.version === selectedVersion) && (
            <option value={selectedVersion}>{selectedVersion}</option>
          )}
        </Select>
        {primaryOss && selectedVersion !== primaryOss.version && (
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => onChange(primaryOss.version)}
              className="inline-flex items-center gap-1.5 rounded-full border border-success/45 bg-success-soft/80 px-2.5 py-1 text-xs font-medium text-success transition-colors hover:border-success hover:bg-success-soft"
            >
              <span>{`一键选用 ${primaryOss.version} 开源内核（免授权 · 不限同时多开）`}</span>
            </button>
          </div>
        )}
      </div>
    </FormField>
  );
}
