import { useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, Eraser, Save, Trash2 } from "lucide-react";
import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { useBlocker, useNavigate, useParams } from "react-router";
import { log } from "../../shared/log/logger";
import { cn } from "../../shared/lib/cn";
import { formatShortcut, useHotkeys } from "../../shared/lib/hotkeys";
import { Banner, Button, Dialog, EmptyState, ErrorState, FormLayoutProvider, IconButton, Kbd, Skeleton, useToast } from "../../ui";
import { useManagerStatus } from "../app/api";
import { profileKeys, profilesApi, useGroups, useProfiles } from "../profiles/api";
import { useProfileActions } from "../profiles/actions";
import type { Profile, ProfileCreate } from "../profiles/types";
import { useInstalledKernels, useProxyPresets, type KernelChoicesOverview } from "./api";
import { SECTIONS, type EditorState } from "./model";
import { AdvancedSection } from "./sections/AdvancedSection";
import { BasicSection } from "./sections/BasicSection";
import { groupOf, isNurseryGroupName, isNurseryProfile, seedDeviceLabel, UNGROUPED } from "../profiles/format";
import { FingerprintSection, MoreFingerprintSection } from "./sections/FingerprintSections";
import { ProxySection } from "./sections/ProxySection";
import { SummaryPanel } from "./SummaryPanel";
import type { HostArch, HostOS } from "./types";
import { readDraft, useEditor } from "./useEditor";

const ResetProfileDialog = lazy(() => import("../profiles/ResetProfileDialog").then((m) => ({ default: m.ResetProfileDialog })));

/** /profiles/new, /profiles/:id/edit, /nursery/new and /nursery/:id/edit. */
export function EditorPage({
  mode,
  returnTo = "/profiles",
  defaultGroup,
}: {
  mode: "new" | "edit";
  returnTo?: string;
  defaultGroup?: string;
}) {
  const { id = "" } = useParams();
  const navigate = useNavigate();
  const status = useManagerStatus();
  const profiles = useProfiles();
  const groups = useGroups();
  const presets = useProxyPresets();
  const installedKernels = useInstalledKernels();

  if (status.isPending || (mode === "edit" && profiles.isPending)) return <EditorSkeleton />;
  // A failed background refetch must not unmount the open editor (and its unsaved edits).
  if (status.isError && status.data === undefined) return <ErrorState message={status.error.message} onRetry={() => void status.refetch()} />;
  if (mode === "edit" && profiles.isError && profiles.data === undefined) return <ErrorState message={profiles.error.message} onRetry={() => void profiles.refetch()} />;
  const profile = mode === "edit" ? profiles.data?.find((p) => p.id === id) ?? null : null;
  if (mode === "edit" && !profile) {
    return <EmptyState title="没有这个环境" description="它可能已经被删除，或者移到了回收站。" action={<Button onClick={() => navigate(returnTo)}>回到列表</Button>} />;
  }
  const profileGroup = profile ? groupOf(profile) : defaultGroup || UNGROUPED;
  const backTo =
    returnTo !== "/profiles"
      ? returnTo
      : profile && isNurseryProfile(profile)
        ? "/nursery"
        : profileGroup !== UNGROUPED && !isNurseryGroupName(profileGroup)
          ? `/profiles?g=${encodeURIComponent(profileGroup)}`
          : "/profiles";
  const allGroups = groups.data ?? [];
  const mergedGroups = defaultGroup && !allGroups.some((g) => g.name === defaultGroup)
    ? [...allGroups, { id: defaultGroup, name: defaultGroup, color: "#10b981", created_at: "", updated_at: "" }]
    : allGroups;

  return (
    <Editor
      key={profile?.id ?? (defaultGroup ? `new:${defaultGroup}` : "new")}
      profile={profile}
      hostOS={(status.data?.host_os as HostOS | undefined) ?? null}
      hostArch={status.data?.host_arch ?? null}
      hostScreen={status.data?.host_screen ?? null}
      webkitIosSupported={status.data?.webkit_ios_supported ?? null}
      webkitIosReason={status.data?.webkit_ios_reason ?? null}
      groups={mergedGroups}
      presets={presets.data ?? []}
      kernelChoices={installedKernels.data ?? null}
      returnTo={backTo}
      defaultGroup={defaultGroup}
    />
  );
}

function EditorSkeleton() {
  return (
    <div className="flex flex-col gap-4 p-6" aria-busy="true" aria-label="正在读取">
      <Skeleton className="h-7 w-48" />
      <Skeleton className="h-64 w-full max-w-form" />
      <Skeleton className="h-40 w-full max-w-form" />
    </div>
  );
}

function Editor({
  profile,
  hostOS,
  hostArch,
  hostScreen,
  webkitIosSupported,
  webkitIosReason,
  groups,
  presets,
  kernelChoices,
  returnTo,
  defaultGroup,
}: {
  profile: Profile | null;
  hostOS: HostOS | null;
  hostArch: HostArch | null;
  hostScreen: number[] | null;
  webkitIosSupported: boolean | null;
  webkitIosReason: string | null;
  groups: Parameters<typeof BasicSection>[0]["groups"];
  presets: Parameters<typeof ProxySection>[0]["presets"];
  kernelChoices: KernelChoicesOverview | null;
  returnTo: string;
  defaultGroup?: string;
}) {
  const isEdit = profile !== null;
  const navigate = useNavigate();
  const toast = useToast();
  const queryClient = useQueryClient();
  const { trash } = useProfileActions();
  const editor = useEditor(profile, hostOS, defaultGroup, hostArch);
  const [saving, setSaving] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [nameError, setNameError] = useState<string | null>(null);
  const [draft, setDraft] = useState(() => readDraft(profile?.id ?? null, defaultGroup));
  const [active, setActive] = useState<string>(SECTIONS[0].id);
  const leaving = useRef(false);
  const nameRef = useRef<HTMLInputElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);

  // Ask before leaving with unsaved changes (in-app navigation and closing the window).
  const blocker = useBlocker(({ currentLocation, nextLocation }) => editor.dirty && !leaving.current && currentLocation.pathname !== nextLocation.pathname);
  useEffect(() => {
    if (!editor.dirty) return;
    const onBeforeUnload = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => window.removeEventListener("beforeunload", onBeforeUnload);
  }, [editor.dirty]);

  const leave = (to: string) => {
    leaving.current = true;
    editor.discardDraft();
    navigate(to);
  };

  const save = async () => {
    if (saving) return;
    if (!editor.form.name.trim()) {
      setNameError("请填写名称");
      scrollToElement(nameRef.current, false);
      nameRef.current?.focus({ preventScroll: true });
      return;
    }
    setSaving(true);
    setSaveError(null);
    try {
      const payload = editor.payload() as ProfileCreate;
      const saved = isEdit ? await profilesApi.update(profile.id, payload) : await profilesApi.create(payload);
      queryClient.setQueryData<Profile[]>(profileKeys.list, (list) =>
        list ? (isEdit ? list.map((p) => (p.id === saved.id ? saved : p)) : [saved, ...list]) : list,
      );
      void queryClient.invalidateQueries({ queryKey: profileKeys.list });
      const proxyChanged =
        isEdit &&
        ((payload.proxy ?? null) !== (profile.proxy ?? null) ||
          (payload.proxy_connection_mode ?? "direct") !== (profile.proxy_connection_mode ?? "direct") ||
          (payload.relay_id ?? null) !== (profile.relay_id ?? null));
      const editHint = !isEdit
        ? undefined
        : proxyChanged && profile.status === "running"
          ? "已同步新代理；若出口地区变化，窗口会自动重开并恢复标签页以对齐 WebRTC 与时区指纹。"
          : "已经打开的浏览器若修改了指纹参数，重新打开后会生效。";
      toast.show({ tone: "success", title: isEdit ? `已保存「${saved.name}」` : `已创建「${saved.name}」`, description: editHint });
      const savedHome = isNurseryProfile(saved) ? "/nursery" : "/profiles";
      leave(`${savedHome}?p=${encodeURIComponent(saved.id)}`);
    } catch (error) {
      const text = error instanceof Error && error.message ? error.message : "保存失败，请检查输入后重试";
      log.warn("保存环境失败", { action: isEdit ? "profile.update" : "profile.create", detail: error });
      setSaveError(text);
      scrollRef.current?.scrollTo?.({ top: 0 });
    } finally {
      setSaving(false);
    }
  };

  useHotkeys([{ combo: "mod+s", whileTyping: true, handler: () => void save() }]);

  // Highlight the section in view.
  useEffect(() => {
    const root = scrollRef.current;
    if (!root || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(
      (entries) => {
        const visible = entries.filter((entry) => entry.isIntersecting).sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top);
        const first = visible[0]?.target.id.replace(/^form-/, "");
        if (first) setActive(first);
      },
      { root, rootMargin: "0px 0px -65% 0px" },
    );
    SECTIONS.forEach((section) => {
      const el = document.getElementById(`form-${section.id}`);
      if (el) observer.observe(el);
    });
    return () => observer.disconnect();
  }, []);

  /**
   * Scroll only the editor's own pane. scrollIntoView would also scroll the
   * app shell around it and push the toolbar out of the window.
   */
  const scrollToElement = (el: HTMLElement | null, smooth = true) => {
    const root = scrollRef.current;
    if (!el || !root) return;
    // Leave room for the section tabs, which stick to the top below 1536 px.
    const offset = window.matchMedia?.("(min-width: 1536px)").matches ? 20 : 64;
    const top = el.getBoundingClientRect().top - root.getBoundingClientRect().top + root.scrollTop - offset;
    root.scrollTo?.({ top: Math.max(0, top), behavior: smooth ? "smooth" : "auto" });
  };

  const jump = (id: string) => {
    setActive(id);
    scrollToElement(document.getElementById(`form-${id}`));
  };

  const title = isEdit ? "编辑环境" : "新建环境";

  return (
    <form
      className="flex h-full min-h-0 flex-col"
      noValidate
      onSubmit={(event) => {
        event.preventDefault();
        void save();
      }}
    >
      <div className="flex shrink-0 items-center gap-3 py-2.5">
        <IconButton label="回到环境列表" icon={<ArrowLeft className="h-4 w-4" />} onClick={() => navigate(returnTo)} />
        <div className="min-w-0 flex-1">
          <h1 className="truncate text-md font-semibold tracking-tight text-fg">{title}</h1>
          <p className="truncate text-sm text-fg-3">{editor.form.name || "未命名"}</p>
        </div>
        {isEdit && (
          <Button variant="danger-ghost" icon={<Eraser className="h-3.5 w-3.5" />} onClick={() => setResetting(true)}>
            一键重置环境
          </Button>
        )}
        {isEdit && (
          <Button
            variant="danger-ghost"
            icon={<Trash2 className="h-3.5 w-3.5" />}
            onClick={() =>
              void trash([profile]).then((done) => {
                if (done) leave(returnTo);
              })
            }
          >
            移到回收站
          </Button>
        )}
      </div>

      <div ref={scrollRef} className="min-h-0 flex-1 overflow-y-auto">
        <nav aria-label="表单分区" className="sticky top-0 z-10 -mx-1 flex gap-6 overflow-x-auto border-b border-border bg-canvas px-1">
          {SECTIONS.map((section) => (
            <button
              key={section.id}
              type="button"
              aria-current={active === section.id ? "true" : undefined}
              onClick={() => jump(section.id)}
              className={cn(
                "-mb-px h-10 shrink-0 whitespace-nowrap border-b-2 px-0.5 text-sm font-medium transition-[color,border-color] duration-fast",
                active === section.id ? "border-accent text-accent" : "border-transparent text-fg-2 hover:text-fg",
              )}
            >
              {section.label}
            </button>
          ))}
        </nav>
        <FormLayoutProvider value="inline">
        <div className="grid grid-cols-1 gap-6 py-5 xl:grid-cols-[minmax(0,1fr)_320px]">
          <div className="flex min-w-0 flex-col gap-5">
            {draft && (
              <Banner
                tone="info"
                title="有一份没保存的修改"
                action={
                  <div className="flex gap-2">
                    <Button
                      size="sm"
                      variant="primary"
                      onClick={() => {
                        editor.restore(draft.state as EditorState);
                        setDraft(null);
                      }}
                    >
                      恢复
                    </Button>
                    <Button
                      size="sm"
                      onClick={() => {
                        editor.discardDraft();
                        setDraft(null);
                      }}
                    >
                      丢弃
                    </Button>
                  </div>
                }
              >
                上次编辑到 {new Date(draft.at).toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })}，页面重新加载前没有保存。
              </Banner>
            )}
            {saveError && (
              <Banner tone="danger" title="没有保存">
                {saveError}
              </Banner>
            )}
            {isEdit && profile.platform === "ios" && hostOS !== null && hostOS !== "macos" && (
              <Banner tone="warning" title="iPhone（iOS）环境仅支持在 macOS 上运行">
                {`当前电脑是 ${hostOS === "windows" ? "Windows" : hostOS}，不支持 Apple WebKit 手机环境；下方已自动切换为本机桌面配置，保存后即可作为 ${hostOS === "windows" ? "Windows" : "桌面"} 环境使用。`}
              </Banner>
            )}
            <BasicSection
              ref={nameRef}
              editor={editor}
              profileId={profile?.id ?? null}
              kernelVersion={profile?.kernel_version ?? null}
              hasBeenOpened={Boolean(profile?.last_opened_at)}
              kernelChoices={kernelChoices}
              groups={groups}
              hostOS={hostOS}
              hostArch={hostArch}
              webkitIosSupported={webkitIosSupported}
              webkitIosReason={webkitIosReason}
              nameError={nameError}
              onNameChange={() => setNameError(null)}
              seedDeviceLabel={seedDeviceLabel(profile)}
              seedDeviceApplies={typeof profile?.seed_device?.applies === "boolean" ? profile.seed_device.applies : null}
            />
            <ProxySection editor={editor} presets={presets} />
            <FingerprintSection editor={editor} hostOS={hostOS} hostArch={hostArch} hostScreen={hostScreen} isEdit={isEdit} />
            <MoreFingerprintSection editor={editor} hostOS={hostOS} />
            <AdvancedSection editor={editor} profileId={profile?.id ?? null} hostOS={hostOS} />
          </div>

          <div className="min-w-0 xl:sticky xl:top-14 xl:h-fit">
            <SummaryPanel editor={editor} hostOS={hostOS} hostArch={hostArch} hostScreen={hostScreen} isEdit={isEdit} />
          </div>
        </div>
        </FormLayoutProvider>
      </div>

      <div className="-mx-6 flex shrink-0 flex-wrap items-center justify-end gap-3 border-t border-border bg-surface px-6 py-2.5 lg:-mx-10 lg:px-10">
        <span className={cn("mr-auto flex items-center gap-2 text-sm", editor.dirty ? "text-fg" : "text-fg-3")} aria-live="polite">
          {editor.dirty && <span aria-hidden className="h-2 w-2 rounded-full bg-warning" />}
          {editor.dirty ? "有改动尚未保存" : isEdit ? "没有修改" : "填好名称即可创建，其余都有默认值"}
        </span>
        <Button onClick={() => navigate(returnTo)}>取消</Button>
        <Button type="submit" variant="primary" icon={<Save className="h-3.5 w-3.5" />} loading={saving}>
          {isEdit ? "保存" : "创建"}
          <Kbd tone="inverse">{formatShortcut("mod+s")}</Kbd>
        </Button>
      </div>

      {resetting && isEdit && (
        <Suspense fallback={null}>
          {/* The form holds the old fingerprint: back to the list, where the row shows the new one. */}
          <ResetProfileDialog profile={profile} onClose={() => setResetting(false)} onDone={() => leave(`/profiles?p=${encodeURIComponent(profile.id)}`)} />
        </Suspense>
      )}

      {blocker.state === "blocked" && (
        <Dialog
          open
          size="sm"
          onOpenChange={(open) => !open && blocker.reset?.()}
          title="放弃没保存的修改？"
          description="离开后，这次的修改不会保存。"
          footer={
            <>
              <Button onClick={() => blocker.reset?.()} autoFocus>
                继续编辑
              </Button>
              <Button
                variant="danger"
                onClick={() => {
                  editor.discardDraft();
                  blocker.proceed?.();
                }}
              >
                放弃修改
              </Button>
            </>
          }
        />
      )}
    </form>
  );
}
