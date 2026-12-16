import { Activity, ArrowLeftRight, Bug, CheckCircle2, Copy, Eraser, Flame, FolderInput, FolderOutput, Link2, MapPin, MonitorPlay, MoreHorizontal, Pencil, Pin, Play, RefreshCw, RotateCcw, Sparkles, Square, Trash2 } from "lucide-react";
import { lazy, memo, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent, type MouseEvent, type UIEvent } from "react";
import { cn } from "../../shared/lib/cn";
import { matchesCombo } from "../../shared/lib/hotkeys";
import { Badge, Button, Checkbox, IconButton, Menu, MenuItem, MenuSeparator, Spinner, StatusDot, Table, TD, TH, THead, TR, useToast } from "../../ui";
import { AgentLeaseBadge } from "./AgentLeaseBadge";
import { NameField } from "./NameField";
import type { NurseryBadgeInfo } from "./nurseryStatus";
import {
  deviceText,
  engineLabel,
  formatDateTime,
  groupOf,
  isRunning,
  leaseOf,
  lastState,
  launchFailureReason,
  locationText,
  locationTitle,
  platformLabel,
  proxyHost,
  proxyType,
  screenText,
  seatFreeInfo,
  timezoneText,
  UNGROUPED,
} from "./format";
import type { LaunchOptions } from "./launch";
import { NoteField } from "./NoteField";
import type { LaunchMode, Profile, ProfileGroup } from "./types";

export interface RowActions {
  launch: (profile: Profile, mode: LaunchMode, options?: LaunchOptions) => void;
  stop: (profile: Profile) => void;
  edit: (profile: Profile) => void;
  rotateIp: (profile: Profile) => void;
  openViewer: (profile: Profile) => void;
  duplicate: (profile: Profile) => void;
  trash: (profile: Profile) => void;
  burn: (profile: Profile) => void;
  moveToGroup?: (profile: Profile, targetGroup: string) => void;
}

const INTERACTIVE = "button, a, input, textarea, select, [role=checkbox], [role=menuitem]";
export const VIRTUAL_ROW_HEIGHT = 54;
export const VIRTUAL_OVERSCAN = 4;
export const VIRTUALIZE_THRESHOLD = 30;

const FingerprintReportDialog = lazy(() => import("./FingerprintReportDialog").then((m) => ({ default: m.FingerprintReportDialog })));
const ResetProfileDialog = lazy(() => import("./ResetProfileDialog").then((m) => ({ default: m.ResetProfileDialog })));
const SwitchProxyDialog = lazy(() => import("./SwitchProxyDialog").then((m) => ({ default: m.SwitchProxyDialog })));

interface ProfileRowProps {
  profile: Profile;
  index: number;
  isSelected: boolean;
  isBusy: boolean;
  isActive: boolean;
  isPinned: boolean;
  isLastOpened: boolean;
  isLastEdited: boolean;
  isWarmingBusy: boolean;
  hasNurseryColumn: boolean;
  nurseryBadge?: NurseryBadgeInfo;
  showGroup: boolean;
  showDevice: boolean;
  showNotes: boolean;
  virtualActive: boolean;
  moveGroups?: readonly ProfileGroup[];
  actions: RowActions;
  onToggle: (id: string) => void;
  onTogglePin?: (id: string) => void;
  onWarmOnce?: (profile: Profile) => void;
  onRowKeyDown: (event: KeyboardEvent<HTMLTableRowElement>, profile: Profile, index: number) => void;
  onRowDoubleClick: (event: MouseEvent<HTMLTableRowElement>, profile: Profile) => void;
  onCopyCdp: (profile: Profile) => void;
  onOpenSelfCheck: (profile: Profile) => void;
  onOpenReset: (profile: Profile) => void;
  onOpenSwitchProxy: (profile: Profile) => void;
}

const ProfileRow = memo(function ProfileRow({
  profile,
  index,
  isSelected,
  isBusy,
  isActive,
  isPinned,
  isLastOpened,
  isLastEdited,
  isWarmingBusy,
  hasNurseryColumn,
  nurseryBadge,
  showGroup,
  showDevice,
  showNotes,
  virtualActive,
  moveGroups,
  actions,
  onToggle,
  onTogglePin,
  onWarmOnce,
  onRowKeyDown,
  onRowDoubleClick,
  onCopyCdp,
  onOpenSelfCheck,
  onOpenReset,
  onOpenSwitchProxy,
}: ProfileRowProps) {
  const running = isRunning(profile);
  const state = lastState(profile);
  const lease = running ? leaseOf(profile) : null;
  const seatFree = seatFreeInfo(profile);
  const currentGroup = groupOf(profile);
  const otherGroups = actions.moveToGroup
    ? (moveGroups ?? []).filter((g) => g.name !== UNGROUPED && g.name !== currentGroup)
    : [];
  const canMoveBackToHome = Boolean(actions.moveToGroup) && currentGroup !== UNGROUPED;
  const recentKind = isLastOpened && isLastEdited ? "both" : isLastOpened ? "opened" : isLastEdited ? "edited" : undefined;
  const recentFrameClass =
    !isSelected && recentKind === "both"
      ? "[&>td]:!bg-info-soft/50 [&>td]:shadow-[inset_0_1.5px_0_0_rgb(var(--c-info)/0.65),inset_0_-1.5px_0_0_rgb(var(--c-info)/0.65)] [&>td:first-child]:shadow-[inset_4px_0_0_0_rgb(var(--c-success)),inset_0_1.5px_0_0_rgb(var(--c-info)/0.65),inset_0_-1.5px_0_0_rgb(var(--c-info)/0.65)] [&>td:last-child]:shadow-[inset_-1.5px_0_0_0_rgb(var(--c-info)/0.65),inset_0_1.5px_0_0_rgb(var(--c-info)/0.65),inset_0_-1.5px_0_0_rgb(var(--c-info)/0.65)]"
      : !isSelected && recentKind === "opened"
        ? "[&>td]:!bg-success-soft/50 [&>td]:shadow-[inset_0_1.5px_0_0_rgb(var(--c-success)/0.6),inset_0_-1.5px_0_0_rgb(var(--c-success)/0.6)] [&>td:first-child]:shadow-[inset_4px_0_0_0_rgb(var(--c-success)),inset_0_1.5px_0_0_rgb(var(--c-success)/0.6),inset_0_-1.5px_0_0_rgb(var(--c-success)/0.6)] [&>td:last-child]:shadow-[inset_-1.5px_0_0_0_rgb(var(--c-success)/0.6),inset_0_1.5px_0_0_rgb(var(--c-success)/0.6),inset_0_-1.5px_0_0_rgb(var(--c-success)/0.6)]"
        : !isSelected && recentKind === "edited"
          ? "[&>td]:!bg-info-soft/55 [&>td]:shadow-[inset_0_1.5px_0_0_rgb(var(--c-info)/0.6),inset_0_-1.5px_0_0_rgb(var(--c-info)/0.6)] [&>td:first-child]:shadow-[inset_4px_0_0_0_rgb(var(--c-info)),inset_0_1.5px_0_0_rgb(var(--c-info)/0.6),inset_0_-1.5px_0_0_rgb(var(--c-info)/0.6)] [&>td:last-child]:shadow-[inset_-1.5px_0_0_0_rgb(var(--c-info)/0.6),inset_0_1.5px_0_0_rgb(var(--c-info)/0.6),inset_0_-1.5px_0_0_rgb(var(--c-info)/0.6)]"
          : "";

  return (
    <TR
      data-row
      data-row-index={index}
      data-profile-id={profile.id}
      data-recent={recentKind}
      data-seat-free={seatFree.free ? "true" : undefined}
      noFade={virtualActive}
      tabIndex={0}
      aria-label={profile.name}
      selected={isSelected}
      className={cn(
        "cursor-default focus-visible:outline-offset-[-2px]",
        isActive && !isSelected && !recentKind && "[&>td]:bg-surface-2",
        recentFrameClass,
      )}
      onKeyDown={(event) => onRowKeyDown(event, profile, index)}
      onDoubleClick={(event) => onRowDoubleClick(event, profile)}
    >
      <TD className="pl-3 pr-0">
        <Checkbox aria-label={`选择「${profile.name}」`} checked={isSelected} onCheckedChange={() => onToggle(profile.id)} />
      </TD>
      <TD className="tabular px-1 text-right text-xs text-fg-3">{index + 1}</TD>
      <TD className="py-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <NameField profile={profile} />
          {seatFree.free && (
            <span className="shrink-0" title={seatFree.reason}>
              <Badge tone="accent" className="h-4 rounded-full px-1.5 text-[11px] font-semibold">
                不占名额
              </Badge>
            </span>
          )}
          {isLastOpened && (
            <span className="shrink-0" title={`最近一次打开时间：${formatDateTime(profile.last_opened_at)}`}>
              <Badge tone="success" className="h-4 rounded-full px-1.5 text-[11px] font-semibold">
                最近打开
              </Badge>
            </span>
          )}
          {isLastEdited && (
            <span
              className="shrink-0"
              title={`最近一次修改时间：${formatDateTime(profile.last_edited_at || profile.updated_at)}`}
            >
              <Badge tone="info" className="h-4 rounded-full px-1.5 text-[11px] font-semibold">
                最近修改
              </Badge>
            </span>
          )}
          {(profile.google_account_count ?? 0) >= 2 && (
            <span
              className="shrink-0"
              title={`该浏览器同时登录了 ${profile.google_account_count} 个 Gmail 账号，共用同一 Google 会话袋极易连坐触发手机验证，建议一环境一账号`}
            >
              <Badge tone="danger" className="rounded-full">
                多号同窗 · {profile.google_account_count}
              </Badge>
            </span>
          )}
          {nurseryBadge && (
            <span className="shrink-0" title={nurseryBadge.detail}>
              <Badge tone={nurseryBadge.tone}>
                {nurseryBadge.ready && <CheckCircle2 className="h-3 w-3 shrink-0" aria-hidden />}
                {nurseryBadge.warming && <Spinner className="h-3 w-3 shrink-0" />}
                {nurseryBadge.label}
              </Badge>
            </span>
          )}
          {isPinned && <Pin aria-label="已置顶" className="h-3 w-3 shrink-0 text-accent" />}
          {profile.disposable && <Badge tone="warning">一次性</Badge>}
        </div>
        <div className="truncate text-xs text-fg-3">
          {[engineLabel(profile), profile.account_platform].filter(Boolean).join(" · ")}
        </div>
        {profile.tags && profile.tags.length > 0 && (
          <div className="mt-0.5 flex min-w-0 gap-1 overflow-hidden">
            {profile.tags.map((tag) => (
              <Badge key={tag.tag} className="h-4 shrink-0 px-1 text-[11px]">
                {tag.tag}
              </Badge>
            ))}
          </div>
        )}
        {lease && <AgentLeaseBadge profile={profile} lease={lease} />}
      </TD>
      {showGroup && (
        <TD className="truncate text-fg-2" title={groupOf(profile)}>
          {groupOf(profile)}
        </TD>
      )}
      <TD className="py-2">
        <div className="flex min-w-0 items-center gap-1">
          <button
            type="button"
            disabled={isBusy}
            onClick={() => onOpenSwitchProxy(profile)}
            onDoubleClick={(event) => event.stopPropagation()}
            title={`${proxyHost(profile)}（点击直接在主页选择或修改 SOCKS5 / 其他代理 IP）`}
            className="group/proxy -ml-1 inline-flex min-w-0 items-center gap-1 rounded px-1 py-0.5 text-left font-mono text-xs text-fg transition-colors hover:bg-surface-2 hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30 disabled:opacity-50"
          >
            <span className="truncate">{proxyHost(profile)}</span>
            <Pencil
              className="h-2.5 w-2.5 shrink-0 text-fg-3 opacity-0 transition-opacity group-hover/proxy:opacity-100 group-focus-visible/proxy:opacity-100"
              aria-hidden
            />
          </button>
          <button
            type="button"
            disabled={isBusy}
            onClick={() => onOpenSwitchProxy(profile)}
            onDoubleClick={(event) => event.stopPropagation()}
            title="切换代理并同步 WebRTC / 时区指纹"
            aria-label={`切换「${profile.name}」的代理`}
            className="inline-flex h-5 shrink-0 items-center gap-0.5 rounded border border-border bg-surface-2 px-1.5 text-[11px] font-medium text-fg-2 transition-colors hover:border-accent/50 hover:text-accent disabled:opacity-50"
          >
            <ArrowLeftRight className="h-2.5 w-2.5" aria-hidden />
            换代理
          </button>
          {profile.proxy?.toLowerCase().startsWith("socks5://") && (
            <button
              type="button"
              disabled={isBusy}
              onClick={() => actions.rotateIp(profile)}
              onDoubleClick={(event) => event.stopPropagation()}
              title="进入一键换 IP 专页（进入后点击按钮才开始切换出口 IP）"
              aria-label={`一键换 IP「${profile.name}」`}
              className="inline-flex h-5 shrink-0 items-center gap-0.5 rounded border border-border bg-surface-2 px-1.5 text-[11px] font-medium text-fg-2 transition-colors hover:border-accent/50 hover:text-accent disabled:opacity-50"
            >
              <RefreshCw className="h-2.5 w-2.5" aria-hidden />
              一键换 IP
            </button>
          )}
        </div>
        <div className="flex min-w-0 items-center gap-1.5 text-xs text-fg-3">
          <Badge className="h-4 px-1 text-[11px]">{proxyType(profile)}</Badge>
          {profile.proxy_connection_mode === "relay" && <Badge className="h-4 max-w-32 truncate px-1 text-[11px]">中转 · {profile.relay_name ?? "已选择"}</Badge>}
          <MapPin className="h-3 w-3 shrink-0" aria-hidden />
          <span className="truncate" title={locationTitle(profile)}>
            {locationText(profile)}
          </span>
        </div>
      </TD>
      {showDevice && (
        <TD className="py-2">
          <div className="truncate text-xs text-fg" title={deviceText(profile)}>
            {deviceText(profile)}
          </div>
          <div className="truncate text-xs text-fg-3" title={`时区 / 语言：${timezoneText(profile)}`}>
            {[platformLabel(profile), screenText(profile), timezoneText(profile) === "跟随出口 IP" ? "时区跟随 IP" : timezoneText(profile)].join(" · ")}
          </div>
        </TD>
      )}
      <TD className="py-2">
        {isBusy ? (
          <StatusDot status="busy" label={running ? "正在关闭" : "正在启动"} />
        ) : state.kind === "failed" ? (
          <StatusDot status="error" label={state.text} />
        ) : (
          <StatusDot status={state.kind === "running" ? "running" : "stopped"} label={state.text} />
        )}
        <div className={cn("truncate text-xs", state.kind === "failed" && !isBusy ? "text-danger" : "text-fg-3")} title={state.kind === "failed" ? launchFailureReason(profile) : undefined}>
          {state.kind === "failed" && !isBusy
            ? launchFailureReason(profile)
            : running
              ? profile.launch_mode === "debug" ? "调试模式（CDP）" : "日常模式"
              : `创建 ${formatDateTime(profile.created_at)}`}
        </div>
      </TD>
      {showNotes && (
        <TD className="py-1.5">
          <NoteField profile={profile} />
        </TD>
      )}
      <TD className="text-right">
        <div className="flex items-center justify-end gap-1">
          {!running && onWarmOnce && profile.platform !== "ios" && (
            <Button
              size="sm"
              variant="secondary"
              icon={<Sparkles className="h-3 w-3" />}
              loading={isWarmingBusy || Boolean(nurseryBadge?.warming)}
              disabled={isBusy || Boolean(nurseryBadge?.warming)}
              onClick={() => onWarmOnce(profile)}
              title="后台无窗口静默逛网页一轮（约 4～6 分钟自动结束）"
              aria-label={`暖一轮「${profile.name}」`}
            >
              {nurseryBadge?.warming ? "暖床中" : "暖一轮"}
            </Button>
          )}
          {running ? (
            <Button size="sm" icon={<Square className="h-3 w-3" />} loading={isBusy} onClick={() => actions.stop(profile)} aria-label={`关闭「${profile.name}」`}>
              关闭
            </Button>
          ) : (
            <Button
              size="sm"
              variant={nurseryBadge?.ready ? "primary" : "secondary"}
              icon={<Play className="h-3 w-3" />}
              loading={isBusy}
              onClick={() => actions.launch(profile, "manual")}
              aria-label={`打开「${profile.name}」`}
            >
              打开
            </Button>
          )}
          {!running && hasNurseryColumn && (
            <Button
              size="sm"
              variant="ghost"
              icon={<RotateCcw className="h-3 w-3" />}
              disabled={isBusy || Boolean(nurseryBadge?.warming)}
              onClick={() => onOpenReset(profile)}
              title="注册完这个号后，点此清空旧痕迹、换新设备指纹，重新从 0/3 开始下一轮养号"
              aria-label={`新一轮重置「${profile.name}」`}
            >
              新一轮
            </Button>
          )}
          <Menu trigger={<IconButton size="sm" label={`「${profile.name}」的更多操作`} icon={<MoreHorizontal className="h-4 w-4" />} />}>
            {running && profile.viewer_mode === "vnc" && (
              <MenuItem icon={<MonitorPlay className="h-4 w-4" />} onSelect={() => actions.openViewer(profile)}>
                打开远程画面
              </MenuItem>
            )}
            {running && (
              <MenuItem icon={<Activity className="h-4 w-4" />} onSelect={() => onOpenSelfCheck(profile)}>
                指纹自检
              </MenuItem>
            )}
            {running && profile.launch_mode === "debug" && profile.cdp_url && (
              <MenuItem icon={<Link2 className="h-4 w-4" />} onSelect={() => onCopyCdp(profile)}>
                复制 CDP 地址
              </MenuItem>
            )}
            {!running && (
              <MenuItem
                icon={<CheckCircle2 className="h-4 w-4" />}
                onSelect={() => actions.launch(profile, "manual", { forceDialog: true })}
                disabled={isBusy}
              >
                打开前检查
              </MenuItem>
            )}
            {!running && (
              <MenuItem icon={<Bug className="h-4 w-4" />} onSelect={() => actions.launch(profile, "debug")} disabled={isBusy}>
                调试启动（开启 CDP）
              </MenuItem>
            )}
            <MenuItem icon={<Pencil className="h-4 w-4" />} onSelect={() => actions.edit(profile)}>
              编辑
            </MenuItem>
            <MenuItem icon={<ArrowLeftRight className="h-4 w-4" />} onSelect={() => onOpenSwitchProxy(profile)} disabled={isBusy}>
              切换代理
            </MenuItem>
            {profile.proxy?.toLowerCase().startsWith("socks5://") && (
              <MenuItem icon={<RefreshCw className="h-4 w-4" />} onSelect={() => actions.rotateIp(profile)}>
                一键换 IP
              </MenuItem>
            )}
            {onTogglePin && (
              <MenuItem icon={<Pin className="h-4 w-4" />} onSelect={() => onTogglePin(profile.id)}>
                {isPinned ? "取消置顶" : "置顶"}
              </MenuItem>
            )}
            <MenuItem icon={<Copy className="h-4 w-4" />} onSelect={() => actions.duplicate(profile)}>
              复制
            </MenuItem>
            {(otherGroups.length > 0 || canMoveBackToHome) && (
              <>
                <MenuSeparator />
                {otherGroups.map((g) => (
                  <MenuItem
                    key={g.id}
                    icon={
                      g.color ? (
                        <span aria-hidden className="h-2.5 w-2.5 rounded-full" style={{ background: g.color }} />
                      ) : (
                        <FolderInput className="h-4 w-4" />
                      )
                    }
                    onSelect={() => actions.moveToGroup?.(profile, g.name)}
                  >
                    {`移入分组「${g.name}」`}
                  </MenuItem>
                ))}
                {canMoveBackToHome && (
                  <MenuItem icon={<FolderOutput className="h-4 w-4" />} onSelect={() => actions.moveToGroup?.(profile, UNGROUPED)}>
                    移回未分组（主页）
                  </MenuItem>
                )}
              </>
            )}
            <MenuSeparator />
            <MenuItem icon={<Eraser className="h-4 w-4" />} onSelect={() => onOpenReset(profile)} disabled={isBusy} danger>
              一键重置环境
            </MenuItem>
            <MenuItem icon={<Trash2 className="h-4 w-4" />} onSelect={() => actions.trash(profile)} danger>
              移到回收站
            </MenuItem>
            {profile.disposable && (
              <MenuItem icon={<Flame className="h-4 w-4" />} onSelect={() => actions.burn(profile)} danger>
                永久删除
              </MenuItem>
            )}
          </Menu>
        </div>
      </TD>
    </TR>
  );
});

function computeWindowRange(total: number, scrollTop: number, viewportHeight: number) {
  if (total <= VIRTUALIZE_THRESHOLD || viewportHeight <= 0) {
    return { active: false, start: 0, end: total };
  }
  const start = Math.max(0, Math.floor(scrollTop / VIRTUAL_ROW_HEIGHT) - VIRTUAL_OVERSCAN);
  const end = Math.min(
    total,
    Math.ceil((scrollTop + viewportHeight) / VIRTUAL_ROW_HEIGHT) + VIRTUAL_OVERSCAN,
  );
  return { active: true, start, end };
}

/**
 * The environment table: each row says everything needed at a glance, and
 * the editor holds the rest. When the list exceeds `VIRTUALIZE_THRESHOLD`
 * rows and the scroll container has real viewport height, only the visible
 * ~15-20 rows (plus small overscan) are mounted in the DOM.
 */
export function ProfileTable({
  profiles,
  selected,
  activeId,
  busy,
  showGroup,
  showDevice,
  showNotes,
  onToggle,
  onToggleAll,
  actions,
  pinned,
  onTogglePin,
  nurseryBadges,
  onWarmOnce,
  warmingBusyId,
  lastOpenedId,
  lastEditedId,
  moveGroups,
}: {
  profiles: Profile[];
  selected: ReadonlySet<string>;
  activeId: string | null;
  busy: ReadonlySet<string>;
  showGroup: boolean;
  showDevice: boolean;
  showNotes: boolean;
  onToggle: (id: string) => void;
  onToggleAll: () => void;
  actions: RowActions;
  pinned?: ReadonlySet<string>;
  onTogglePin?: (id: string) => void;
  nurseryBadges?: ReadonlyMap<string, NurseryBadgeInfo>;
  onWarmOnce?: (profile: Profile) => void;
  warmingBusyId?: string | null;
  lastOpenedId?: string | null;
  lastEditedId?: string | null;
  moveGroups?: readonly ProfileGroup[];
}) {
  const toast = useToast();
  const [selfCheck, setSelfCheck] = useState<Profile | null>(null);
  const [resetting, setResetting] = useState<Profile | null>(null);
  const [switchingProxy, setSwitchingProxy] = useState<Profile | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const bodyRef = useRef<HTMLTableSectionElement>(null);
  const [viewport, setViewport] = useState<{ scrollTop: number; height: number }>({ scrollTop: 0, height: 0 });

  const allSelected = profiles.length > 0 && profiles.every((p) => selected.has(p.id));
  const someSelected = !allSelected && profiles.some((p) => selected.has(p.id));

  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const syncSize = () => {
      const nextH = el.clientHeight;
      const nextTop = el.scrollTop;
      setViewport((prev) =>
        prev.height === nextH && prev.scrollTop === nextTop ? prev : { scrollTop: nextTop, height: nextH },
      );
    };
    syncSize();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(syncSize);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  const onScroll = useCallback(
    (event: UIEvent<HTMLDivElement>) => {
      const el = event.currentTarget;
      const nextTop = el.scrollTop;
      const nextH = el.clientHeight;
      setViewport((prev) => {
        if (prev.height === nextH) {
          const prevRange = computeWindowRange(profiles.length, prev.scrollTop, prev.height);
          const nextRange = computeWindowRange(profiles.length, nextTop, nextH);
          if (
            prevRange.active === nextRange.active &&
            prevRange.start === nextRange.start &&
            prevRange.end === nextRange.end
          ) {
            return prev;
          }
        }
        return { scrollTop: nextTop, height: nextH };
      });
    },
    [profiles.length],
  );

  useEffect(() => {
    if (!activeId) return;
    const targetIndex = profiles.findIndex((p) => p.id === activeId);
    if (targetIndex < 0) return;
    const scroller = scrollRef.current;
    if (scroller && scroller.clientHeight > 0 && profiles.length > VIRTUALIZE_THRESHOLD) {
      const desiredTop = Math.max(0, targetIndex * VIRTUAL_ROW_HEIGHT - scroller.clientHeight / 2 + VIRTUAL_ROW_HEIGHT / 2);
      scroller.scrollTop = desiredTop;
      setViewport({ scrollTop: desiredTop, height: scroller.clientHeight });
    }
    const raf = requestAnimationFrame(() => {
      const rows = bodyRef.current?.querySelectorAll<HTMLTableRowElement>("tr[data-profile-id]");
      if (!rows) return;
      for (const r of rows) {
        if (r.dataset.profileId === activeId) {
          r.scrollIntoView?.({ block: "center", behavior: "smooth" });
          break;
        }
      }
    });
    return () => cancelAnimationFrame(raf);
  }, [activeId, profiles]);

  const focusRow = useCallback(
    (index: number) => {
      if (profiles.length === 0) return;
      const clamped = Math.max(0, Math.min(index, profiles.length - 1));
      const scroller = scrollRef.current;
      if (scroller && scroller.clientHeight > 0 && profiles.length > VIRTUALIZE_THRESHOLD) {
        const rowTop = clamped * VIRTUAL_ROW_HEIGHT;
        const rowBottom = rowTop + VIRTUAL_ROW_HEIGHT;
        let nextScrollTop = scroller.scrollTop;
        if (rowTop < scroller.scrollTop) {
          nextScrollTop = rowTop;
        } else if (rowBottom > scroller.scrollTop + scroller.clientHeight - 36) {
          nextScrollTop = Math.max(0, rowBottom - scroller.clientHeight + 36);
        }
        if (nextScrollTop !== scroller.scrollTop) {
          scroller.scrollTop = nextScrollTop;
          setViewport({ scrollTop: nextScrollTop, height: scroller.clientHeight });
        }
        requestAnimationFrame(() => {
          bodyRef.current?.querySelector<HTMLTableRowElement>(`tr[data-row-index="${clamped}"]`)?.focus();
        });
        return;
      }
      const rows = bodyRef.current?.querySelectorAll<HTMLTableRowElement>("tr[data-row]");
      rows?.[Math.max(0, Math.min(clamped, (rows?.length ?? 1) - 1))]?.focus();
    },
    [profiles.length],
  );

  const onRowKeyDown = useCallback(
    (event: KeyboardEvent<HTMLTableRowElement>, profile: Profile, index: number) => {
      if (event.target !== event.currentTarget) return;
      const native = event.nativeEvent;
      if (matchesCombo(native, "mod+enter")) {
        event.preventDefault();
        if (isRunning(profile)) actions.stop(profile);
        else actions.launch(profile, "manual");
      } else if (event.key === "Enter") {
        event.preventDefault();
        actions.edit(profile);
      } else if (event.key === " ") {
        event.preventDefault();
        onToggle(profile.id);
      } else if (event.key === "ArrowDown") {
        event.preventDefault();
        focusRow(index + 1);
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        focusRow(index - 1);
      } else if (event.key === "Home") {
        event.preventDefault();
        focusRow(0);
      } else if (event.key === "End") {
        event.preventDefault();
        focusRow(Number.MAX_SAFE_INTEGER);
      }
    },
    [actions, focusRow, onToggle],
  );

  const onRowDoubleClick = useCallback(
    (event: MouseEvent<HTMLTableRowElement>, profile: Profile) => {
      if ((event.target as HTMLElement).closest(INTERACTIVE)) return;
      actions.edit(profile);
    },
    [actions],
  );

  const copyCdp = useCallback(
    (profile: Profile) => {
      const value = `${window.location.origin}${profile.cdp_url}`;
      navigator.clipboard.writeText(value).then(
        () => toast.show({ tone: "success", title: "已复制 CDP 地址", description: value }),
        () => toast.show({ tone: "error", title: "没能复制", description: value }),
      );
    },
    [toast],
  );

  const range = computeWindowRange(profiles.length, viewport.scrollTop, viewport.height);
  const topPad = range.active ? range.start * VIRTUAL_ROW_HEIGHT : 0;
  const bottomPad = range.active ? Math.max(0, (profiles.length - range.end) * VIRTUAL_ROW_HEIGHT) : 0;
  const visibleSlice = range.active ? profiles.slice(range.start, range.end) : profiles;
  const colCount = 5 + (showGroup ? 1 : 0) + (showDevice ? 1 : 0) + (showNotes ? 1 : 0);
  const hasNurseryColumn = Boolean(nurseryBadges);

  return (
    <>
    <Table flat label="环境列表" className="max-h-full" minWidth={720} scrollRef={scrollRef} onScroll={onScroll}>
      <colgroup>
        <col className="w-10" />
        <col className="w-11" />
        <col />
        {showGroup && <col className="w-28" />}
        <col className="w-56" />
        {showDevice && <col className="w-60" />}
        <col className="w-36" />
        {showNotes && <col className="w-48" />}
        <col className={hasNurseryColumn ? "w-60" : "w-32"} />
      </colgroup>
      <THead>
        <tr>
          <TH className="pl-3 pr-0">
            <Checkbox
              aria-label={allSelected ? "取消全选" : "全选当前列表"}
              checked={allSelected ? true : someSelected ? "indeterminate" : false}
              onCheckedChange={onToggleAll}
            />
          </TH>
          <TH className="px-1 text-right">#</TH>
          <TH>名称</TH>
          {showGroup && <TH>分组</TH>}
          <TH>出口</TH>
          {showDevice && <TH>设备</TH>}
          <TH>状态</TH>
          {showNotes && <TH>备注</TH>}
          <TH className="text-right">操作</TH>
        </tr>
      </THead>
      <tbody ref={bodyRef}>
        {topPad > 0 && (
          <tr aria-hidden="true" data-virtual-spacer="top" style={{ height: topPad }}>
            <td colSpan={colCount} className="border-0 p-0" />
          </tr>
        )}
        {visibleSlice.map((profile, offset) => {
          const index = range.start + offset;
          return (
            <ProfileRow
              key={profile.id}
              profile={profile}
              index={index}
              isSelected={selected.has(profile.id)}
              isBusy={busy.has(profile.id)}
              isActive={activeId === profile.id}
              isPinned={Boolean(pinned?.has(profile.id))}
              isLastOpened={Boolean(lastOpenedId && profile.id === lastOpenedId)}
              isLastEdited={Boolean(lastEditedId && profile.id === lastEditedId)}
              isWarmingBusy={warmingBusyId === profile.id}
              hasNurseryColumn={hasNurseryColumn}
              nurseryBadge={nurseryBadges?.get(profile.id)}
              showGroup={showGroup}
              showDevice={showDevice}
              showNotes={showNotes}
              virtualActive={range.active}
              moveGroups={moveGroups}
              actions={actions}
              onToggle={onToggle}
              onTogglePin={onTogglePin}
              onWarmOnce={onWarmOnce}
              onRowKeyDown={onRowKeyDown}
              onRowDoubleClick={onRowDoubleClick}
              onCopyCdp={copyCdp}
              onOpenSelfCheck={setSelfCheck}
              onOpenReset={setResetting}
              onOpenSwitchProxy={setSwitchingProxy}
            />
          );
        })}
        {bottomPad > 0 && (
          <tr aria-hidden="true" data-virtual-spacer="bottom" style={{ height: bottomPad }}>
            <td colSpan={colCount} className="border-0 p-0" />
          </tr>
        )}
      </tbody>
    </Table>
    {selfCheck && (
      <Suspense fallback={null}>
        <FingerprintReportDialog profileId={selfCheck.id} profileName={selfCheck.name} onClose={() => setSelfCheck(null)} />
      </Suspense>
    )}
    {resetting && (
      <Suspense fallback={null}>
        <ResetProfileDialog profile={resetting} onClose={() => setResetting(null)} />
      </Suspense>
    )}
    {switchingProxy && (
      <Suspense fallback={null}>
        <SwitchProxyDialog profile={switchingProxy} onClose={() => setSwitchingProxy(null)} />
      </Suspense>
    )}
    </>
  );
}
