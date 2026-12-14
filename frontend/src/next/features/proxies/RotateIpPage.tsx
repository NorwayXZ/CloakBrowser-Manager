import { useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  History,
  Play,
  RefreshCw,
  Settings2,
  ShieldCheck,
  Square,
  Wifi,
  XCircle,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router";
import { isApiError, request } from "../../shared/api/client";
import { cn } from "../../shared/lib/cn";
import { maskProxy } from "../../shared/lib/mask";
import {
  Badge,
  Banner,
  Button,
  EmptyState,
  FormField,
  IconButton,
  Input,
  Select,
  Skeleton,
  Spinner,
  Switch,
  Textarea,
  useToast,
} from "../../ui";
import { editorApi, editorKeys, useProxyPresets } from "../editor/api";
import { IpQualityPanel } from "../editor/sections/ProxySection";
import type { ProxyTestResult } from "../editor/types";
import { profileKeys, useProfiles } from "../profiles/api";
import { countryFlag, isNurseryProfile, isRunning } from "../profiles/format";
import { useLaunch } from "../profiles/launch";
import type { Profile } from "../profiles/types";

type Caps = {
  proxy_id: string | null;
  name?: string;
  can_rotate_ip: boolean;
  reason?: string;
  cooldown_seconds?: number;
  affected_profile_ids?: string[];
  shared?: boolean;
};

type GeoSummary = {
  ip?: string | null;
  country?: string | null;
  country_code?: string | null;
  region?: string | null;
  city?: string | null;
  org?: string | null;
};

type Job = {
  id: string;
  state: string;
  proxy_id?: string;
  profile_id?: string | null;
  before_ip?: string | null;
  after_ip?: string | null;
  before_geo?: GeoSummary | null;
  after_geo?: GeoSummary | null;
  checked_at?: number | null;
  next_allowed_at?: number | null;
  request_responded?: boolean;
  message?: string;
  affected_profile_ids?: string[];
  shared?: boolean;
  requires_reconnect?: boolean;
  created_at?: number;
  attempted_at?: number;
};

type RotationSettingsModel = {
  url: string;
  method: "GET" | "POST";
  cooldown_seconds: number;
  shared_group: string;
  headers: Record<string, string>;
  body: object | null;
  allow_local: boolean;
};

const STATE_LABELS: Record<string, string> = {
  queued: "等待处理",
  running: "正在切换并验证",
  verified: "已确认换 IP",
  unchanged: "IP 未变化",
  accepted_unverified: "结果尚未确认",
  failed: "切换失败",
};

const enc = encodeURIComponent;

function formatGeo(geo?: GeoSummary | null): string | null {
  if (!geo) return null;
  const flag = countryFlag(geo.country_code);
  const place = [geo.country || geo.country_code, geo.region, geo.city].filter(Boolean).join(" / ");
  const text = [flag, place].filter(Boolean).join(" ");
  return text || null;
}

function formatClock(epochSeconds?: number | null): string | null {
  if (!epochSeconds) return null;
  const d = new Date(epochSeconds * 1000);
  if (Number.isNaN(d.getTime())) return null;
  return d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

type VerdictKind = "running" | "success" | "unchanged" | "failed";

function deriveVerdict(job: Job, elapsedSec: number): {
  kind: VerdictKind;
  badgeText: string;
  headline: string;
  summary: string;
  boxClass: string;
} {
  if (job.state === "queued" || job.state === "running") {
    const stepText = job.request_responded
      ? "换 IP 指令已送达，正在持续实测代理通道并核对新出口 IP…"
      : "正在向代理供应商发送换 IP 指令并等待线路重拨…";
    return {
      kind: "running",
      badgeText: STATE_LABELS[job.state] || "正在切换并验证",
      headline: `正在切换出口 IP（已耗时 ${Math.max(1, elapsedSec)} 秒）`,
      summary: stepText,
      boxClass: "border-accent/45 bg-accent-soft/50",
    };
  }

  if (job.state === "verified") {
    return {
      kind: "success",
      badgeText: "已确认换 IP",
      headline: "切换成功 · 新出口 IP 已生效",
      summary: "已通过当前代理通道实测确认出口 IP 改变，环境列表的出口显示已自动同步更新。",
      boxClass: "border-success/50 bg-success-soft/75",
    };
  }

  const sameIpConfirmed =
    job.state === "unchanged" || Boolean(job.before_ip && job.after_ip && job.before_ip === job.after_ip);
  if (sameIpConfirmed) {
    return {
      kind: "unchanged",
      badgeText: "IP 未变化",
      headline: "未切换成功 · 当前出口仍是原 IP",
      summary:
        job.message ||
        `实测当前出口仍然是 ${job.after_ip || job.before_ip}，还没有换成新 IP。若 4G / 家宽拨号有几秒延迟，可点下方「重新实测当前出口」再次核验。`,
      boxClass: "border-warning/50 bg-warning-soft/80",
    };
  }

  if (job.state === "failed") {
    return {
      kind: "failed",
      badgeText: "切换失败",
      headline: "切换失败 · 本次未换上新 IP",
      summary: job.message || "换 IP 请求未能完成，当前出口未改变；请检查下方换 IP 链接或代理商状态。",
      boxClass: "border-danger/45 bg-danger-soft/80",
    };
  }

  return {
    kind: "failed",
    badgeText: "结果尚未确认",
    headline: "暂未确认换上新 IP · 请点下方实测确认",
    summary:
      job.message ||
      "换 IP 接口响应超时或线路仍在重拨中，系统不会盲目重复请求切换链接；点下方「重新实测当前出口」即可立即查验现在是什么 IP。",
    boxClass: "border-warning/50 bg-warning-soft/80",
  };
}

function ProfileLaunchAction({ profile }: { profile: Profile }) {
  const { launch, stop, busy } = useLaunch();
  const running = isRunning(profile);
  const isBusy = busy.has(profile.id);
  return running ? (
    <Button
      size="sm"
      variant="secondary"
      icon={<Square className="h-3.5 w-3.5" />}
      loading={isBusy}
      onClick={() => void stop([profile])}
    >
      关闭浏览器
    </Button>
  ) : (
    <Button
      size="sm"
      variant="secondary"
      icon={<Play className="h-3.5 w-3.5" />}
      loading={isBusy}
      onClick={() => void launch([profile], "manual")}
    >
      打开浏览器
    </Button>
  );
}

/**
 * Dedicated full-screen One-Click IP Rotation Page.
 * Entering this page NEVER triggers an IP rotation automatically;
 * rotation begins only when the user explicitly clicks「开始换 IP」on this page.
 */
export function RotateIpPage({
  mode,
  returnTo = "/profiles",
}: {
  mode: "profile" | "preset";
  returnTo?: string;
}) {
  const { id = "", proxyId: routeProxyId = "" } = useParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const toast = useToast();

  const profiles = useProfiles();
  const presets = useProxyPresets();

  const profile = mode === "profile" ? (profiles.data ?? []).find((p) => p.id === id) ?? null : null;
  const preset = mode === "preset" ? (presets.data ?? []).find((p) => p.id === routeProxyId) ?? null : null;

  const backTarget = useMemo(() => {
    if (mode === "preset") return returnTo || "/resources/proxies";
    const base =
      returnTo !== "/profiles"
        ? returnTo
        : profile && isNurseryProfile(profile)
          ? "/nursery"
          : "/profiles";
    return profile ? `${base}?p=${enc(profile.id)}` : base;
  }, [mode, profile, returnTo]);

  const [caps, setCaps] = useState<Caps | null>(null);
  const [capsLoading, setCapsLoading] = useState(true);
  const [error, setError] = useState("");
  const [job, setJob] = useState<Job | null>(null);
  const [history, setHistory] = useState<Job[]>([]);
  const [busy, setBusy] = useState(false);
  const [recheckingId, setRecheckingId] = useState<string | null>(null);
  const [cooldownUntil, setCooldownUntil] = useState<number | null>(null);
  const [cooldownLeft, setCooldownLeft] = useState(0);

  const [probingLive, setProbingLive] = useState(false);
  const [liveTestResult, setLiveTestResult] = useState<ProxyTestResult | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);

  const resolvedProxyId =
    (mode === "preset" ? routeProxyId : caps?.proxy_id ?? profile?.proxy_id ?? null) || null;
  const profileId = mode === "profile" ? id : undefined;
  const intentKey = `proxy-rotation:${resolvedProxyId ?? ""}:${profileId ?? ""}`;
  const [uncertain, setUncertain] = useState<string | null>(() => sessionStorage.getItem(intentKey));
  const submitting = useRef(false);

  useEffect(() => {
    setUncertain(sessionStorage.getItem(intentKey));
  }, [intentKey]);

  const loadCapabilitiesAndHistory = useCallback(async () => {
    setCapsLoading(true);
    setError("");
    try {
      const nextCaps =
        mode === "profile"
          ? await request<Caps>(`/api/profiles/${enc(id)}/proxy-capabilities`)
          : await request<Caps>(`/api/proxy-presets/${enc(routeProxyId)}/capabilities`);
      setCaps(nextCaps);
      if (!nextCaps.can_rotate_ip) {
        setSettingsOpen(true);
      }
      const pid = mode === "preset" ? routeProxyId : nextCaps.proxy_id;
      if (pid) {
        try {
          const rows = await request<Job[]>(`/api/proxy-presets/${enc(pid)}/rotations`);
          setHistory(rows);
          if (rows[0]?.next_allowed_at) {
            setCooldownUntil(rows[0].next_allowed_at);
          }
          // Only attach an actively running job; past finished jobs stay in History
          // so entering the page always presents a clean「开始换 IP」stage.
          if (rows[0] && ["queued", "running"].includes(rows[0].state)) {
            setJob((prev) => prev ?? rows[0]!);
          }
        } catch {
          // History lookup is optional on initial page load.
        }
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setCapsLoading(false);
    }
  }, [id, mode, routeProxyId]);

  useEffect(() => {
    if ((mode === "profile" && !id) || (mode === "preset" && !routeProxyId)) return;
    void loadCapabilitiesAndHistory();
  }, [id, loadCapabilitiesAndHistory, mode, routeProxyId]);

  // Keep cooldown timer ticking accurately from either the active job or the most recent historical job
  useEffect(() => {
    const targetEpoch = job?.next_allowed_at ?? cooldownUntil;
    if (!targetEpoch) {
      setCooldownLeft(0);
      return;
    }
    const tick = () => {
      const rem = Math.max(0, Math.ceil(targetEpoch - Date.now() / 1000));
      setCooldownLeft(rem);
    };
    tick();
    const timer = setInterval(tick, 1000);
    return () => clearInterval(timer);
  }, [cooldownUntil, job?.next_allowed_at]);

  // Poll in-flight rotation job until it settles
  useEffect(() => {
    if (!job || !["queued", "running"].includes(job.state)) return;
    let active = true;
    const timer = setTimeout(() => {
      request<Job>(`/api/proxy-rotations/${enc(job.id)}`)
        .then((v) => {
          if (!active) return;
          setJob(v);
          if (v.next_allowed_at) setCooldownUntil(v.next_allowed_at);
          if (!["queued", "running"].includes(v.state)) {
            setHistory((prev) => [v, ...prev.filter((item) => item.id !== v.id)]);
            void queryClient.invalidateQueries({ queryKey: profileKeys.list });
          }
        })
        .catch((e) => {
          if (active) {
            setError(`无法读取切换进度：${e instanceof Error ? e.message : String(e)}。请稍后点「重新实测当前出口」。`);
          }
        });
    }, 1500);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [job, queryClient]);

  // Stopwatch for running job
  const [nowSec, setNowSec] = useState(() => Math.floor(Date.now() / 1000));
  const isRunningJob = Boolean(job && ["queued", "running"].includes(job.state));
  useEffect(() => {
    if (!isRunningJob) return;
    const timer = setInterval(() => setNowSec(Math.floor(Date.now() / 1000)), 1000);
    return () => clearInterval(timer);
  }, [isRunningJob]);

  const rawProxy = mode === "profile" ? profile?.proxy ?? null : preset?.proxy ?? null;
  const isSocks5 = Boolean(rawProxy && rawProxy.toLowerCase().startsWith("socks5://"));
  const canRotate = Boolean(caps?.can_rotate_ip);

  const probeCurrentExit = async () => {
    if (!rawProxy || probingLive) return;
    setProbingLive(true);
    setError("");
    try {
      const route =
        mode === "profile" && profile?.proxy_connection_mode === "relay"
          ? { proxy_connection_mode: "relay" as const, relay_id: profile.relay_id }
          : undefined;
      const res = await editorApi.testProxy(rawProxy, route);
      setLiveTestResult(res);
      if (!res.ok) {
        setError("当前代理出口暂未连通，请检查代理服务是否在线。");
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setProbingLive(false);
    }
  };

  const startRotate = async () => {
    const targetId = resolvedProxyId;
    if (!targetId || submitting.current) return;
    submitting.current = true;
    setBusy(true);
    setError("");
    setLiveTestResult(null);
    let requestId = uncertain;
    try {
      if (!requestId) {
        const capability = await request<Caps>(`/api/proxy-presets/${enc(targetId)}/capabilities`);
        setCaps(capability);
        if (!capability.can_rotate_ip) {
          setSettingsOpen(true);
          throw new Error(capability.reason || "请先配置换 IP 链接");
        }
        requestId = crypto.randomUUID();
        sessionStorage.setItem(intentKey, requestId);
        setUncertain(requestId);
      }
      const created = await request<Job>(`/api/proxy-presets/${enc(targetId)}/rotate`, {
        method: "POST",
        body: { request_id: requestId, profile_id: profileId ?? null },
      });
      setJob(created);
      if (created.next_allowed_at) setCooldownUntil(created.next_allowed_at);
      if (!["queued", "running"].includes(created.state)) {
        setHistory((prev) => [created, ...prev.filter((item) => item.id !== created.id)]);
        void queryClient.invalidateQueries({ queryKey: profileKeys.list });
      }
      sessionStorage.removeItem(intentKey);
      setUncertain(null);
    } catch (e) {
      if (isApiError(e) && e.kind === "http" && e.status !== null && e.status < 500) {
        sessionStorage.removeItem(intentKey);
        setUncertain(null);
        requestId = null;
      }
      setError(
        requestId
          ? "请求结果未知。请点「查询本次请求」，系统会复用原请求编号安全核对，不会重复消耗换 IP 次数。"
          : e instanceof Error
            ? e.message
            : String(e),
      );
    } finally {
      setBusy(false);
      submitting.current = false;
    }
  };

  const recheckJob = async (targetJobId: string) => {
    if (recheckingId) return;
    setRecheckingId(targetJobId);
    setError("");
    try {
      const updated = await request<Job>(`/api/proxy-rotations/${enc(targetJobId)}/recheck`, {
        method: "POST",
        timeoutMs: 30_000,
      });
      setJob(updated);
      setHistory((prev) => [updated, ...prev.filter((item) => item.id !== updated.id)]);
      void queryClient.invalidateQueries({ queryKey: profileKeys.list });
      if (updated.state === "verified") {
        toast.show({
          tone: "success",
          title: "已确认换上新出口 IP",
          description: `${updated.before_ip || "旧 IP"} → ${updated.after_ip}`,
        });
      }
    } catch (e) {
      if (isApiError(e) && e.status === 404) {
        try {
          const fallback = await request<Job>(`/api/proxy-rotations/${enc(targetJobId)}`);
          setJob(fallback);
          return;
        } catch (inner) {
          setError(inner instanceof Error ? inner.message : String(inner));
          return;
        }
      }
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setRecheckingId(null);
    }
  };

  if ((mode === "profile" && profiles.isPending) || (mode === "preset" && presets.isPending)) {
    return (
      <div className="flex flex-col gap-4 p-6" aria-busy="true" aria-label="正在读取换 IP 页面">
        <Skeleton className="h-8 w-64" />
        <Skeleton className="h-56 w-full max-w-4xl" />
      </div>
    );
  }

  if (mode === "profile" && !profile) {
    return (
      <EmptyState
        title="没有找到这个环境"
        description="它可能已被删除或移入回收站。"
        action={<Button onClick={() => navigate(backTarget)}>返回环境列表</Button>}
      />
    );
  }

  if (mode === "preset" && !preset) {
    return (
      <EmptyState
        title="没有找到这个代理"
        description="该保存的代理可能已被删除。"
        action={<Button onClick={() => navigate(backTarget)}>返回代理列表</Button>}
      />
    );
  }

  const targetTitle = mode === "profile" ? profile!.name : preset!.name;
  const savedGeo = (mode === "profile" ? (profile?.proxy_geo as GeoSummary | null | undefined) : null) ?? null;
  const currentKnownIp =
    (liveTestResult?.ok && liveTestResult.ip) ||
    (job?.state === "verified" && job.after_ip) ||
    savedGeo?.ip ||
    history[0]?.after_ip ||
    null;
  const currentKnownGeo: GeoSummary | null =
    liveTestResult?.ok
      ? {
          ip: liveTestResult.ip,
          country: liveTestResult.country,
          country_code: liveTestResult.country_code,
          region: liveTestResult.region,
          city: liveTestResult.city,
          org: liveTestResult.org,
        }
      : job?.state === "verified" && job.after_geo
        ? job.after_geo
        : savedGeo;

  const sharedCount = caps?.affected_profile_ids?.length ?? job?.affected_profile_ids?.length ?? 0;
  const startedAt = job?.attempted_at || job?.created_at || nowSec;
  const elapsedSec = Math.max(1, nowSec - Math.floor(startedAt));
  const verdict = job ? deriveVerdict(job, elapsedSec) : null;
  const checkedTime = formatClock(job?.checked_at || job?.attempted_at || job?.created_at);

  return (
    <div className="flex h-full min-h-0 flex-col pt-3">
      {/* Top Navigation Bar */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-3 border-b border-border pb-3">
        <div className="flex min-w-0 items-center gap-3">
          <IconButton
            label={mode === "preset" ? "返回代理列表" : "返回环境列表"}
            variant="secondary"
            icon={<ArrowLeft className="h-4 w-4" />}
            onClick={() => navigate(backTarget)}
          />
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="truncate text-lg font-semibold tracking-tight text-fg">
                一键换 IP · {targetTitle}
              </h1>
              {mode === "profile" && profile && (
                <Badge tone={isRunning(profile) ? "success" : "neutral"}>
                  {isRunning(profile) ? "浏览器运行中" : "浏览器未运行"}
                </Badge>
              )}
              {caps?.name && mode === "profile" && <Badge tone="info">关联预设：{caps.name}</Badge>}
            </div>
            <p className="mt-0.5 truncate font-mono text-xs text-fg-3">
              {rawProxy ? maskProxy(rawProxy) : "未配置代理"}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <Button variant="ghost" size="sm" onClick={() => navigate(backTarget)}>
            {mode === "preset" ? "返回代理列表" : "返回环境列表"}
          </Button>
          {mode === "profile" && profile && <ProfileLaunchAction profile={profile} />}
        </div>
      </div>

      {/* Main Scrollable Content */}
      <div className="min-h-0 flex-1 overflow-y-auto py-5">
        <div className="mx-auto flex w-full max-w-4xl flex-col gap-5 pb-10">
          {!isSocks5 && (
            <Banner tone="warning" title="当前不是 SOCKS5 代理">
              目前仅 SOCKS5 代理线路支持调用供应商换 IP 链接并自动核验新出口。请先将该环境切换为 SOCKS5 代理。
            </Banner>
          )}

          {(caps?.shared || job?.shared) && sharedCount > 1 && (
            <Banner tone="warning" title={`共享代理线路（关联 ${sharedCount} 个环境）`}>
              这条 SOCKS5 线路共绑定了 <strong>{sharedCount}</strong> 个浏览器环境；点击下方按钮换 IP 后，这些关联环境的出口 IP 会一起更新。
            </Banner>
          )}

          {error && <Banner tone="danger">{error}</Banner>}

          {uncertain && (
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-warning/50 bg-warning-soft px-4 py-3 text-sm">
              <span>上一次换 IP 请求的网络响应中断，可复用原请求编号安全查询结果（不会重复消耗换 IP 次数）。</span>
              <Button size="sm" variant="primary" loading={busy} onClick={() => void startRotate()}>
                查询本次请求
              </Button>
            </div>
          )}

          {/* STAGE 1: Fresh Manual-Trigger Hero Card (shown whenever no rotation has been triggered in this visit) */}
          {!job && (
            <section
              aria-label="换 IP 操作台"
              className="rounded-xl border border-border-strong bg-surface p-5 shadow-sm"
            >
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <div className="flex items-center gap-2">
                    <h2 className="text-base font-semibold text-fg">准备就绪 · 点击下方按钮才开始换 IP</h2>
                    {canRotate ? (
                      <Badge tone="success">换 IP 链接已就绪</Badge>
                    ) : capsLoading ? (
                      <Badge tone="neutral">正在读取配置…</Badge>
                    ) : (
                      <Badge tone="warning">待配置换 IP 链接</Badge>
                    )}
                  </div>
                  <p className="mt-1 text-xs text-fg-2">
                    进入本页面不会自动发起换 IP 请求。当你点击下方「开始换 IP」按钮后，系统会依次：① 记录当前旧出口 IP → ② 请求换 IP 链接 → ③ 实测确认新出口 IP。
                  </p>
                </div>
                {rawProxy && (
                  <Button
                    size="sm"
                    variant="secondary"
                    icon={<Wifi className="h-3.5 w-3.5" />}
                    loading={probingLive}
                    onClick={() => void probeCurrentExit()}
                  >
                    实测当前出口
                  </Button>
                )}
              </div>

              {/* Before -> Pending After Cards */}
              <div className="mt-4 grid grid-cols-1 items-center gap-3 sm:grid-cols-[minmax(0,1fr)_32px_minmax(0,1fr)]">
                <div className="rounded-lg border border-border bg-surface-2 px-4 py-3.5">
                  <div className="text-xs font-medium text-fg-3">当前出口 IP（切换前）</div>
                  <div className="mt-1.5 font-mono text-base font-semibold text-fg">
                    {currentKnownIp || "尚未记录（可点右上角实测）"}
                  </div>
                  <div className="mt-1 truncate text-xs text-fg-2">
                    {formatGeo(currentKnownGeo) || "点击开始换 IP 时会自动实测记录切换前原 IP"}
                  </div>
                </div>

                <div className="hidden justify-center text-fg-3 sm:flex">
                  <ArrowRight className="h-5 w-5" aria-hidden />
                </div>

                <div className="rounded-lg border border-dashed border-border-strong bg-surface-2/50 px-4 py-3.5">
                  <div className="text-xs font-medium text-fg-3">切换后新出口 IP</div>
                  <div className="mt-1.5 text-sm font-medium text-fg-2">等待你点击「开始换 IP」</div>
                  <div className="mt-1 text-xs text-fg-3">换完后在此实时对比新旧 IP 与地区归属</div>
                </div>
              </div>

              {/* Big Explicit Primary Trigger Button */}
              <div className="mt-5 flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4">
                <div className="text-xs text-fg-2">
                  {!canRotate && !capsLoading
                    ? caps?.reason && !caps.reason.includes("尚未关联")
                      ? `提示：${caps.reason} —— 请在下方「换 IP 链接设置」中粘贴刷新链接并保存。`
                      : "首次使用请先在下方粘贴代理商或软路由提供的「换 IP 刷新链接」并保存。"
                    : cooldownLeft > 0
                      ? `距离下一次可换 IP 还需冷却等待 ${cooldownLeft} 秒。`
                      : "确认无误后，点击右侧按钮立即开始换 IP。"}
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  {!canRotate && !capsLoading && (
                    <Button
                      variant="secondary"
                      icon={<Settings2 className="h-4 w-4" />}
                      onClick={() => setSettingsOpen(true)}
                    >
                      填写换 IP 链接
                    </Button>
                  )}
                  <Button
                    variant="primary"
                    icon={<RefreshCw className="h-4 w-4" />}
                    loading={busy}
                    disabled={!isSocks5 || capsLoading || !canRotate || cooldownLeft > 0}
                    onClick={() => void startRotate()}
                  >
                    {cooldownLeft > 0 ? `冷却中 (${cooldownLeft}s)` : "开始换 IP"}
                  </Button>
                </div>
              </div>
            </section>
          )}

          {/* STAGE 2: Active / Completed Rotation Verdict Dashboard */}
          {job && verdict && (
            <section
              role="status"
              aria-label="IP 切换实时看板"
              className={cn("rounded-xl border p-5 shadow-sm transition-colors", verdict.boxClass)}
            >
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="flex items-start gap-3">
                  {verdict.kind === "running" && <Spinner className="mt-0.5 h-5 w-5 shrink-0 text-accent" />}
                  {verdict.kind === "success" && <CheckCircle2 className="mt-0.5 h-5 w-5 shrink-0 text-success" aria-hidden />}
                  {verdict.kind === "unchanged" && <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-warning" aria-hidden />}
                  {verdict.kind === "failed" && <XCircle className="mt-0.5 h-5 w-5 shrink-0 text-danger" aria-hidden />}
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-base font-semibold text-fg">{verdict.headline}</h2>
                      <Badge
                        tone={
                          verdict.kind === "success"
                            ? "success"
                            : verdict.kind === "unchanged"
                              ? "warning"
                              : verdict.kind === "failed"
                                ? "danger"
                                : "neutral"
                        }
                      >
                        {verdict.badgeText}
                      </Badge>
                    </div>
                    <p className="mt-1 text-xs text-fg-2">{verdict.summary}</p>
                  </div>
                </div>
                {checkedTime && (
                  <span className="inline-flex items-center gap-1 text-xs text-fg-3">
                    <Clock className="h-3.5 w-3.5" aria-hidden />
                    核验于 {checkedTime}
                  </span>
                )}
              </div>

              {/* 3-Step Visual Progress Tracker */}
              <div className="mt-4 grid grid-cols-3 gap-2 rounded-lg border border-border/70 bg-surface/85 px-3 py-2.5 text-xs">
                <div className="flex items-center gap-2">
                  <span
                    className={cn(
                      "inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[11px] font-semibold",
                      job.before_ip ? "bg-success/20 text-success" : isRunningJob ? "bg-accent/20 text-accent" : "bg-surface-2 text-fg-3",
                    )}
                  >
                    1
                  </span>
                  <span className="truncate font-medium text-fg-2">{job.before_ip ? "原出口已记录" : "记录原出口"}</span>
                </div>
                <div className="flex items-center gap-2">
                  <span
                    className={cn(
                      "inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[11px] font-semibold",
                      job.request_responded
                        ? "bg-success/20 text-success"
                        : job.state === "failed"
                          ? "bg-danger/20 text-danger"
                          : isRunningJob
                            ? "bg-accent/20 text-accent"
                            : "bg-warning/20 text-warning",
                    )}
                  >
                    2
                  </span>
                  <span className="truncate font-medium text-fg-2">
                    {job.request_responded ? "换 IP 指令已送达" : job.state === "failed" ? "指令请求失败" : isRunningJob ? "发送换 IP 指令…" : "接口超时 / 重拨中"}
                  </span>
                </div>
                <div className="flex items-center gap-2">
                  <span
                    className={cn(
                      "inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[11px] font-semibold",
                      verdict.kind === "success"
                        ? "bg-success/20 text-success"
                        : isRunningJob
                          ? "bg-accent/20 text-accent"
                          : "bg-warning/20 text-warning",
                    )}
                  >
                    3
                  </span>
                  <span className="truncate font-medium text-fg-2">
                    {verdict.kind === "success" ? "新 IP 验证通过" : isRunningJob ? "实测新出口中…" : "出口对比完成"}
                  </span>
                </div>
              </div>

              {/* Side-by-Side Before -> After Cards */}
              <div className="mt-4 grid grid-cols-1 items-center gap-3 sm:grid-cols-[minmax(0,1fr)_32px_minmax(0,1fr)]">
                <div className="rounded-lg border border-border bg-surface px-4 py-3.5">
                  <div className="text-xs font-medium text-fg-3">切换前 · 原出口 IP</div>
                  <div className="mt-1.5 font-mono text-base font-semibold text-fg">{job.before_ip || "未测出原 IP"}</div>
                  {formatGeo(job.before_geo) && <div className="mt-1 truncate text-xs text-fg-2">{formatGeo(job.before_geo)}</div>}
                </div>

                <div className="hidden justify-center text-fg-3 sm:flex">
                  <ArrowRight className="h-5 w-5" aria-hidden />
                </div>

                <div
                  className={cn(
                    "rounded-lg border bg-surface px-4 py-3.5",
                    verdict.kind === "success"
                      ? "border-success/60 ring-2 ring-success/20"
                      : verdict.kind === "unchanged"
                        ? "border-warning/60"
                        : "border-border",
                  )}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs font-medium text-fg-3">切换后 · 当前实测出口 IP</span>
                    {verdict.kind === "success" && <span className="text-xs font-semibold text-success">已换新 ✓</span>}
                    {verdict.kind === "unchanged" && <span className="text-xs font-semibold text-warning">未变化</span>}
                  </div>
                  <div
                    className={cn(
                      "mt-1.5 font-mono text-base font-semibold",
                      verdict.kind === "success" ? "text-success" : verdict.kind === "unchanged" ? "text-warning" : "text-fg",
                    )}
                  >
                    {isRunningJob
                      ? job.after_ip && job.after_ip !== job.before_ip
                        ? job.after_ip
                        : "正在探测新 IP…"
                      : job.after_ip || "暂未测通（点下方实测）"}
                  </div>
                  {formatGeo(job.after_geo) && <div className="mt-1 truncate text-xs text-fg-2">{formatGeo(job.after_geo)}</div>}
                </div>
              </div>

              <p className="mt-3 font-mono text-xs text-fg-2">
                对比摘要：{job.before_ip || "原 IP 未知"} →{" "}
                {isRunningJob ? job.after_ip || "正在等待新 IP" : job.after_ip || "待重新实测"}
              </p>

              {job.requires_reconnect && verdict.kind === "success" && mode === "profile" && profile && isRunning(profile) && (
                <p className="mt-1.5 text-xs text-fg-2">
                  提示：该浏览器窗口当前处于打开状态，建议关闭并重新打开一次窗口，使 WebRTC 与时区指纹跟新出口 IP 完全同步。
                </p>
              )}

              {/* Action Bar after Rotation */}
              <div className="mt-4 flex flex-wrap items-center gap-2 border-t border-border/60 pt-4">
                {!isRunningJob && (
                  <Button
                    variant={verdict.kind === "success" ? "secondary" : "primary"}
                    icon={<RefreshCw className="h-4 w-4" />}
                    loading={recheckingId === job.id}
                    onClick={() => void recheckJob(job.id)}
                  >
                    重新实测当前出口
                  </Button>
                )}
                {!isRunningJob && canRotate && (
                  <Button
                    variant={verdict.kind === "success" ? "primary" : "secondary"}
                    icon={<RefreshCw className="h-4 w-4" />}
                    loading={busy}
                    disabled={busy || Boolean(recheckingId) || cooldownLeft > 0}
                    onClick={() => void startRotate()}
                  >
                    {cooldownLeft > 0 ? `再次换 IP（冷却 ${cooldownLeft}s）` : "再次开始换 IP"}
                  </Button>
                )}
                {!isRunningJob && verdict.kind === "success" && rawProxy && (
                  <Button
                    variant="secondary"
                    icon={<ShieldCheck className="h-4 w-4" />}
                    loading={probingLive}
                    onClick={() => void probeCurrentExit()}
                  >
                    检测新 IP 纯净度
                  </Button>
                )}
              </div>
            </section>
          )}

          {/* Optional IP Quality Result Card */}
          {liveTestResult?.ok && liveTestResult.ip_quality && (
            <IpQualityPanel quality={liveTestResult.ip_quality} />
          )}

          {/* Inline Collapsible Refresh Link Settings Card */}
          {isSocks5 && (
            <InlineRotationSettingsCard
              mode={mode}
              profileId={profileId}
              proxyId={resolvedProxyId}
              open={settingsOpen}
              configured={canRotate}
              onToggle={() => setSettingsOpen((prev) => !prev)}
              onSaved={() => {
                setSettingsOpen(false);
                void queryClient.invalidateQueries({ queryKey: editorKeys.proxyPresets });
                void queryClient.invalidateQueries({ queryKey: profileKeys.list });
                void loadCapabilitiesAndHistory();
              }}
            />
          )}

          {/* Historical Rotation Records */}
          <section aria-label="最近换 IP 记录" className="rounded-xl border border-border bg-surface p-5">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <History className="h-4 w-4 text-fg-3" aria-hidden />
                <h2 className="text-sm font-semibold text-fg">最近换 IP 记录</h2>
              </div>
              {resolvedProxyId && (
                <Button size="sm" variant="ghost" onClick={() => void loadCapabilitiesAndHistory()}>
                  刷新记录
                </Button>
              )}
            </div>
            {history.length === 0 ? (
              <p className="mt-3 text-xs text-fg-3">还没有换 IP 记录。点击上方「开始换 IP」后会在这里保留每次的新旧出口对比。</p>
            ) : (
              <div className="mt-3 space-y-2">
                {history.slice(0, 10).map((row, idx) => {
                  const canRecheckRow =
                    idx === 0 &&
                    (!job || job.id !== row.id) &&
                    (row.state === "accepted_unverified" || row.state === "unchanged");
                  return (
                    <div
                      key={row.id}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-surface-2 px-3 py-2.5 text-xs"
                    >
                      <div className="flex flex-wrap items-center gap-2.5">
                        <Badge
                          tone={
                            row.state === "verified"
                              ? "success"
                              : row.state === "failed"
                                ? "danger"
                                : row.state === "unchanged"
                                  ? "warning"
                                  : "neutral"
                          }
                        >
                          {STATE_LABELS[row.state] || row.state}
                        </Badge>
                        <span className="font-mono text-fg">
                          {row.before_ip || "未知原 IP"} → {row.after_ip || "未测出新 IP"}
                        </span>
                      </div>
                      <div className="flex items-center gap-2">
                        {canRecheckRow && (
                          <Button
                            size="sm"
                            variant="secondary"
                            loading={recheckingId === row.id}
                            onClick={() => void recheckJob(row.id)}
                          >
                            重新实测当前出口
                          </Button>
                        )}
                        <span className="text-[11px] text-fg-3">
                          {row.created_at ? new Date(row.created_at * 1000).toLocaleString("zh-CN") : ""}
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}

function InlineRotationSettingsCard({
  mode,
  profileId,
  proxyId,
  open,
  configured,
  onToggle,
  onSaved,
}: {
  mode: "profile" | "preset";
  profileId?: string;
  proxyId: string | null;
  open: boolean;
  configured: boolean;
  onToggle: () => void;
  onSaved: () => void;
}) {
  const toast = useToast();
  const [form, setForm] = useState<RotationSettingsModel>({
    url: "",
    method: "GET",
    cooldown_seconds: 60,
    shared_group: "",
    headers: {},
    body: null,
    allow_local: false,
  });
  const [headers, setHeaders] = useState("{}");
  const [body, setBody] = useState("");
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!open || !proxyId) return;
    let active = true;
    setLoading(true);
    setError("");
    request<RotationSettingsModel>(`/api/proxy-presets/${enc(proxyId)}/rotation-settings`)
      .then((v) => {
        if (!active) return;
        setForm({
          url: v.url || "",
          method: v.method || "GET",
          cooldown_seconds: v.cooldown_seconds ?? 60,
          shared_group: v.shared_group || "",
          headers: v.headers ?? {},
          body: v.body ?? null,
          allow_local: Boolean(v.allow_local),
        });
        setHeaders(JSON.stringify(v.headers ?? {}));
        setBody(v.body ? JSON.stringify(v.body) : "");
      })
      .catch((e) => {
        if (active) setError(e instanceof Error ? e.message : String(e));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [open, proxyId]);

  const save = async () => {
    setSaving(true);
    setError("");
    try {
      const parsedHeaders = JSON.parse(headers || "{}");
      const parsedBody = body.trim() ? JSON.parse(body) : null;
      if (
        typeof parsedHeaders !== "object" ||
        Array.isArray(parsedHeaders) ||
        parsedHeaders === null ||
        Object.values(parsedHeaders).some((v) => typeof v !== "string")
      ) {
        throw new Error("请求头应是字符串值的 JSON 对象");
      }

      let targetProxyId = proxyId;
      if (!targetProxyId && mode === "profile" && profileId) {
        const ensured = await request<Caps>(`/api/profiles/${enc(profileId)}/ensure-proxy-preset`, {
          method: "POST",
        });
        targetProxyId = ensured.proxy_id;
      }
      if (!targetProxyId) {
        throw new Error("未能绑定代理预设，请先为该环境保存 SOCKS5 代理。");
      }

      await request(`/api/proxy-presets/${enc(targetProxyId)}/rotation-settings`, {
        method: "PUT",
        body: { ...form, url: form.url.trim(), headers: parsedHeaders, body: parsedBody },
      });
      toast.show({
        tone: "success",
        title: form.url.trim() ? "换 IP 链接已保存" : "已清除换 IP 链接",
        description: form.url.trim() ? "保存本身不会触发换 IP；现在可以点击上方「开始换 IP」按钮了。" : undefined,
      });
      onSaved();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section aria-label="换 IP 链接设置" className="rounded-xl border border-border bg-surface">
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={open}
        className="flex w-full items-center justify-between gap-3 px-5 py-3.5 text-left transition-colors hover:bg-surface-2/60"
      >
        <div className="flex items-center gap-2.5">
          <Settings2 className="h-4 w-4 text-fg-2" aria-hidden />
          <div>
            <div className="flex items-center gap-2 text-sm font-semibold text-fg">
              <span>换 IP 链接与冷却设置</span>
              <Badge tone={configured ? "success" : "warning"}>{configured ? "已配置" : "未配置"}</Badge>
            </div>
            <p className="text-xs text-fg-3">
              配置代理商或软路由提供的换 IP 刷新接口（保存设置不会触发换 IP）。
            </p>
          </div>
        </div>
        {open ? <ChevronUp className="h-4 w-4 text-fg-3" aria-hidden /> : <ChevronDown className="h-4 w-4 text-fg-3" aria-hidden />}
      </button>

      {open && (
        <div className="flex flex-col gap-4 border-t border-border px-5 py-4">
          <FormField label="换 IP 链接">
            <Textarea
              value={form.url}
              autoComplete="off"
              spellCheck={false}
              rows={3}
              placeholder="粘贴供应商或软路由的 http(s):// 刷新链接"
              onChange={(e) => setForm({ ...form, url: e.target.value })}
            />
          </FormField>
          <Switch
            checked={form.allow_local}
            onCheckedChange={(v) => setForm({ ...form, allow_local: v })}
            label="允许本机和内网链接"
            description="换 IP 服务在这台电脑（127.0.0.1 / localhost）或你的局域网（如 192.168.x.x）里时打开；链路本地和云元数据地址始终拒绝。"
          />
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <FormField label="冷却时间（秒）">
              <Input
                type="number"
                min={5}
                max={3600}
                value={form.cooldown_seconds}
                onChange={(e) => setForm({ ...form, cooldown_seconds: Number(e.target.value) })}
              />
            </FormField>
            <FormField
              label="共享切换组（可选）"
              description="不同链接会切换同一批出口时填写相同组名。"
            >
              <Input
                value={form.shared_group}
                maxLength={64}
                onChange={(e) => setForm({ ...form, shared_group: e.target.value })}
              />
            </FormField>
          </div>
          <details>
            <summary className="cursor-pointer text-xs font-medium text-fg-2">高级请求设置（请求方式 / 请求头 / 请求体）</summary>
            <div className="mt-3 flex flex-col gap-3">
              <FormField label="请求方式">
                <Select
                  value={form.method}
                  onChange={(e) => setForm({ ...form, method: e.target.value as RotationSettingsModel["method"] })}
                >
                  <option>GET</option>
                  <option>POST</option>
                </Select>
              </FormField>
              <FormField label="请求头 JSON">
                <Textarea value={headers} onChange={(e) => setHeaders(e.target.value)} autoComplete="off" spellCheck={false} />
              </FormField>
              <FormField label="请求体 JSON（可选）">
                <Textarea value={body} onChange={(e) => setBody(e.target.value)} autoComplete="off" spellCheck={false} />
              </FormField>
            </div>
          </details>
          {loading && <p className="text-xs text-fg-3">正在读取配置…</p>}
          {error && <Banner tone="danger">{error}</Banner>}
          <div className="flex justify-end gap-2">
            <Button variant="ghost" disabled={saving} onClick={onToggle}>
              收起
            </Button>
            <Button variant="primary" disabled={loading} loading={saving} onClick={() => void save()}>
              保存切换设置
            </Button>
          </div>
        </div>
      )}
    </section>
  );
}
