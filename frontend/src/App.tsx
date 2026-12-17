import { useState, useCallback, useEffect } from "react";
import { useProfiles } from "./hooks/useProfiles";
import {
  api,
  setOnUnauthorized,
  type HostArch,
  type HostOS,
  type LaunchMode,
  type ProfileCreateData,
  type ProfileGroup,
  type ProxyPreset,
} from "./lib/api";
import type { Profile } from "./lib/api";
import { EnvironmentManager } from "./components/EnvironmentManager";
import { ProfileForm } from "./components/ProfileForm";
import { ProfileViewer } from "./components/ProfileViewer";
import { NativeWindowStatus } from "./components/NativeWindowStatus";
import { LoginPage } from "./components/LoginPage";
import { AccountSettings } from "./components/AccountSettings";
import { PreflightDialog, type PreflightEntry } from "./components/PreflightDialog";
import { shouldEnterProfileViewer } from "./lib/launchNavigation";

type AuthState = "checking" | "required" | "ok" | "error";
type View = "list" | "create" | "edit" | "view";

function errorStatus(err: unknown) {
  return typeof err === "object" && err !== null && "status" in err
    ? Number((err as { status?: unknown }).status)
    : null;
}

function errorMessage(err: unknown) {
  return err instanceof Error ? err.message : "管理数据加载失败";
}

function isMissingManagerApi(err: unknown) {
  const message = errorMessage(err).toLowerCase();
  return errorStatus(err) === 404 || message === "not found" || message.includes("not found");
}

function detectClientHostOS(): HostOS {
  if (typeof navigator === "undefined") return "macos";
  const hint = `${navigator.platform || ""} ${navigator.userAgent || ""}`.toLowerCase();
  if (hint.includes("win")) return "windows";
  if (hint.includes("mac")) return "macos";
  return "linux";
}

export default function App() {
  const [authState, setAuthState] = useState<AuthState>("checking");
  const [authRequired, setAuthRequired] = useState(false);
  const [authUsername, setAuthUsername] = useState<string | null>(null);

  useEffect(() => {
    setOnUnauthorized(() => setAuthState("required"));

    api.authStatus()
      .then(({ auth_required, authenticated, username }) => {
        setAuthRequired(auth_required);
        setAuthUsername(username);
        if (!auth_required || authenticated) {
          setAuthState("ok");
        } else {
          setAuthState("required");
        }
      })
      .catch((err) => {
        console.warn("[auth] status check failed:", err);
        setAuthState("error");
      });

    return () => setOnUnauthorized(null);
  }, []);

  if (authState === "checking") {
    return (
      <div className="h-screen flex items-center justify-center">
        <div className="text-gray-500 text-sm">加载中...</div>
      </div>
    );
  }

  if (authState === "error") {
    return (
      <div className="h-screen flex items-center justify-center bg-surface-0">
        <div className="text-center">
          <p className="text-red-400 text-sm mb-2">无法连接到服务</p>
          <button
            onClick={() => {
              setAuthState("checking");
              api.authStatus()
                .then(({ auth_required, authenticated, username }) => {
                  setAuthRequired(auth_required);
                  setAuthUsername(username);
                  setAuthState(!auth_required || authenticated ? "ok" : "required");
                })
                .catch(() => setAuthState("error"));
            }}
            className="text-xs text-gray-400 hover:text-gray-200 underline"
          >
            重试
          </button>
        </div>
      </div>
    );
  }

  if (authState === "required") {
    return (
      <LoginPage
        initialUsername={authUsername}
        onSuccess={(username) => {
          setAuthUsername(username ?? authUsername);
          setAuthState("ok");
        }}
      />
    );
  }

  return (
    <AppContent
      authRequired={authRequired}
      authUsername={authUsername}
      onAccountUpdated={setAuthUsername}
      onLogout={async () => {
        try {
          await api.logout();
        } catch {
          // If the service is unavailable, still log out locally so the user
          // is never trapped in the panel.
        }
        setAuthState("required");
      }}
    />
  );
}

interface AppContentProps {
  authRequired: boolean;
  authUsername: string | null;
  onAccountUpdated: (username: string | null) => void;
  onLogout: () => void;
}

function AppContent({ authRequired, authUsername, onAccountUpdated, onLogout }: AppContentProps) {
  const { profiles, loading, error, refresh, create, update, remove, launch, stop } = useProfiles();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [view, setView] = useState<View>("list");
  const [accountOpen, setAccountOpen] = useState(false);
  const [groups, setGroups] = useState<ProfileGroup[]>([]);
  const [proxyPresets, setProxyPresets] = useState<ProxyPreset[]>([]);
  const [trashProfiles, setTrashProfiles] = useState<Profile[]>([]);
  const [managerError, setManagerError] = useState<string | null>(null);
  const [hostOS, setHostOS] = useState<HostOS>(() => detectClientHostOS());
  const [hostArch, setHostArch] = useState<HostArch | null>(null);
  const [hostScreen, setHostScreen] = useState<number[] | null>(null);
  const [versions, setVersions] = useState<{ app: string | null; kernel: string | null } | null>(null);
  const [pendingLaunch, setPendingLaunch] = useState<{ entries: PreflightEntry[]; mode: LaunchMode } | null>(null);

  const selected = profiles.find((p) => p.id === selectedId) ?? null;

  const normalizeBrowserEngine = (value: Profile["browser_engine"]) => (
    value === "cloakbrowser" || value === "system_chrome" || value === "webkit" || value === "auto" ? value : "auto"
  );

  const loadManagerData = useCallback(async () => {
    const [statusResult, groupsResult, proxyPresetsResult, trashProfilesResult] = await Promise.allSettled([
      api.getStatus(),
      api.listGroups(),
      api.listProxyPresets(),
      api.listDeletedProfiles(),
    ]);

    if (statusResult.status === "fulfilled") {
      setHostOS(statusResult.value.host_os);
      setHostArch(statusResult.value.host_arch ?? null);
      setHostScreen(statusResult.value.host_screen ?? null);
      setVersions({ app: statusResult.value.app_version ?? null, kernel: statusResult.value.binary_version || null });
    }
    setGroups(groupsResult.status === "fulfilled" ? groupsResult.value : []);
    setProxyPresets(proxyPresetsResult.status === "fulfilled" ? proxyPresetsResult.value : []);
    setTrashProfiles(trashProfilesResult.status === "fulfilled" ? trashProfilesResult.value : []);

    const failures = [groupsResult, proxyPresetsResult, trashProfilesResult]
      .filter((result): result is PromiseRejectedResult => result.status === "rejected");
    if (failures.length === 0) {
      setManagerError(null);
      return;
    }

    if (failures.some((result) => isMissingManagerApi(result.reason))) {
      setManagerError("当前 Manager 后端还是旧版本，缺少分组/代理/回收站接口。请重启 Manager：./bin/cloak restart");
      return;
    }

    setManagerError(errorMessage(failures[0]?.reason));
  }, []);

  useEffect(() => {
    void loadManagerData();
  }, [loadManagerData]);

  const refreshAll = useCallback(async () => {
    await Promise.all([refresh(), loadManagerData()]);
  }, [loadManagerData, refresh]);

  const handleEdit = useCallback((id: string) => {
    setSelectedId(id);
    setView("edit");
  }, []);

  const handleNew = useCallback(() => {
    setSelectedId(null);
    setView("create");
  }, []);

  const handleCreate = useCallback(async (data: ProfileCreateData) => {
    const profile = await create(data);
    if (profile) {
      setSelectedId(null);
      setView("list");
      await refreshAll();
    }
  }, [create, refreshAll]);

  const handleUpdate = useCallback(async (data: ProfileCreateData) => {
    if (!selectedId) return;
    const saved = await update(selectedId, data);
    if (saved) {
      setView("list");
      await refreshAll();
    }
  }, [refreshAll, selectedId, update]);

  const handleUpdateNotes = useCallback(async (id: string, notes: string | null) => {
    const saved = await update(id, { notes });
    if (!saved) {
      throw new Error("保存备注失败");
    }
  }, [update]);

  const handleDeleteById = useCallback(async (id: string) => {
    await remove(id);
    await loadManagerData();
    if (selectedId === id) {
      setSelectedId(null);
      setView("list");
    }
  }, [loadManagerData, remove, selectedId]);

  const handleFormDelete = useCallback(async () => {
    if (!selectedId) return;
    await handleDeleteById(selectedId);
  }, [handleDeleteById, selectedId]);

  const profileToCreateData = useCallback((profile: Profile): ProfileCreateData => ({
    name: `${profile.name} 副本`,
    browser_engine: normalizeBrowserEngine(profile.browser_engine),
    device_profile: profile.device_profile,
    fingerprint_seed: null,
    proxy: profile.proxy,
    timezone: profile.timezone,
    locale: profile.locale,
    platform: profile.platform,
    user_agent: profile.user_agent,
    screen_width: profile.screen_width,
    screen_height: profile.screen_height,
    gpu_vendor: profile.gpu_vendor,
    gpu_renderer: profile.gpu_renderer,
    hardware_concurrency: profile.hardware_concurrency,
    device_memory: profile.device_memory,
    humanize: profile.humanize,
    human_preset: profile.human_preset,
    headless: profile.headless,
    geoip: profile.geoip,
    clipboard_sync: profile.clipboard_sync,
    auto_launch: false,
    group_name: profile.group_name,
    account_platform: profile.account_platform,
    cookies_json: profile.cookies_json,
    startup_urls: profile.startup_urls,
    color_scheme: profile.color_scheme,
    launch_args: profile.launch_args,
    fingerprint_options: profile.fingerprint_options ?? {},
    notes: profile.notes,
    tags: profile.tags,
  }), []);

  const handleDuplicate = useCallback(async (profile: Profile) => {
    await create(profileToCreateData(profile));
    await refreshAll();
  }, [create, profileToCreateData, refreshAll]);

  const handleLaunchProfile = useCallback(async (id: string, launchMode: LaunchMode) => {
    const profile = profiles.find((item) => item.id === id);
    if (!profile) return;
    try {
      const preflight = await api.getPreflight(id, launchMode);
      setPendingLaunch({ entries: [{ id: profile.id, name: profile.name, result: preflight }], mode: launchMode });
    } catch (err) {
      setManagerError(errorMessage(err));
    }
  }, [profiles]);

  const confirmPendingLaunch = useCallback(async () => {
    if (!pendingLaunch || pendingLaunch.entries.some((entry) => !entry.result.can_launch)) return;
    const { entries, mode } = pendingLaunch;
    setPendingLaunch(null);
    for (const entry of entries) {
      const result = await launch(entry.id, mode);
      if (result && shouldEnterProfileViewer(result.viewer_mode, entries.length)) {
        setSelectedId(entry.id);
        setView("view");
      }
    }
  }, [launch, pendingLaunch]);

  const handleBatchLaunchProfiles = useCallback(async (ids: string[], launchMode: LaunchMode) => {
    const entries = await Promise.all(ids.map(async (id) => {
      const profile = profiles.find((item) => item.id === id);
      if (!profile) return null;
      try {
        return { id: profile.id, name: profile.name, result: await api.getPreflight(id, launchMode) };
      } catch (err) {
        setManagerError(errorMessage(err));
        return null;
      }
    }));
    const validEntries = entries.filter((entry): entry is PreflightEntry => entry !== null);
    if (validEntries.length > 0) setPendingLaunch({ entries: validEntries, mode: launchMode });
  }, [profiles]);


  const handleStopProfile = useCallback(async (id: string) => {
    await stop(id);
    if (selectedId === id && view === "view") {
      setSelectedId(null);
      setView("list");
    }
  }, [selectedId, stop, view]);

  // If we are showing a profile viewer but the running browser goes away
  // (crashed or closed by the user), fall back to the list instead of leaving
  // a blank screen. The 3s polling in useProfiles updates `selected.status`.
  useEffect(() => {
    if (view === "view" && selected && selected.status !== "running") {
      setView("list");
      setSelectedId(null);
    }
  }, [view, selected]);

  const handleBatchStopProfiles = useCallback(async (ids: string[]) => {
    for (const id of ids) {
      await stop(id);
    }
    if (selectedId && ids.includes(selectedId) && view === "view") {
      setSelectedId(null);
      setView("list");
    }
  }, [selectedId, stop, view]);

  const handleCreateGroup = useCallback(async (name: string, color?: string | null) => {
    await api.createGroup({ name, color });
    await loadManagerData();
  }, [loadManagerData]);

  const handleDeleteGroup = useCallback(async (id: string) => {
    await api.deleteGroup(id);
    await refreshAll();
  }, [refreshAll]);

  const handleCreateProxyPreset = useCallback(async (data: { name: string; proxy: string; mode: string }) => {
    await api.createProxyPreset(data);
    await loadManagerData();
  }, [loadManagerData]);

  const handleCreateProxyPresets = useCallback(async (items: { name: string; proxy: string; mode: string }[]) => {
    await api.createProxyPresets(items);
    await loadManagerData();
  }, [loadManagerData]);

  const handleDeleteProxyPreset = useCallback(async (id: string) => {
    await api.deleteProxyPreset(id);
    await loadManagerData();
  }, [loadManagerData]);

  const handleRestoreProfile = useCallback(async (id: string) => {
    await api.restoreProfile(id);
    await refreshAll();
  }, [refreshAll]);

  const handlePurgeProfile = useCallback(async (id: string) => {
    await api.purgeProfile(id);
    await refreshAll();
  }, [refreshAll]);

  const handleVncDisconnect = useCallback(() => {
    setView("list");
  }, []);

  if (loading) {
    return (
      <div className="h-screen flex items-center justify-center">
        <div className="text-gray-500 text-sm">加载中...</div>
      </div>
    );
  }

  return (
    <div className="h-screen">
      {view === "list" && (
        <EnvironmentManager
          profiles={profiles}
          groups={groups}
          proxyPresets={proxyPresets}
          trashProfiles={trashProfiles}
          error={error || managerError}
          authRequired={authRequired}
          authUsername={authUsername}
          versions={versions}
          onNew={handleNew}
          onEdit={handleEdit}
          onDuplicate={handleDuplicate}
          onDelete={handleDeleteById}
          onUpdateNotes={handleUpdateNotes}
          onLaunch={handleLaunchProfile}
          onBatchLaunch={handleBatchLaunchProfiles}
          onStop={handleStopProfile}
          onBatchStop={handleBatchStopProfiles}
          onRefresh={refreshAll}
          onCreateGroup={handleCreateGroup}
          onDeleteGroup={handleDeleteGroup}
          onCreateProxyPreset={handleCreateProxyPreset}
          onCreateProxyPresets={handleCreateProxyPresets}
          onDeleteProxyPreset={handleDeleteProxyPreset}
          onRestoreProfile={handleRestoreProfile}
          onPurgeProfile={handlePurgeProfile}
          onAccount={() => setAccountOpen(true)}
          onLogout={onLogout}
        />
      )}

      {view === "create" && (
        <ProfileForm
          profile={null}
          groups={groups}
          proxyPresets={proxyPresets}
          hostOS={hostOS}
          hostArch={hostArch}
          hostScreen={hostScreen}
          onSave={handleCreate}
          onCancel={() => setView("list")}
        />
      )}

      {view === "edit" && selected && (
        <ProfileForm
          profile={selected}
          groups={groups}
          proxyPresets={proxyPresets}
          hostOS={hostOS}
          hostArch={hostArch}
          hostScreen={hostScreen}
          onSave={handleUpdate}
          onDelete={handleFormDelete}
          onCancel={() => {
            setSelectedId(null);
            setView("list");
          }}
        />
      )}

      {view === "view" && selected && selected.status === "running" && (
        selected.viewer_mode === "vnc" ? (
          <ProfileViewer
            key={selected.id}
            profileId={selected.id}
            cdpUrl={selected.cdp_url}
            clipboardSync={selected.clipboard_sync}
            onDisconnect={handleVncDisconnect}
          />
        ) : (
          <NativeWindowStatus
            key={selected.id}
            profileId={selected.id}
            profileName={selected.name}
            cdpUrl={selected.cdp_url}
            browserEngine={selected.browser_engine}
            launchMode={selected.launch_mode}
          />
        )
      )}

      {accountOpen && (
        <AccountSettings
          username={authUsername}
          onClose={() => setAccountOpen(false)}
          onUpdated={onAccountUpdated}
        />
      )}

      {pendingLaunch && (
        <PreflightDialog
          entries={pendingLaunch.entries}
          onCancel={() => setPendingLaunch(null)}
          onConfirm={() => void confirmPendingLaunch()}
        />
      )}
    </div>
  );
}
