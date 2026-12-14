import { AlertTriangle, ArrowRight, CheckCircle2, Clock, History, RefreshCw, Settings2, XCircle } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router";
import { useQueryClient } from "@tanstack/react-query";
import { isApiError, request } from "../../shared/api/client";
import { cn } from "../../shared/lib/cn";
import { Badge, Banner, Button, Dialog, FormField, Input, Select, Spinner, Switch, Textarea } from "../../ui";
import { editorKeys } from "../editor/api";
import { countryFlag } from "../profiles/format";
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

type Settings = {
  url: string;
  method: "GET" | "POST";
  cooldown_seconds: number;
  shared_group: string;
  headers: Record<string, string>;
  body: object | null;
  allow_local: boolean;
};

const labels: Record<string, string> = {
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
      ? "换 IP 指令已送达，正在持续探测代理通道并核对新出口 IP…"
      : "正在向代理供应商发送换 IP 指令并等待线路重拨…";
    return {
      kind: "running",
      badgeText: labels[job.state] || "正在切换并验证",
      headline: `正在切换出口 IP（已耗时 ${Math.max(1, elapsedSec)} 秒）`,
      summary: stepText,
      boxClass: "border-accent/40 bg-accent/5",
    };
  }

  if (job.state === "verified") {
    return {
      kind: "success",
      badgeText: "已确认换 IP",
      headline: "切换成功 · 新出口 IP 已生效",
      summary: "已通过当前代理通道实测确认出口 IP 改变，主页列表的出口显示已同步更新。",
      boxClass: "border-success/40 bg-success-soft",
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
        `实测当前出口仍然是 ${job.after_ip || job.before_ip}，没有换成新 IP。若 4G/家宽拨号有几秒延迟，可点下方「重新实测当前出口」再次确认。`,
      boxClass: "border-warning/40 bg-warning-soft",
    };
  }

  if (job.state === "failed") {
    return {
      kind: "failed",
      badgeText: "切换失败",
      headline: "切换失败 · 本次未换上新 IP",
      summary: job.message || "换 IP 请求未能完成，当前出口未改变；请检查换 IP 链接或代理商状态。",
      boxClass: "border-danger/40 bg-danger-soft",
    };
  }

  return {
    kind: "failed",
    badgeText: "结果尚未确认",
    headline: "暂未确认换上新 IP · 请点下方实测确认",
    summary:
      job.message ||
      "换 IP 接口响应超时或线路仍在重拨中，系统不会盲目重复请求切换链接；点下方「重新实测当前出口」即可立即查验现在到底是什么 IP。",
    boxClass: "border-warning/40 bg-warning-soft",
  };
}

function RotationBoardContent({
  caps,
  job,
  error,
  busy,
  rechecking,
  uncertain,
  otherRoute,
  cooldownLeft,
  canRotate,
  canEditSettings,
  history,
  onRotate,
  onRecheck,
  onOpenSettings,
  onLoadHistory,
}: {
  caps: Caps | null;
  job: Job | null;
  error: string;
  busy: boolean;
  rechecking: boolean;
  uncertain: string | null;
  otherRoute: boolean;
  cooldownLeft: number;
  canRotate: boolean;
  canEditSettings: boolean;
  history: Job[] | null;
  onRotate: () => void;
  onRecheck: () => void;
  onOpenSettings?: () => void;
  onLoadHistory?: () => void;
}) {
  const [nowSec, setNowSec] = useState(() => Math.floor(Date.now() / 1000));
  const isRunningJob = Boolean(job && ["queued", "running"].includes(job.state));

  useEffect(() => {
    if (!isRunningJob) return;
    const timer = setInterval(() => setNowSec(Math.floor(Date.now() / 1000)), 1000);
    return () => clearInterval(timer);
  }, [isRunningJob]);

  const startedAt = job?.attempted_at || job?.created_at || nowSec;
  const elapsedSec = Math.max(1, nowSec - Math.floor(startedAt));
  const verdict = job ? deriveVerdict(job, elapsedSec) : null;
  const checkedTime = formatClock(job?.checked_at || job?.attempted_at || job?.created_at);
  const sharedCount = caps?.affected_profile_ids?.length ?? job?.affected_profile_ids?.length ?? 0;

  return (
    <div className="flex flex-col gap-3.5">
      {(caps?.shared || job?.shared) && sharedCount > 1 && (
        <Banner tone="warning">
          共享代理线路：本次换 IP 会同时影响绑定该线路的 <strong>{sharedCount}</strong> 个环境。
        </Banner>
      )}

      {error && <Banner tone="danger">{error}</Banner>}

      {uncertain && (
        <div className="flex items-center justify-between gap-2 rounded-md border border-warning/40 bg-warning-soft px-3 py-2 text-xs">
          <span>上一次请求响应中断，可复用原请求编号安全查询结果（不会重复消耗换 IP 次数）。</span>
          <Button size="sm" disabled={busy} onClick={onRotate}>
            查询本次请求
          </Button>
        </div>
      )}

      {!job && !uncertain && !error && (
        <div className="rounded-lg border border-border bg-surface-2 p-4">
          {canRotate ? (
            <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
              <div>
                <p className="text-sm font-medium text-fg">准备就绪：可一键更换当前 SOCKS5 出口 IP</p>
                <p className="mt-1 text-xs text-fg-2">
                  系统会先记录当前旧 IP → 调用换 IP 链接 → 自动实测新出口 IP 并给出明确的成功/失败对比结果。
                </p>
              </div>
              <Button
                variant="primary"
                icon={<RefreshCw className="h-3.5 w-3.5" />}
                loading={busy}
                disabled={cooldownLeft > 0}
                onClick={onRotate}
              >
                {cooldownLeft > 0 ? `冷却中 (${cooldownLeft}s)` : "立即一键切换 IP"}
              </Button>
            </div>
          ) : (
            <div className="flex flex-col gap-2.5 sm:flex-row sm:items-center sm:justify-between">
              <div>
                <p className="text-sm font-medium text-fg">当前代理尚未配置「一键换 IP 链接」</p>
                <p className="mt-1 text-xs text-fg-2">
                  {caps?.reason || "粘贴代理商或软路由提供的换 IP 刷新接口（HTTP/HTTPS）后，即可在此一键换 IP 并实时看结果。"}
                </p>
              </div>
              {canEditSettings && onOpenSettings && (
                <Button size="sm" variant="secondary" icon={<Settings2 className="h-3.5 w-3.5" />} onClick={onOpenSettings}>
                  配置换 IP 链接
                </Button>
              )}
            </div>
          )}
        </div>
      )}

      {job && verdict && (
        <div role="status" className={cn("rounded-lg border p-4 transition-colors", verdict.boxClass)}>
          {/* Top Verdict Header */}
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="flex items-start gap-2.5">
              {verdict.kind === "running" && <Spinner className="mt-0.5 h-5 w-5 shrink-0 text-accent" />}
              {verdict.kind === "success" && <CheckCircle2 className="mt-0.5 h-5 w-5 shrink-0 text-success" aria-hidden />}
              {verdict.kind === "unchanged" && <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-warning" aria-hidden />}
              {verdict.kind === "failed" && <XCircle className="mt-0.5 h-5 w-5 shrink-0 text-danger" aria-hidden />}
              <div>
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-base font-semibold text-fg">{verdict.headline}</span>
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
              <span className="inline-flex items-center gap-1 text-[11px] text-fg-3">
                <Clock className="h-3 w-3" aria-hidden />
                核验于 {checkedTime}
              </span>
            )}
          </div>

          {/* 3-Step Visual Progress Tracker */}
          <div className="mt-3 grid grid-cols-3 gap-1.5 rounded-md border border-border/70 bg-surface/80 px-2.5 py-2 text-[11px]">
            <div className="flex items-center gap-1.5">
              <span
                className={cn(
                  "inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full text-[10px] font-semibold",
                  job.before_ip ? "bg-success/20 text-success" : isRunningJob ? "bg-accent/20 text-accent" : "bg-surface-2 text-fg-3",
                )}
              >
                1
              </span>
              <span className="truncate text-fg-2">{job.before_ip ? "原出口已记录" : "记录原出口"}</span>
            </div>
            <div className="flex items-center gap-1.5">
              <span
                className={cn(
                  "inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full text-[10px] font-semibold",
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
              <span className="truncate text-fg-2">
                {job.request_responded ? "换 IP 指令已送达" : job.state === "failed" ? "指令请求失败" : isRunningJob ? "发送换 IP 指令…" : "接口超时/重拨"}
              </span>
            </div>
            <div className="flex items-center gap-1.5">
              <span
                className={cn(
                  "inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full text-[10px] font-semibold",
                  verdict.kind === "success"
                    ? "bg-success/20 text-success"
                    : isRunningJob
                      ? "bg-accent/20 text-accent"
                      : "bg-warning/20 text-warning",
                )}
              >
                3
              </span>
              <span className="truncate text-fg-2">
                {verdict.kind === "success" ? "新 IP 验证通过" : isRunningJob ? "实测新出口中…" : "出口对比完成"}
              </span>
            </div>
          </div>

          {/* Side-by-Side Before -> After IP Comparison Cards */}
          <div className="mt-3 grid grid-cols-1 items-center gap-2 sm:grid-cols-[minmax(0,1fr)_28px_minmax(0,1fr)]">
            <div className="rounded-md border border-border bg-surface px-3 py-2.5">
              <div className="text-[11px] font-medium text-fg-3">切换前 · 原出口 IP</div>
              <div className="mt-1 font-mono text-sm font-semibold text-fg">{job.before_ip || "未测出原 IP"}</div>
              {formatGeo(job.before_geo) && <div className="mt-0.5 truncate text-xs text-fg-2">{formatGeo(job.before_geo)}</div>}
            </div>

            <div className="hidden justify-center text-fg-3 sm:flex">
              <ArrowRight className="h-4 w-4" aria-hidden />
            </div>

            <div
              className={cn(
                "rounded-md border bg-surface px-3 py-2.5",
                verdict.kind === "success"
                  ? "border-success/50 ring-1 ring-success/20"
                  : verdict.kind === "unchanged"
                    ? "border-warning/50"
                    : "border-border",
              )}
            >
              <div className="flex items-center justify-between gap-1">
                <span className="text-[11px] font-medium text-fg-3">切换后 · 当前实测出口 IP</span>
                {verdict.kind === "success" && <span className="text-[11px] font-semibold text-success">已换新 ✓</span>}
                {verdict.kind === "unchanged" && <span className="text-[11px] font-semibold text-warning">未变化</span>}
              </div>
              <div
                className={cn(
                  "mt-1 font-mono text-sm font-semibold",
                  verdict.kind === "success" ? "text-success" : verdict.kind === "unchanged" ? "text-warning" : "text-fg",
                )}
              >
                {isRunningJob
                  ? job.after_ip && job.after_ip !== job.before_ip
                    ? job.after_ip
                    : "正在探测新 IP…"
                  : job.after_ip || "暂未测通（点下方实测）"}
              </div>
              {formatGeo(job.after_geo) && <div className="mt-0.5 truncate text-xs text-fg-2">{formatGeo(job.after_geo)}</div>}
            </div>
          </div>

          {/* Compact single-line summary preserving screen-reader & test matching (e.g. "203.0.113.1 → 203.0.113.2") */}
          <p className="mt-2 font-mono text-xs text-fg-2">
            对比摘要：{job.before_ip || "原 IP 未知"} →{" "}
            {isRunningJob ? job.after_ip || "正在等待新 IP" : job.after_ip || "待重新实测"}
          </p>

          {otherRoute && (
            <p className="mt-1.5 text-xs text-fg-2">
              注：这是同一共享代理正在进行的切换任务；你可点击下方「重新实测当前出口」单独验证本环境路径。
            </p>
          )}
          {job.requires_reconnect && verdict.kind === "success" && (
            <p className="mt-1.5 text-xs text-fg-2">
              提示：如果该浏览器窗口当前正开着，建议重开一次窗口以让 WebRTC 指纹与新出口 IP 完全对齐。
            </p>
          )}

          {/* Dashboard Action Buttons */}
          <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-border/60 pt-3">
            {!isRunningJob && (
              <Button
                size="sm"
                variant={verdict.kind === "success" ? "secondary" : "primary"}
                icon={<RefreshCw className="h-3.5 w-3.5" />}
                loading={rechecking}
                onClick={onRecheck}
              >
                重新实测当前出口
              </Button>
            )}
            {!isRunningJob && canRotate && (
              <Button
                size="sm"
                variant="secondary"
                disabled={busy || rechecking || cooldownLeft > 0}
                loading={busy}
                onClick={onRotate}
              >
                {cooldownLeft > 0 ? `再次换 IP（冷却 ${cooldownLeft}s）` : "再次一键换 IP"}
              </Button>
            )}
            {canEditSettings && onOpenSettings && (
              <Button size="sm" variant="ghost" icon={<Settings2 className="h-3.5 w-3.5" />} onClick={onOpenSettings}>
                切换链接设置
              </Button>
            )}
            {onLoadHistory && (
              <Button size="sm" variant="ghost" icon={<History className="h-3.5 w-3.5" />} onClick={onLoadHistory}>
                历史记录
              </Button>
            )}
          </div>
        </div>
      )}

      {history && (
        <div className="flex flex-col gap-2">
          <div className="text-xs font-medium text-fg-2">最近切换记录</div>
          {history.length === 0 ? (
            <p className="text-xs text-fg-3">还没有切换记录</p>
          ) : (
            <div className="max-h-44 space-y-1.5 overflow-y-auto pr-1">
              {history.slice(0, 10).map((row) => (
                <div key={row.id} className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-surface-2 px-2.5 py-2 text-xs">
                  <div className="flex items-center gap-2">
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
                      {labels[row.state] || row.state}
                    </Badge>
                    <span className="font-mono">
                      {row.before_ip || "未知"} → {row.after_ip || "未测出"}
                    </span>
                  </div>
                  <span className="text-[11px] text-fg-3">
                    {row.created_at ? new Date(row.created_at * 1000).toLocaleString("zh-CN") : ""}
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function useProxyRotationController({
  proxyId,
  profileId,
  configured,
}: {
  proxyId?: string | null;
  profileId?: string;
  configured?: boolean;
}) {
  const cache = useQueryClient();
  const [caps, setCaps] = useState<Caps | null>(null);
  const [error, setError] = useState("");
  const [job, setJob] = useState<Job | null>(null);
  const [busy, setBusy] = useState(false);
  const [rechecking, setRechecking] = useState(false);
  const [history, setHistory] = useState<Job[] | null>(null);
  const [cooldownLeft, setCooldownLeft] = useState(0);

  const id = proxyId || caps?.proxy_id || null;
  const intentKey = `proxy-rotation:${id ?? ""}:${profileId ?? ""}`;
  const [uncertain, setUncertain] = useState<string | null>(() => sessionStorage.getItem(intentKey));
  const submitting = useRef(false);

  useEffect(() => {
    setUncertain(sessionStorage.getItem(intentKey));
  }, [intentKey]);

  const reloadCaps = () => {
    if (profileId) {
      request<Caps>(`/api/profiles/${enc(profileId)}/proxy-capabilities`)
        .then((v) => setCaps(v))
        .catch((e) => setError(e instanceof Error ? e.message : String(e)));
    } else if (proxyId) {
      request<Caps>(`/api/proxy-presets/${enc(proxyId)}/capabilities`)
        .then((v) => setCaps(v))
        .catch(() => {});
    }
  };

  useEffect(() => {
    let active = true;
    if (profileId) {
      request<Caps>(`/api/profiles/${enc(profileId)}/proxy-capabilities`)
        .then((v) => {
          if (!active) return;
          setCaps(v);
          if (v.proxy_id) {
            request<Job[]>(`/api/proxy-presets/${enc(v.proxy_id)}/rotations`)
              .then((rows) => {
                if (active && rows[0]) setJob((prev) => prev ?? rows[0]!);
              })
              .catch(() => {});
          }
        })
        .catch((e) => {
          if (active) setError(e.message);
        });
    }
    return () => {
      active = false;
    };
  }, [profileId]);

  useEffect(() => {
    if (!job?.next_allowed_at) {
      setCooldownLeft(0);
      return;
    }
    const update = () => {
      const rem = Math.max(0, Math.ceil((job.next_allowed_at ?? 0) - Date.now() / 1000));
      setCooldownLeft(rem);
    };
    update();
    const timer = setInterval(update, 1000);
    return () => clearInterval(timer);
  }, [job?.next_allowed_at]);

  useEffect(() => {
    if (!job || !["queued", "running"].includes(job.state)) return;
    let active = true;
    const timer = setTimeout(() => {
      request<Job>(`/api/proxy-rotations/${enc(job.id)}`)
        .then((v) => {
          if (active) {
            setJob(v);
            if (!["queued", "running"].includes(v.state)) {
              void cache.invalidateQueries({ queryKey: ["profiles"] });
            }
          }
        })
        .catch((e) => {
          if (active) {
            setError(`无法读取结果：${e.message}。不要重新触发切换，请稍后点「重新实测当前出口」。`);
          }
        });
    }, 1500);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [job, cache]);

  const rotate = async () => {
    const targetId = id;
    if (!targetId || submitting.current) return false;
    submitting.current = true;
    setBusy(true);
    setError("");
    setHistory(null);
    let requestId = uncertain;
    try {
      if (!requestId) {
        const capability = await request<Caps>(`/api/proxy-presets/${enc(targetId)}/capabilities`);
        setCaps(capability);
        if (!capability.can_rotate_ip) throw new Error(capability.reason || "未配置切换链接");
        requestId = crypto.randomUUID();
        sessionStorage.setItem(intentKey, requestId);
        setUncertain(requestId);
      }
      const value = await request<Job>(`/api/proxy-presets/${enc(targetId)}/rotate`, {
        method: "POST",
        body: { request_id: requestId, profile_id: profileId ?? null },
      });
      setJob(value);
      sessionStorage.removeItem(intentKey);
      setUncertain(null);
      return true;
    } catch (e) {
      if (isApiError(e) && e.kind === "http" && e.status !== null && e.status < 500) {
        sessionStorage.removeItem(intentKey);
        setUncertain(null);
        requestId = null;
      }
      setError(
        requestId
          ? "请求结果未知。请查询本次请求，系统会复用原编号，避免重复切换。"
          : e instanceof Error
            ? e.message
            : String(e),
      );
      return false;
    } finally {
      setBusy(false);
      submitting.current = false;
    }
  };

  const recheck = async () => {
    if (!job || rechecking) return;
    setRechecking(true);
    setError("");
    try {
      const updated = await request<Job>(`/api/proxy-rotations/${enc(job.id)}/recheck`, {
        method: "POST",
        timeoutMs: 30_000,
      });
      setJob(updated);
      void cache.invalidateQueries({ queryKey: ["profiles"] });
    } catch (e) {
      // Fallback to GET if endpoint returns 404 in older mocks
      if (isApiError(e) && e.status === 404) {
        try {
          setJob(await request<Job>(`/api/proxy-rotations/${enc(job.id)}`));
          return;
        } catch (inner) {
          setError(inner instanceof Error ? inner.message : String(inner));
          return;
        }
      }
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setRechecking(false);
    }
  };

  const loadHistory = async () => {
    if (!id) return;
    setError("");
    try {
      const rows = await request<Job[]>(`/api/proxy-presets/${enc(id)}/rotations`);
      setHistory(rows);
      if (rows[0] && (!job || ["queued", "running"].includes(rows[0].state))) {
        setJob(rows[0]);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  const available = profileId ? Boolean(caps?.can_rotate_ip) : Boolean(configured ?? caps?.can_rotate_ip);
  const pending = busy || Boolean(job && ["queued", "running"].includes(job.state));
  const otherRoute = Boolean(
    job && job.proxy_id !== undefined && (job.proxy_id !== id || (job.profile_id ?? null) !== (profileId ?? null)),
  );

  return {
    id,
    caps,
    job,
    error,
    busy,
    rechecking,
    history,
    uncertain,
    available,
    pending,
    otherRoute,
    cooldownLeft,
    rotate,
    recheck,
    loadHistory,
    reloadCaps,
    invalidatePresets: () => void cache.invalidateQueries({ queryKey: editorKeys.proxyPresets }),
  };
}

/**
 * Standalone 1-step IP Rotation Status Board opened directly from a homepage row
 * (eliminates the old double-nested dialog).
 */
export function ProxyIpRotationDialog({
  profile,
  autoTrigger = false,
  onClose,
}: {
  profile: Profile;
  autoTrigger?: boolean;
  onClose: () => void;
}) {
  const ctrl = useProxyRotationController({ proxyId: profile.proxy_id, profileId: profile.id });
  const [settingsOpen, setSettingsOpen] = useState(false);
  const autoTriggered = useRef(false);

  useEffect(() => {
    if (autoTrigger && !autoTriggered.current && ctrl.available && !ctrl.pending && ctrl.cooldownLeft === 0) {
      autoTriggered.current = true;
      void ctrl.rotate();
    }
  }, [autoTrigger, ctrl]);

  return (
    <>
      <Dialog
        open
        onOpenChange={(v) => !v && onClose()}
        title="IP 切换结果"
        description={`环境「${profile.name}」· 实测核对切换前后真实出口 IP，是否换新一眼看清。`}
        footer={<Button onClick={onClose}>关闭</Button>}
      >
        <RotationBoardContent
          caps={ctrl.caps}
          job={ctrl.job}
          error={ctrl.error}
          busy={ctrl.busy}
          rechecking={ctrl.rechecking}
          uncertain={ctrl.uncertain}
          otherRoute={ctrl.otherRoute}
          cooldownLeft={ctrl.cooldownLeft}
          canRotate={ctrl.available}
          canEditSettings={Boolean(ctrl.id)}
          history={ctrl.history}
          onRotate={() => void ctrl.rotate()}
          onRecheck={() => void ctrl.recheck()}
          onOpenSettings={ctrl.id ? () => setSettingsOpen(true) : undefined}
          onLoadHistory={ctrl.id ? () => void ctrl.loadHistory() : undefined}
        />
      </Dialog>
      {settingsOpen && ctrl.id && (
        <RotationSettings
          proxyId={ctrl.id}
          onClose={() => setSettingsOpen(false)}
          onSaved={() => {
            setSettingsOpen(false);
            ctrl.invalidatePresets();
            ctrl.reloadCaps();
          }}
        />
      )}
    </>
  );
}

export function ProxyIpActions({
  proxyId,
  profileId,
  configured,
  editable = false,
}: {
  proxyId?: string | null;
  profileId?: string;
  configured?: boolean;
  editable?: boolean;
}) {
  const navigate = useNavigate();
  const ctrl = useProxyRotationController({ proxyId, profileId, configured });
  const [open, setOpen] = useState(false);
  const [settings, setSettings] = useState(false);

  const handleEnterRotatePage = () => {
    if (profileId) {
      navigate(`/profiles/${enc(profileId)}/rotate-ip`);
    } else if (ctrl.id) {
      navigate(`/resources/proxies/${enc(ctrl.id)}/rotate-ip`);
    }
  };

  const handleRecords = async () => {
    setOpen(true);
    await ctrl.loadHistory();
  };

  return (
    <div className="mt-2 flex flex-wrap items-center gap-1.5 font-sans text-xs" onClick={(e) => e.stopPropagation()}>
      <Button
        size="sm"
        disabled={!ctrl.id && !profileId}
        onClick={handleEnterRotatePage}
      >
        一键换 IP
      </Button>
      {editable && ctrl.id && (
        <Button size="sm" variant="ghost" onClick={() => setSettings(true)}>
          切换链接
        </Button>
      )}
      {ctrl.id && (
        <Button size="sm" variant="ghost" onClick={() => void handleRecords()}>
          切换记录
        </Button>
      )}
      {!ctrl.available && (
        <span className="text-fg-3">{ctrl.caps?.reason || (ctrl.error ? "关联需要检查" : "未配置 IP 切换")}</span>
      )}
      {ctrl.caps?.shared && (
        <span className="text-fg-3">共享切换 · {ctrl.caps.affected_profile_ids?.length ?? 0} 个环境</span>
      )}
      {settings && ctrl.id && (
        <RotationSettings
          proxyId={ctrl.id}
          onClose={() => setSettings(false)}
          onSaved={() => {
            setSettings(false);
            ctrl.invalidatePresets();
            ctrl.reloadCaps();
          }}
        />
      )}
      <Dialog
        open={open}
        onOpenChange={setOpen}
        title="IP 切换结果"
        description="通过当前实际连接路径实测核对切换前后的出口 IP，明确确认是否切换成功。"
        footer={<Button onClick={() => setOpen(false)}>关闭</Button>}
      >
        <RotationBoardContent
          caps={ctrl.caps}
          job={ctrl.job}
          error={ctrl.error}
          busy={ctrl.busy}
          rechecking={ctrl.rechecking}
          uncertain={ctrl.uncertain}
          otherRoute={ctrl.otherRoute}
          cooldownLeft={ctrl.cooldownLeft}
          canRotate={ctrl.available}
          canEditSettings={Boolean(editable && ctrl.id)}
          history={ctrl.history}
          onRotate={() => void ctrl.rotate()}
          onRecheck={() => void ctrl.recheck()}
          onOpenSettings={editable && ctrl.id ? () => setSettings(true) : undefined}
          onLoadHistory={ctrl.id ? () => void ctrl.loadHistory() : undefined}
        />
      </Dialog>
    </div>
  );
}

function RotationSettings({ proxyId, onClose, onSaved }: { proxyId: string; onClose: () => void; onSaved: () => void }) {
  const [form, setForm] = useState<Settings>({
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
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let active = true;
    request<Settings>(`/api/proxy-presets/${enc(proxyId)}/rotation-settings`)
      .then((v) => {
        if (active) {
          setForm({ ...v, allow_local: Boolean(v.allow_local) });
          setHeaders(JSON.stringify(v.headers));
          setBody(v.body ? JSON.stringify(v.body) : "");
        }
      })
      .catch((e) => {
        if (active) setError(e.message);
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [proxyId]);

  const save = async () => {
    setSaving(true);
    setError("");
    try {
      const h = JSON.parse(headers || "{}");
      const b = body.trim() ? JSON.parse(body) : null;
      if (typeof h !== "object" || Array.isArray(h) || h === null || Object.values(h).some((v) => typeof v !== "string")) {
        throw new Error("请求头应是字符串值的 JSON 对象");
      }
      await request(`/api/proxy-presets/${enc(proxyId)}/rotation-settings`, {
        method: "PUT",
        body: { ...form, url: form.url.trim(), headers: h, body: b },
      });
      onSaved();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog
      open
      onOpenChange={(v) => {
        if (!v) onClose();
      }}
      title="配置一键换 IP"
      description="粘贴供应商提供的刷新链接。保存不会调用链接；清空链接保存可关闭此能力。"
      dismissible={!saving}
      footer={
        <>
          <Button variant="ghost" disabled={saving} onClick={onClose}>
            取消
          </Button>
          <Button disabled={loading} loading={saving} onClick={() => void save()}>
            保存切换设置
          </Button>
        </>
      }
    >
      <div className="flex flex-col gap-4">
        <FormField label="换 IP 链接">
          <Textarea
            value={form.url}
            autoComplete="off"
            spellCheck={false}
            rows={3}
            placeholder="粘贴供应商的 http(s):// 刷新链接"
            onChange={(e) => setForm({ ...form, url: e.target.value })}
          />
        </FormField>
        <Switch
          checked={form.allow_local}
          onCheckedChange={(v) => setForm({ ...form, allow_local: v })}
          label="允许本机和内网链接"
          description="换 IP 服务在这台电脑（127.0.0.1 / localhost）或你的局域网（如 192.168.x.x）里时打开；链路本地和云元数据地址始终拒绝。"
        />
        <p className="text-xs text-fg-2">
          链接与认证信息加密保存。Agent 工具仅返回能力和操作结果，不返回原始链接。链接由 Manager 的管理网络发起，不通过正在切换的 SOCKS5。
        </p>
        <FormField label="冷却时间（秒）">
          <Input
            type="number"
            min={5}
            max={3600}
            value={form.cooldown_seconds}
            onChange={(e) => setForm({ ...form, cooldown_seconds: Number(e.target.value) })}
          />
        </FormField>
        <FormField label="共享切换组（可选）" description="不同链接会切换同一批出口时，填写相同组名。相同链接自动共用锁和冷却时间。">
          <Input value={form.shared_group} maxLength={64} onChange={(e) => setForm({ ...form, shared_group: e.target.value })} />
        </FormField>
        <details>
          <summary className="cursor-pointer text-sm text-fg-2">高级请求设置</summary>
          <div className="mt-3 flex flex-col gap-3">
            <FormField label="请求方式">
              <Select value={form.method} onChange={(e) => setForm({ ...form, method: e.target.value as Settings["method"] })}>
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
        {loading && <p>正在读取配置…</p>}
        {error && <Banner tone="danger">{error}</Banner>}
      </div>
    </Dialog>
  );
}
