/**
 * Opening and closing browsers, shared by the list, the detail panel and the
 * remote viewer. Every launch goes through the preflight dialog first, as in
 * the current panel; launches then run one after another so license seats and
 * CPU are not hit all at once.
 */
import { useQueryClient } from "@tanstack/react-query";
import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import { useNavigate } from "react-router";
import { log } from "../../shared/log/logger";
import { useToast } from "../../ui";
import { profileKeys, profilesApi, useInvalidateProfiles } from "./api";
import { isRunning, seatFreeInfo } from "./format";
import { PreflightDialog, type PreflightEntry } from "./PreflightDialog";
import type { LaunchMode, Profile } from "./types";

export interface LaunchOptions {
  /** Always open the preflight inspection dialog even when checks pass cleanly. */
  forceDialog?: boolean;
}

interface LaunchApi {
  /** Check, optionally confirm, then open the stopped ones among `profiles`. */
  launch: (profiles: Profile[], mode: LaunchMode, options?: LaunchOptions) => Promise<void>;
  stop: (profiles: Profile[]) => Promise<void>;
  /** Profiles with a launch or stop in flight. */
  busy: ReadonlySet<string>;
}

const LaunchCtx = createContext<LaunchApi | null>(null);

function message(error: unknown) {
  return error instanceof Error ? error.message : String(error);
}

export function LaunchProvider({ children }: { children: ReactNode }) {
  const toast = useToast();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const invalidate = useInvalidateProfiles();
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set());
  const [pending, setPending] = useState<{ entries: PreflightEntry[]; mode: LaunchMode } | null>(null);

  const mark = useCallback((ids: string[], on: boolean) => {
    setBusy((current) => {
      const next = new Set(current);
      ids.forEach((id) => (on ? next.add(id) : next.delete(id)));
      return next;
    });
  }, []);

  const getRunningCloakOthers = useCallback(
    (excludeIds: ReadonlySet<string>): Profile[] => {
      const list = queryClient.getQueryData<Profile[]>(profileKeys.list) ?? [];
      return list.filter(
        (profile) =>
          isRunning(profile) &&
          !excludeIds.has(profile.id) &&
          !seatFreeInfo(profile).free,
      );
    },
    [queryClient],
  );

  const getConflictsForEntries = useCallback(
    (entries: PreflightEntry[]): Profile[] => {
      const needsProSeat = entries.some(
        (entry) =>
          (entry.result.browser_engine === "cloakbrowser" || entry.profile.browser_engine === "cloakbrowser") &&
          !seatFreeInfo(entry.profile).free,
      );
      if (!needsProSeat) return [];
      return getRunningCloakOthers(new Set(entries.map((entry) => entry.profile.id)));
    },
    [getRunningCloakOthers],
  );

  const executeEntries = useCallback(
    async (entries: PreflightEntry[], mode: LaunchMode, relayTargets: Profile[] = []) => {
      const targetIds = new Set(entries.map((entry) => entry.profile.id));
      mark(
        [...relayTargets.map((item) => item.id), ...entries.map((entry) => entry.profile.id)],
        true,
      );
      for (const runningProfile of relayTargets) {
        try {
          await profilesApi.stop(runningProfile.id);
          queryClient.setQueryData<Profile[]>(profileKeys.list, (old) =>
            old?.map((item) => (item.id === runningProfile.id ? { ...item, status: "stopped" } : item)),
          );
        } catch (error) {
          mark(
            [...relayTargets.map((item) => item.id), ...entries.map((entry) => entry.profile.id)],
            false,
          );
          await invalidate();
          toast.show({
            tone: "error",
            title: `没能先关闭「${runningProfile.name}」`,
            description: message(error),
          });
          return;
        } finally {
          mark([runningProfile.id], false);
        }
      }
      let opened = 0;
      for (const { profile } of entries) {
        try {
          const result = await profilesApi.launch(profile.id, mode);
          opened += 1;
          queryClient.setQueryData<Profile[]>(profileKeys.list, (old) =>
            old?.map((item) =>
              item.id === profile.id
                ? {
                    ...item,
                    status: "running",
                    viewer_mode: result.viewer_mode ?? item.viewer_mode,
                    launch_mode: result.launch_mode ?? mode,
                    cdp_url: result.cdp_url ?? item.cdp_url,
                  }
                : item,
            ),
          );
          // Refresh first: the viewer leaves at once if the cached status still says stopped.
          await invalidate();
          if (entries.length === 1) {
            if (result.viewer_mode === "vnc") navigate(`/profiles/${profile.id}/viewer`);
            else {
              const description =
                relayTargets.length > 0
                  ? `已先关闭${relayTargets.map((r) => `「${r.name}」`).join("、")}释放并发座位，请在弹出的新窗口里使用。`
                  : mode === "debug"
                    ? "调试模式，已开启 Manager CDP。"
                    : "请在弹出的浏览器窗口里使用。";
              toast.show({ tone: "success", title: `已打开「${profile.name}」`, description });
            }
          }
        } catch (error) {
          log.warn(`启动失败：${profile.name}`, { action: "profile.launch", detail: error });
          const errText = message(error);
          const others = getRunningCloakOthers(targetIds);
          const isConcurrency = errText.includes("授权并发已满") || errText.includes("并发");
          const description =
            isConcurrency && others.length > 0
              ? `${errText} —— 当前${others.map((r) => `「${r.name}」`).join("、")}正在运行，请先关闭运行中的窗口，或重新点击打开并使用「接力打开」自动关旧开新。`
              : errText;
          toast.show({ tone: "error", title: `「${profile.name}」没能打开`, description });
        } finally {
          mark([profile.id], false);
          void invalidate();
        }
      }
      if (entries.length > 1 && opened > 0) toast.show({ tone: "success", title: `已打开 ${opened} 个浏览器` });
    },
    [getRunningCloakOthers, invalidate, mark, navigate, queryClient, toast],
  );

  const launch = useCallback(
    async (profiles: Profile[], mode: LaunchMode, options?: LaunchOptions) => {
      const targets = profiles.filter((profile) => !isRunning(profile));
      if (targets.length === 0) return;
      mark(targets.map((p) => p.id), true);
      const targetIdSet = new Set(targets.map((p) => p.id));
      const results = await Promise.allSettled(targets.map((profile) => profilesApi.preflight(profile.id, mode)));
      if (getRunningCloakOthers(targetIdSet).length > 0) {
        // Preflight harvests any macOS browser whose window was just closed via ✕;
        // refresh the cached profile list so PreflightDialog never shows a stale conflict.
        await queryClient.invalidateQueries({ queryKey: profileKeys.list });
      }
      void queryClient.invalidateQueries({ queryKey: profileKeys.licenseSeat });
      const entries: PreflightEntry[] = [];
      results.forEach((result, index) => {
        const profile = targets[index]!;
        if (result.status === "fulfilled") entries.push({ profile, result: result.value });
        else {
          mark([profile.id], false);
          toast.show({ tone: "error", title: `没能检查「${profile.name}」`, description: message(result.reason) });
        }
      });
      if (!entries.length) return;

      const conflict = getConflictsForEntries(entries);
      const shouldDirectLaunch =
        !options?.forceDialog &&
        mode === "manual" &&
        entries.length === 1 &&
        entries[0]!.result.can_launch &&
        conflict.length === 0;

      if (shouldDirectLaunch) {
        await executeEntries(entries, mode, []);
        return;
      }

      // Waiting for the user's answer is not "starting" yet.
      mark(entries.map((entry) => entry.profile.id), false);
      setPending({ entries, mode });
    },
    [executeEntries, getConflictsForEntries, getRunningCloakOthers, mark, queryClient, toast],
  );

  const cancel = () => setPending(null);

  const confirm = async (relayTargets: Profile[] = []) => {
    if (!pending || pending.entries.some((entry) => !entry.result.can_launch)) return;
    const { entries, mode } = pending;
    setPending(null);
    await executeEntries(entries, mode, relayTargets);
  };

  const stop = useCallback(
    async (profiles: Profile[]) => {
      const targets = profiles.filter(isRunning);
      if (targets.length === 0) return;
      mark(targets.map((p) => p.id), true);
      let closed = 0;
      for (const profile of targets) {
        try {
          await profilesApi.stop(profile.id);
          closed += 1;
          queryClient.setQueryData<Profile[]>(profileKeys.list, (old) =>
            old?.map((item) => (item.id === profile.id ? { ...item, status: "stopped" } : item)),
          );
        } catch (error) {
          toast.show({ tone: "error", title: `「${profile.name}」没能关闭`, description: message(error) });
        } finally {
          mark([profile.id], false);
        }
      }
      if (closed > 0) {
        toast.show({
          tone: "success",
          title: targets.length === 1 ? `已关闭「${targets[0]!.name}」` : `已关闭 ${closed} 个浏览器`,
        });
      }
      await invalidate();
    },
    [invalidate, mark, queryClient, toast],
  );

  const value = useMemo(() => ({ launch, stop, busy }), [launch, stop, busy]);

  const runningConflict = pending ? getConflictsForEntries(pending.entries) : [];

  return (
    <LaunchCtx.Provider value={value}>
      {children}
      {pending && (
        <PreflightDialog
          entries={pending.entries}
          runningConflict={runningConflict}
          onCancel={cancel}
          onConfirm={() => void confirm()}
          onRelayConfirm={runningConflict.length > 0 ? () => void confirm(runningConflict) : undefined}
        />
      )}
    </LaunchCtx.Provider>
  );
}

export function useLaunch(): LaunchApi {
  const value = useContext(LaunchCtx);
  if (!value) throw new Error("useLaunch needs <LaunchProvider>");
  return value;
}
