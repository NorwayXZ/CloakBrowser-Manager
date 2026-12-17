import { ExternalLink, Monitor } from "lucide-react";
import { CdpEndpointButton } from "./CdpEndpointButton";
import { FingerprintReportButton } from "./FingerprintReportButton";

interface NativeWindowStatusProps {
  profileId: string;
  profileName: string;
  cdpUrl: string | null;
  browserEngine?: string | null;
  launchMode?: string | null;
}

export function NativeWindowStatus({
  profileId,
  profileName,
  cdpUrl,
  browserEngine,
  launchMode,
}: NativeWindowStatusProps) {
  const isWebkit = browserEngine === "webkit";
  const isSystemChrome = browserEngine === "system_chrome";
  const isManual = launchMode === "manual" || !cdpUrl;
  const windowLabel = isWebkit ? "Apple WebKit（Safari）" : isSystemChrome ? "Google Chrome 原生" : "CloakBrowser/Chromium";

  return (
    <div className="flex h-full items-center justify-center p-8">
      <div className="max-w-lg rounded-xl border border-border bg-surface-1 p-8 text-center">
        <Monitor className="mx-auto mb-4 h-10 w-10 text-accent" />
        <h2 className="text-lg font-medium text-slate-900">已在原生窗口打开</h2>
        <p className="mt-2 text-sm text-slate-500">
          {profileName} 正在这台电脑上运行。请在弹出的 {windowLabel} 窗口里浏览。
        </p>
        {isManual ? (
          <div className="mt-5 flex flex-wrap items-center justify-center gap-2 text-xs text-emerald-700">
            <ExternalLink className="h-3.5 w-3.5" />
            <span>日常模式：未开启外部 CDP</span>
            <FingerprintReportButton
              profileId={profileId}
              disabled={false}
              disabledReason="起始页尚未完成自动自检"
            />
          </div>
        ) : (
          <div className="mt-5 flex items-center justify-center gap-2 text-xs text-gray-500">
            <ExternalLink className="h-3.5 w-3.5" />
            <span>调试模式：可通过 Manager CDP 使用</span>
            <CdpEndpointButton cdpUrl={cdpUrl} />
            <FingerprintReportButton
              profileId={profileId}
              disabled={!cdpUrl}
              disabledReason="先启动调试连接，再运行指纹自检"
            />
          </div>
        )}
      </div>
    </div>
  );
}
