import { Pencil } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { cn } from "../../shared/lib/cn";
import { Spinner } from "../../ui";
import { useUpdateName } from "./api";
import type { Profile } from "./types";

/**
 * Inline-editable profile name in the homepage table:
 * click directly on the name to rename in place, Enter or blur to save,
 * Esc to cancel — no trip to the full editor page needed.
 */
export function NameField({ profile, className }: { profile: Profile; className?: string }) {
  const saved = profile.name;
  const [draft, setDraft] = useState(saved);
  const [editing, setEditing] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const mutation = useUpdateName();

  const holdDraft = editing || mutation.isPending || mutation.isError;
  useEffect(() => {
    if (!holdDraft) setDraft(saved);
  }, [saved, holdDraft]);

  useEffect(() => {
    if (editing && inputRef.current) {
      inputRef.current.focus();
      inputRef.current.select();
    }
  }, [editing]);

  const commit = () => {
    setEditing(false);
    const next = draft.trim();
    if (!next || next === saved.trim()) {
      setDraft(saved);
      mutation.reset();
      return;
    }
    mutation.mutate({ id: profile.id, name: next });
  };

  const state = mutation.isPending ? "saving" : mutation.isError ? "error" : null;

  if (!editing) {
    return (
      <div className={cn("min-w-0", className)}>
        <button
          type="button"
          onClick={(event) => {
            event.stopPropagation();
            setEditing(true);
          }}
          onDoubleClick={(event) => event.stopPropagation()}
          title={`${saved}（点击直接修改名称）`}
          aria-label={`修改「${saved}」的名称`}
          className={cn(
            "group/name -ml-1.5 inline-flex max-w-full min-w-0 items-center gap-1 rounded px-1.5 py-0.5 text-left font-medium text-fg transition-colors duration-fast",
            "hover:bg-surface-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30",
            state === "error" && "ring-1 ring-danger",
          )}
        >
          <span className="truncate">{mutation.isPending ? draft.trim() || saved : saved}</span>
          {state === "saving" ? (
            <Spinner className="h-3 w-3 shrink-0 text-fg-3" label="正在保存名称" />
          ) : (
            <Pencil
              className="h-3 w-3 shrink-0 text-fg-3 opacity-0 transition-opacity group-hover/name:opacity-100 group-focus-visible/name:opacity-100"
              aria-hidden
            />
          )}
        </button>
        {state === "error" && (
          <p role="alert" className="mt-0.5 text-xs text-danger">
            名称未保存：{mutation.error instanceof Error ? mutation.error.message : "未知错误"}
          </p>
        )}
      </div>
    );
  }

  return (
    <div className={cn("relative min-w-0 flex-1", className)}>
      <input
        ref={inputRef}
        value={draft}
        aria-label={`「${saved}」的名称`}
        placeholder="输入环境名称"
        onChange={(event) => {
          setDraft(event.target.value);
          if (mutation.isError) mutation.reset();
        }}
        onBlur={commit}
        onClick={(event) => event.stopPropagation()}
        onDoubleClick={(event) => event.stopPropagation()}
        onKeyDown={(event) => {
          event.stopPropagation();
          if (event.key === "Escape") {
            setDraft(saved);
            setEditing(false);
          } else if (event.key === "Enter" && !event.nativeEvent.isComposing) {
            event.preventDefault();
            (event.currentTarget as HTMLElement).blur();
          }
        }}
        className="h-7 w-full min-w-[140px] rounded border border-accent bg-surface px-2 text-sm font-medium text-fg focus:outline-none focus:ring-2 focus:ring-accent/25"
      />
    </div>
  );
}
