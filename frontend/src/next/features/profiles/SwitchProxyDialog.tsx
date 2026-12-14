import { ArrowLeftRight, RotateCcw, Wifi } from "lucide-react";
import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { cn } from "../../shared/lib/cn";
import { maskProxy } from "../../shared/lib/mask";
import { Banner, Button, Dialog, FormField, Input, Segmented, Select, Textarea, useToast } from "../../ui";
import { editorApi, editorKeys, useProxyPresets } from "../editor/api";
import { parseProxy, proxyFromParts, type ProxyKind, type ProxyParts, type ProxyScheme } from "../editor/model";
import { IpQualityPanel } from "../editor/sections/ProxySection";
import type { ProxyTestResult } from "../editor/types";
import { RelayRouteFields } from "../proxies/RelayRouteFields";
import { profileKeys, profilesApi } from "./api";
import { isRunning, locationText, proxyHost } from "./format";
import type { Profile } from "./types";

function initialParts(raw?: string | null): ProxyParts {
  const parsed = parseProxy(raw);
  if (parsed.kind === "none") {
    return { ...parsed, scheme: "socks5" };
  }
  return parsed;
}

export function SwitchProxyDialog({ profile, onClose }: { profile: Profile; onClose: () => void }) {
  const toast = useToast();
  const queryClient = useQueryClient();
  const presetsQuery = useProxyPresets();
  const presets = presetsQuery.data ?? [];

  const [parts, setParts] = useState<ProxyParts>(() => initialParts(profile.proxy));
  const [proxyId, setProxyId] = useState<string | null>(profile.proxy_id ?? null);
  const [routeMode, setRouteMode] = useState<"direct" | "relay">(profile.proxy_connection_mode ?? "direct");
  const [relayId, setRelayId] = useState<string | null>(profile.relay_id ?? null);
  const [testing, setTesting] = useState(false);
  const [saving, setSaving] = useState(false);
  const [submittingReset, setSubmittingReset] = useState(false);
  const [confirmingReset, setConfirmingReset] = useState(false);
  const [savePresetName, setSavePresetName] = useState("");
  const [testResult, setTestResult] = useState<ProxyTestResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  const running = isRunning(profile);
  const nextProxy = proxyFromParts(parts);
  const needsAddress = parts.kind !== "none" && !nextProxy;
  const hasHistoryBinding = Boolean(
    profile.has_google_session_binding || (profile.google_account_count ?? 0) > 0 || profile.last_opened_at,
  );

  const testVerdict = testResult?.ip_quality?.verdict;
  const testSummaryBoxClass =
    testVerdict === "flagged"
      ? "border-danger/30 bg-danger-soft"
      : testVerdict === "suspicious" || testResult?.rotating_ip
        ? "border-warning/30 bg-warning-soft"
        : testVerdict === "unknown"
          ? "border-border bg-surface-2"
          : "border-success/30 bg-success-soft";

  const updateParts = (next: ProxyParts) => {
    setParts(next);
    setProxyId(null);
    if (next.kind !== "custom" || next.scheme !== "socks5") {
      setRouteMode("direct");
      setRelayId(null);
    }
    setTestResult(null);
    setError(null);
  };

  const onHostChange = (value: string) => {
    const trimmed = value.trim();
    // Allow pasting full socks5://user:pass@host:port or host:port:user:pass straight into Host
    if (trimmed.includes("://") || trimmed.split(":").length >= 2) {
      const parsed = parseProxy(trimmed);
      if (parsed.kind === "xray") {
        updateParts(parsed);
        return;
      }
      if (parsed.kind === "custom" && parsed.host && parsed.port) {
        updateParts({
          ...parsed,
          scheme: trimmed.includes("://") ? parsed.scheme : parts.scheme,
        });
        return;
      }
    }
    updateParts({ ...parts, host: value });
  };

  const selectPreset = (selectedId: string) => {
    const preset = presets.find((item) => item.id === selectedId);
    if (!preset) return;
    const parsed = parseProxy(preset.proxy);
    setParts(parsed);
    setProxyId(preset.id);
    setSavePresetName("");
    if (!preset.proxy.toLowerCase().startsWith("socks5://")) {
      setRouteMode("direct");
      setRelayId(null);
    }
    setTestResult(null);
    setError(null);
  };

  const checkProxy = async () => {
    if (needsAddress) {
      setError("请先填写完整的代理主机和端口");
      return;
    }
    setTesting(true);
    setError(null);
    setTestResult(null);
    try {
      const res = await editorApi.testProxy(
        nextProxy,
        routeMode === "relay" ? { proxy_connection_mode: "relay", relay_id: relayId } : undefined,
      );
      setTestResult(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "代理测试失败");
    } finally {
      setTesting(false);
    }
  };

  const submit = async (resetIdentity = false) => {
    if (saving) return;
    if (needsAddress) {
      setError("请先填写完整的代理主机和端口");
      return;
    }
    setSaving(true);
    setSubmittingReset(resetIdentity);
    setError(null);
    try {
      const trimmedPresetName = !proxyId && nextProxy ? savePresetName.trim() || null : null;
      const res = await profilesApi.switchProxy(profile.id, {
        proxy: nextProxy,
        proxy_id: proxyId,
        proxy_connection_mode: routeMode,
        relay_id: routeMode === "relay" ? relayId : null,
        reset_identity: resetIdentity,
        ...(trimmedPresetName ? { save_preset_name: trimmedPresetName } : {}),
      });
      queryClient.setQueryData<Profile[]>(profileKeys.list, (list) =>
        list ? list.map((p) => (p.id === res.profile.id ? res.profile : p)) : list,
      );
      void queryClient.invalidateQueries({ queryKey: profileKeys.list });
      if (trimmedPresetName) {
        void queryClient.invalidateQueries({ queryKey: editorKeys.proxyPresets });
      }

      const exitSummary = [res.proxy_geo?.country, res.proxy_geo?.ip].filter(Boolean).join(" · ");
      if (res.was_reset) {
        toast.show({
          tone: "success",
          title: `已换代理并重置「${profile.name}」为全新环境`,
          description: exitSummary
            ? `新出口 ${exitSummary} —— 旧 Cookie 与设备指纹已清空，可安全登录新账号。`
            : "旧 Cookie 与设备指纹已清空，可安全登录新账号。",
        });
      } else if (res.relaunched) {
        toast.show({
          tone: "success",
          title: `已切换代理并同步「${profile.name}」指纹`,
          description: exitSummary
            ? `窗口已用新出口（${exitSummary}）同步 WebRTC / 时区并重开。`
            : "窗口已用新出口同步 WebRTC / 时区并重开。",
        });
      } else if (res.applied_live) {
        toast.show({
          tone: "success",
          title: `已切换「${profile.name}」代理`,
          description: exitSummary ? `同出口（${exitSummary}）免重启生效。` : "同出口免重启生效。",
        });
      } else if (res.requires_restart) {
        toast.show({
          tone: "info",
          title: `已保存「${profile.name}」的新代理`,
          description: "重新打开浏览器后将以新代理同步 WebRTC 与时区。",
        });
      } else {
        toast.show({
          tone: "success",
          title: `已更新「${profile.name}」的代理`,
          description: exitSummary
            ? `新出口 ${exitSummary}`
            : nextProxy
              ? maskProxy(nextProxy)
              : "已改为直连",
        });
      }
      onClose();
    } catch (err) {
      setError(err instanceof Error && err.message ? err.message : "切换代理失败，请检查代理是否可用");
    } finally {
      setSaving(false);
      setSubmittingReset(false);
    }
  };

  return (
    <Dialog
      open
      dismissible={!saving}
      onOpenChange={(open) => !open && !saving && onClose()}
      title={`切换代理 · ${profile.name}`}
      description={`当前出口：${proxyHost(profile)}（${locationText(profile)}）`}
      footer={
        <div className="flex w-full flex-col gap-2.5">
          {confirmingReset && (
            <div
              role="alert"
              className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-danger/30 bg-danger-soft px-3 py-2 text-xs text-fg"
            >
              <span>确认清空当前浏览器全部历史 Cookie、登录态并换新硬件指纹种子？此操作不可撤销。</span>
              <div className="flex items-center gap-1.5">
                <Button size="sm" variant="ghost" disabled={saving} onClick={() => setConfirmingReset(false)}>
                  返回
                </Button>
                <Button
                  size="sm"
                  variant="danger"
                  loading={saving && submittingReset}
                  disabled={saving || testing || needsAddress}
                  onClick={() => void submit(true)}
                >
                  确认换代理并重置
                </Button>
              </div>
            </div>
          )}
          <div className="flex flex-wrap items-center justify-end gap-2">
            <Button variant="ghost" disabled={saving} onClick={onClose}>
              取消
            </Button>
            <Button
              variant="secondary"
              icon={<RotateCcw className="h-3.5 w-3.5" />}
              disabled={saving || testing || needsAddress}
              onClick={() => setConfirmingReset((current) => !current)}
            >
              换代理并重置全新指纹（登新号）
            </Button>
            <Button
              variant="primary"
              icon={<ArrowLeftRight className="h-3.5 w-3.5" />}
              loading={saving && !submittingReset}
              disabled={saving || testing || needsAddress}
              onClick={() => void submit(false)}
            >
              {running ? "切换并同步指纹" : "保存代理"}
            </Button>
          </div>
        </div>
      }
    >
      <div className="flex flex-col gap-3.5">
        {running && (
          <Banner tone="info" title="切换并自动同步指纹">
            为防止出现「出口 IP 换到新地区，但 WebRTC IP、时区、语言还留在旧地区」导致 Google 秒弹手机验证，切换后会自动重开窗口并恢复当前标签页。
          </Banner>
        )}
        {hasHistoryBinding && (
          <Banner
            tone="warning"
            title={
              (profile.google_account_count ?? 0) >= 2
                ? `防串联警告：当前环境已登录 ${profile.google_account_count} 个 Gmail 账号`
                : "防多号串联提示：当前环境存有历史登录痕迹与设备指纹"
            }
          >
            当前浏览器已存有站点设备指纹与历史登录 Cookie（如 Google{" "}
            <code className="font-mono text-xs">LSID</code> / <code className="font-mono text-xs">__Host-GAPS</code>
            ）；如果换代理是为了<strong>登录另一个新账号</strong>，只换代理仍会被识别为同一台设备串联操作而触发手机验证！
          </Banner>
        )}

        <FormField label="已保存代理" description="在主页直接点选已保存的 SOCKS5 / 其他代理，或在下方直接粘贴新 IP。">
          <Select value={proxyId ?? ""} onChange={(e) => selectPreset(e.target.value)} disabled={saving || testing}>
            <option value="">{presets.length ? "选择已保存的代理…" : "暂无已保存代理（可在下方直接填写或粘贴）"}</option>
            {presets.map((preset) => (
              <option key={preset.id} value={preset.id}>
                {preset.name} · {preset.mode.toUpperCase()}
              </option>
            ))}
          </Select>
          {presets.length > 0 && (
            <div className="mt-2 flex max-h-24 flex-wrap gap-1.5 overflow-y-auto">
              {presets.map((preset) => {
                const active = proxyId === preset.id;
                return (
                  <button
                    key={preset.id}
                    type="button"
                    disabled={saving || testing}
                    onClick={() => selectPreset(preset.id)}
                    className={cn(
                      "inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-xs transition-colors",
                      active
                        ? "border-accent bg-accent/10 font-medium text-accent"
                        : "border-border bg-surface-2 text-fg-2 hover:border-accent/40 hover:text-fg",
                    )}
                  >
                    <span className="max-w-40 truncate">{preset.name}</span>
                    <span className="text-[10px] uppercase opacity-75">{preset.mode}</span>
                  </button>
                );
              })}
            </div>
          )}
        </FormField>

        <FormField label="代理方式">
          <Segmented<ProxyKind>
            label="代理方式"
            value={parts.kind}
            onChange={(kind) =>
              updateParts({
                ...parts,
                kind,
                scheme: kind === "custom" && parts.kind === "none" ? "socks5" : parts.scheme,
                raw: kind === "xray" ? parts.raw : "",
              })
            }
            options={[
              ["custom", "SOCKS5 / HTTP"],
              ["xray", "Xray 链接"],
              ["none", "直连"],
            ]}
          />
        </FormField>

        {parts.kind === "none" ? (
          <Banner tone="success" title="切换为本机直连">
            浏览器将直接走本机网络出口，不再经过上级代理。
          </Banner>
        ) : parts.kind === "xray" ? (
          <FormField label="代理链接" description="粘贴 vless://、vmess://、ss:// 或 trojan:// 链接。">
            <Textarea
              mono
              rows={3}
              className="text-xs"
              spellCheck={false}
              disabled={saving || testing}
              value={parts.raw}
              placeholder="粘贴 ss://、vmess://、vless:// 或 trojan:// 链接"
              onChange={(e) => updateParts({ ...parts, raw: e.target.value })}
            />
          </FormField>
        ) : (
          <>
            <FormField label="协议类型">
              <Select
                value={parts.scheme}
                disabled={saving || testing}
                onChange={(e) => updateParts({ ...parts, scheme: e.target.value as ProxyScheme })}
              >
                <option value="socks5">SOCKS5</option>
                <option value="http">HTTP</option>
                <option value="https">HTTPS</option>
              </Select>
            </FormField>
            <FormField label="主机与端口" description="支持直接把整串 socks5://账号:密码@IP:端口 或 IP:端口:账号:密码 粘贴进主机框自动拆分。">
              <div className="grid grid-cols-[minmax(0,1fr)_96px] gap-2">
                <Input
                  mono
                  disabled={saving || testing}
                  value={parts.host}
                  placeholder="例如 sg.proxy.example.com"
                  onChange={(e) => onHostChange(e.target.value)}
                />
                <Input
                  mono
                  aria-label="端口"
                  inputMode="numeric"
                  disabled={saving || testing}
                  value={parts.port}
                  placeholder="1080"
                  onChange={(e) => updateParts({ ...parts, port: e.target.value })}
                />
              </div>
            </FormField>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <FormField label="代理账号">
                <Input
                  disabled={saving || testing}
                  value={parts.username}
                  placeholder="可选"
                  autoComplete="off"
                  onChange={(e) => updateParts({ ...parts, username: e.target.value })}
                />
              </FormField>
              <FormField label="代理密码">
                <Input
                  type="password"
                  disabled={saving || testing}
                  value={parts.password}
                  placeholder="可选"
                  autoComplete="new-password"
                  onChange={(e) => updateParts({ ...parts, password: e.target.value })}
                />
              </FormField>
            </div>
          </>
        )}

        <RelayRouteFields
          mode={routeMode}
          relayId={relayId}
          isSocks={parts.kind === "custom" && parts.scheme === "socks5"}
          onMode={(m) => {
            setRouteMode(m);
            if (m === "direct") setRelayId(null);
            setTestResult(null);
            setError(null);
          }}
          onRelay={(id) => {
            setRelayId(id);
            setTestResult(null);
            setError(null);
          }}
        />

        {!proxyId && parts.kind !== "none" && nextProxy && (
          <FormField label="同时存为常用代理（可选）" description="填写名称后，这条代理会顺带存入代理列表，方便其他环境在主页一键复用。">
            <Input
              disabled={saving || testing}
              value={savePresetName}
              placeholder="例如：美国西雅图家宽 #2（留空则仅改当前环境）"
              onChange={(e) => setSavePresetName(e.target.value)}
            />
          </FormField>
        )}

        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="secondary"
            icon={<Wifi className="h-3.5 w-3.5" />}
            loading={testing}
            disabled={saving || needsAddress}
            onClick={() => void checkProxy()}
          >
            {parts.kind === "none" ? "检测直连出口" : "先测一下新代理"}
          </Button>
          {nextProxy && <span className="truncate font-mono text-xs text-fg-3">{maskProxy(nextProxy)}</span>}
        </div>

        {error && <Banner tone="danger">{error}</Banner>}
        {testResult && (
          <div
            data-testid="proxy-test-summary"
            className={cn("rounded-md border p-2.5 text-xs text-fg", testSummaryBoxClass)}
          >
            出口 IP：<span className="font-mono font-medium">{testResult.ip ?? "未知"}</span>
            {" · "}国家：{testResult.country ?? "未知"}
            {testResult.timezone ? ` · 时区：${testResult.timezone}` : ""}
            {testResult.handshake_ms != null ? ` · 握手 ${testResult.handshake_ms} ms` : ""}
          </div>
        )}
        {testResult?.rotating_ip && (
          <Banner tone="warning" title="检测到出口跳 IP（轮换代理）">
            {testResult.exit_ips && testResult.exit_ips.length > 1
              ? `单次检测出现多个出口 IP（${testResult.exit_ips.join("、")}）。浏览途中跳 IP 会导致出口与启动时锁定的 WebRTC / 时区不一致而触发手机验证，请改用固定会话（sticky session）代理。`
              : "浏览途中跳 IP 会导致出口与启动时锁定的 WebRTC / 时区不一致而触发手机验证，请改用固定会话（sticky session）代理。"}
          </Banner>
        )}
        {testResult?.ip_quality && <IpQualityPanel quality={testResult.ip_quality} />}
      </div>
    </Dialog>
  );
}
