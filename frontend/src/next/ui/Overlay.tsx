import * as RadixDialog from "@radix-ui/react-dialog";
import * as RadixMenu from "@radix-ui/react-dropdown-menu";
import * as RadixPopover from "@radix-ui/react-popover";
import * as RadixTabs from "@radix-ui/react-tabs";
import { Check, X } from "lucide-react";
import type { ReactElement, ReactNode } from "react";
import { cn } from "../shared/lib/cn";
import { IconButton } from "./Button";

// ── Dialog ──────────────────────────────────────────────────────────────────

export function Dialog({
  open,
  onOpenChange,
  title,
  description,
  children,
  footer,
  size = "md",
  dismissible = true,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: ReactNode;
  description?: ReactNode;
  children?: ReactNode;
  footer?: ReactNode;
  size?: "sm" | "md" | "lg";
  /** false while an action runs: Esc and clicks outside then do nothing. */
  dismissible?: boolean;
}) {
  const width = size === "sm" ? "max-w-sm" : size === "lg" ? "max-w-3xl" : "max-w-lg";
  return (
    <RadixDialog.Root open={open} onOpenChange={(next) => (dismissible || next ? onOpenChange(next) : undefined)}>
      <RadixDialog.Portal>
        <RadixDialog.Overlay className="fixed inset-0 z-40 bg-backdrop/30 backdrop-blur-[3px] animate-[cbm-fade-in_200ms_ease-out]" />
        <RadixDialog.Content
          className={cn(
            "fixed left-1/2 top-1/2 z-50 flex max-h-[calc(100vh-48px)] w-[calc(100vw-32px)] -translate-x-1/2 -translate-y-1/2 flex-col",
            "glass-strong rounded-xl !shadow-modal focus:outline-none animate-[cbm-pop-in_220ms_cubic-bezier(0.22,1,0.36,1)]",
            width,
          )}
        >
          <div className="flex items-start gap-3 px-6 pb-3 pt-5">
            <div className={cn("min-w-0 flex-1", dismissible && "pr-8")}>
              <RadixDialog.Title className="text-md font-semibold text-fg">{title}</RadixDialog.Title>
              {description ? (
                <RadixDialog.Description className="mt-1 text-sm text-fg-2">{description}</RadixDialog.Description>
              ) : (
                <RadixDialog.Description className="sr-only">{title}</RadixDialog.Description>
              )}
            </div>
          </div>
          {children && <div className="min-h-0 flex-1 overflow-y-auto px-6 pb-4 text-sm text-fg">{children}</div>}
          {footer && <div className="flex flex-wrap justify-end gap-2 px-6 pb-5 pt-2">{footer}</div>}
          {/* Last in the DOM so the first focus lands in the content, not on 关闭 (with its tooltip). */}
          {dismissible && (
            <RadixDialog.Close asChild>
              <IconButton label="关闭" icon={<X className="h-4 w-4" />} size="sm" className="absolute right-4 top-4" />
            </RadixDialog.Close>
          )}
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  );
}

// ── Dropdown menu ───────────────────────────────────────────────────────────

const menuContent =
  "glass-strong z-50 max-h-[min(75vh,26rem)] min-w-44 overflow-y-auto rounded-md p-1.5 animate-[cbm-pop-in_140ms_cubic-bezier(0.22,1,0.36,1)]";
// No text colour here: callers pick exactly one (text-fg or text-danger), since
// two competing colour utilities resolve by stylesheet order, not class order.
const menuItem =
  "flex h-9 cursor-default select-none items-center gap-2 rounded-[10px] px-3 text-sm outline-none " +
  "data-[disabled]:pointer-events-none data-[disabled]:opacity-50";
// macOS menus highlight the row in solid blue (red for a destructive one) with white text.
const menuHighlight = "data-[highlighted]:bg-accent-fill data-[highlighted]:text-accent-on";

export function Menu({ trigger, children, align = "end" }: { trigger: ReactElement; children: ReactNode; align?: "start" | "end" }) {
  return (
    <RadixMenu.Root>
      <RadixMenu.Trigger asChild>{trigger}</RadixMenu.Trigger>
      <RadixMenu.Portal>
        <RadixMenu.Content align={align} sideOffset={4} className={menuContent}>
          {children}
        </RadixMenu.Content>
      </RadixMenu.Portal>
    </RadixMenu.Root>
  );
}

export function MenuItem({
  children,
  icon,
  onSelect,
  danger,
  disabled,
  shortcut,
}: {
  children: ReactNode;
  icon?: ReactNode;
  onSelect: () => void;
  danger?: boolean;
  disabled?: boolean;
  shortcut?: string;
}) {
  return (
    <RadixMenu.Item className={cn(menuItem, danger ? "text-danger data-[highlighted]:bg-danger data-[highlighted]:text-danger-on" : cn("text-fg", menuHighlight))} onSelect={onSelect} disabled={disabled}>
      <span className="flex h-4 w-4 items-center justify-center" aria-hidden>
        {icon}
      </span>
      <span className="flex-1">{children}</span>
      {shortcut && <span className="text-xs opacity-60">{shortcut}</span>}
    </RadixMenu.Item>
  );
}

export function MenuRadioGroup({
  value,
  onValueChange,
  options,
  label,
}: {
  value: string;
  onValueChange: (value: string) => void;
  options: { value: string; label: ReactNode; icon?: ReactNode }[];
  label?: ReactNode;
}) {
  return (
    <>
      {label && <RadixMenu.Label className="px-2 py-1 text-xs text-fg-3">{label}</RadixMenu.Label>}
      <RadixMenu.RadioGroup value={value} onValueChange={onValueChange}>
        {options.map((option) => (
          <RadixMenu.RadioItem key={option.value} value={option.value} className={cn(menuItem, "text-fg", menuHighlight)}>
            <span className="flex h-4 w-4 items-center justify-center" aria-hidden>
              {option.icon}
            </span>
            <span className="flex-1">{option.label}</span>
            <RadixMenu.ItemIndicator>
              <Check className="h-4 w-4" aria-hidden />
            </RadixMenu.ItemIndicator>
          </RadixMenu.RadioItem>
        ))}
      </RadixMenu.RadioGroup>
    </>
  );
}

export function MenuSeparator() {
  return <RadixMenu.Separator className="mx-2 my-1.5 h-px bg-border" />;
}

// ── Popover ─────────────────────────────────────────────────────────────────

export function Popover({
  trigger,
  children,
  align = "end",
  label,
  onOpenChange,
}: {
  trigger: ReactElement;
  children: ReactNode;
  align?: "start" | "center" | "end";
  label: string;
  onOpenChange?: (open: boolean) => void;
}) {
  return (
    <RadixPopover.Root onOpenChange={onOpenChange}>
      <RadixPopover.Trigger asChild>{trigger}</RadixPopover.Trigger>
      <RadixPopover.Portal>
        <RadixPopover.Content
          aria-label={label}
          align={align}
          sideOffset={6}
          className="glass-strong z-50 w-72 max-w-[calc(100vw-32px)] rounded-md p-4 text-sm animate-[cbm-pop-in_140ms_cubic-bezier(0.22,1,0.36,1)] focus:outline-none"
        >
          {children}
        </RadixPopover.Content>
      </RadixPopover.Portal>
    </RadixPopover.Root>
  );
}

// ── Tabs ────────────────────────────────────────────────────────────────────

export function Tabs({
  value,
  onValueChange,
  tabs,
  label,
  inset,
}: {
  value: string;
  onValueChange: (value: string) => void;
  tabs: { value: string; label: ReactNode; content: ReactNode }[];
  label: string;
  /** Inside a card: a quiet track instead of a floating glass pill. */
  inset?: boolean;
}) {
  return (
    <RadixTabs.Root value={value} onValueChange={onValueChange} className="min-w-0">
      <RadixTabs.List
        aria-label={label}
        className={cn("flex max-w-full overflow-x-auto", inset ? "w-fit gap-0.5 rounded-md bg-surface-3 p-0.5" : "gap-6 border-b border-border")}
      >
        {tabs.map((tab) => (
          <RadixTabs.Trigger
            key={tab.value}
            value={tab.value}
            className={cn(
              "shrink-0 whitespace-nowrap text-sm font-medium text-fg-2 transition-[background-color,color,box-shadow,border-color] duration-fast hover:text-fg",
              inset
                ? "h-7 rounded px-3.5 data-[state=active]:bg-surface data-[state=active]:text-accent data-[state=active]:shadow-raised"
                : "-mb-px h-10 border-b-2 border-transparent px-0.5 data-[state=active]:border-accent data-[state=active]:text-accent",
            )}
          >
            {tab.label}
          </RadixTabs.Trigger>
        ))}
      </RadixTabs.List>
      {tabs.map((tab) => (
        <RadixTabs.Content key={tab.value} value={tab.value} className="pt-4 focus:outline-none">
          {tab.content}
        </RadixTabs.Content>
      ))}
    </RadixTabs.Root>
  );
}
