// Device presets for the editor. Carried over unchanged from the current
// panel (src/lib/deviceProfiles.ts): both editors must offer the same devices.
import type { BrowserEngine, EditorForm as ProfileCreateData, HostArch, HostOS } from "./types";

export type DeviceProfileId = string;
export type DevicePlatform = "macos" | "windows" | "ios";
export type DeviceArch = "arm64" | "x86_64";

export type DeviceProfileFamily =
  | "原生"
  | "Windows 笔记本"
  | "Windows 台式机"
  | "MacBook Air"
  | "MacBook Pro"
  | "iMac"
  | "Mac mini"
  | "Mac Studio"
  | "Mac Pro"
  | "iPhone";

export interface DeviceProfilePreset {
  id: DeviceProfileId;
  name: string;
  family: DeviceProfileFamily;
  chip: string;
  platform: DevicePlatform;
  arch?: DeviceArch | null;
  screen_width: number;
  screen_height: number;
  hardware_concurrency: number | null;
  device_memory: number | null;
  gpu_vendor: string | null;
  gpu_renderer: string | null;
  user_agent: string | null;
  color_scheme?: "light" | "dark" | "no-preference" | null;
}

const APPLE_GPU_VENDOR = "Google Inc. (Apple)";
const MACOS_INTEL_GPU_VENDOR = "Google Inc. (Intel)";
const MACOS_AMD_GPU_VENDOR = "Google Inc. (AMD)";
const WINDOWS_INTEL_GPU_VENDOR = "Google Inc. (Intel)";
const WINDOWS_NVIDIA_GPU_VENDOR = "Google Inc. (NVIDIA)";
const WINDOWS_AMD_GPU_VENDOR = "Google Inc. (AMD)";

function appleRenderer(chip: string): string {
  return `ANGLE (Apple, ANGLE Metal Renderer: Apple ${chip}, Unspecified Version)`;
}

function intelMacRenderer(vendor: "Intel" | "AMD", model: string): string {
  const vendorPrefix = vendor === "Intel" ? "Intel Inc." : "ATI Technologies Inc.";
  return `ANGLE (${vendorPrefix}, ANGLE Metal Renderer: ${model}, Unspecified Version)`;
}

// Chrome on Windows puts the GPU's PCI device id in the renderer string; one without it matches no real machine.
function windowsRenderer(vendor: "Intel" | "NVIDIA" | "AMD", renderer: string, deviceId: string): string {
  return `ANGLE (${vendor}, ${renderer} (0x${deviceId.padStart(8, "0")}) Direct3D11 vs_5_0 ps_5_0, D3D11)`;
}

function appleProfile(
  id: string,
  family: DeviceProfileFamily,
  name: string,
  chip: string,
  screenWidth: number,
  screenHeight: number,
  cpuThreads: number,
): DeviceProfilePreset {
  return {
    id,
    name,
    family,
    chip,
    platform: "macos",
    arch: "arm64",
    screen_width: screenWidth,
    screen_height: screenHeight,
    hardware_concurrency: cpuThreads,
    device_memory: 8,
    gpu_vendor: APPLE_GPU_VENDOR,
    gpu_renderer: appleRenderer(chip),
    user_agent: null,
    color_scheme: null,
  };
}

function intelMacProfile(
  id: string,
  family: DeviceProfileFamily,
  name: string,
  chip: string,
  screenWidth: number,
  screenHeight: number,
  cpuThreads: number,
  gpuVendor: string,
  gpuRenderer: string,
): DeviceProfilePreset {
  return {
    id,
    name,
    family,
    chip,
    platform: "macos",
    arch: "x86_64",
    screen_width: screenWidth,
    screen_height: screenHeight,
    hardware_concurrency: cpuThreads,
    device_memory: 8,
    gpu_vendor: gpuVendor,
    gpu_renderer: gpuRenderer,
    user_agent: null,
    color_scheme: null,
  };
}

// Safari's own string; backend/ios_persona.py carries the same one.
const IPHONE_USER_AGENT =
  "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.3 Mobile/15E148 Safari/604.1";

function iphoneProfile(id: string, name: string, screenWidth: number, screenHeight: number): DeviceProfilePreset {
  return {
    id,
    name,
    family: "iPhone",
    chip: "Apple",
    platform: "ios",
    screen_width: screenWidth,
    screen_height: screenHeight,
    hardware_concurrency: 6,
    device_memory: null, // Safari has no navigator.deviceMemory
    gpu_vendor: "Apple Inc.",
    gpu_renderer: "Apple GPU",
    user_agent: IPHONE_USER_AGENT,
    color_scheme: null,
  };
}

function windowsProfile(
  id: string,
  family: DeviceProfileFamily,
  name: string,
  cpu: string,
  screenWidth: number,
  screenHeight: number,
  cpuThreads: number,
  gpuVendor: string,
  gpuRenderer: string,
): DeviceProfilePreset {
  return {
    id,
    name,
    family,
    chip: cpu,
    platform: "windows",
    screen_width: screenWidth,
    screen_height: screenHeight,
    hardware_concurrency: cpuThreads,
    device_memory: 8,
    gpu_vendor: gpuVendor,
    gpu_renderer: gpuRenderer,
    user_agent: null,
    color_scheme: null,
  };
}

export const DEVICE_PROFILES: DeviceProfilePreset[] = [
  {
    id: "native_macos",
    name: "真实 Mac 原生",
    family: "原生",
    chip: "Native",
    platform: "macos",
    screen_width: 1280,
    screen_height: 720,
    hardware_concurrency: null,
    device_memory: null,
    gpu_vendor: null,
    gpu_renderer: null,
    user_agent: null,
    color_scheme: null,
  },
  {
    id: "native_windows",
    name: "真实 Windows 原生",
    family: "原生",
    chip: "Native",
    platform: "windows",
    screen_width: 1920,
    screen_height: 1080,
    hardware_concurrency: null,
    device_memory: null,
    gpu_vendor: null,
    gpu_renderer: null,
    user_agent: null,
    color_scheme: null,
  },

  windowsProfile(
    "win_laptop_iris_xe_2256",
    "Windows 笔记本",
    "Windows 笔记本 · Intel Iris Xe · 2256×1504",
    "Intel Core i5 / i7 U 系列",
    2256,
    1504,
    8,
    WINDOWS_INTEL_GPU_VENDOR,
    windowsRenderer("Intel", "Intel(R) Iris(R) Xe Graphics", "9A49"),
  ),
  windowsProfile(
    "win_laptop_iris_xe_1920",
    "Windows 笔记本",
    "Windows 笔记本 · Intel Iris Xe · 1920×1200",
    "Intel Core i5 / i7 P 系列",
    1920,
    1200,
    12,
    WINDOWS_INTEL_GPU_VENDOR,
    windowsRenderer("Intel", "Intel(R) Iris(R) Xe Graphics", "46A6"),
  ),
  windowsProfile(
    "win_laptop_arc_2880",
    "Windows 笔记本",
    "Windows 笔记本 · Intel Arc · 2880×1800",
    "Intel Core Ultra 5 / 7",
    2880,
    1800,
    16,
    WINDOWS_INTEL_GPU_VENDOR,
    windowsRenderer("Intel", "Intel(R) Arc(TM) Graphics", "7D55"),
  ),
  windowsProfile(
    "win_laptop_rtx_4060_2560",
    "Windows 笔记本",
    "Windows 游戏本 · RTX 4060 Laptop · 2560×1600",
    "Intel Core i7 / Ryzen 7 H 系列",
    2560,
    1600,
    16,
    WINDOWS_NVIDIA_GPU_VENDOR,
    windowsRenderer("NVIDIA", "NVIDIA GeForce RTX 4060 Laptop GPU", "28A0"),
  ),
  windowsProfile(
    "win_desktop_uhd_770_1080",
    "Windows 台式机",
    "Windows 台式机 · Intel UHD 770 · 1920×1080",
    "Intel Core i5 / i7 台式机",
    1920,
    1080,
    16,
    WINDOWS_INTEL_GPU_VENDOR,
    windowsRenderer("Intel", "Intel(R) UHD Graphics 770", "4680"),
  ),
  windowsProfile(
    "win_desktop_rtx_3060_1440",
    "Windows 台式机",
    "Windows 台式机 · RTX 3060 · 2560×1440",
    "Intel Core i5 / Ryzen 5 台式机",
    2560,
    1440,
    12,
    WINDOWS_NVIDIA_GPU_VENDOR,
    windowsRenderer("NVIDIA", "NVIDIA GeForce RTX 3060", "2503"),
  ),
  windowsProfile(
    "win_desktop_rtx_4060_1440",
    "Windows 台式机",
    "Windows 台式机 · RTX 4060 · 2560×1440",
    "Intel Core i7 / Ryzen 7 台式机",
    2560,
    1440,
    16,
    WINDOWS_NVIDIA_GPU_VENDOR,
    windowsRenderer("NVIDIA", "NVIDIA GeForce RTX 4060", "2882"),
  ),
  windowsProfile(
    "win_desktop_rx_6600_1440",
    "Windows 台式机",
    "Windows 台式机 · Radeon RX 6600 · 2560×1440",
    "AMD Ryzen 5 / Ryzen 7 台式机",
    2560,
    1440,
    16,
    WINDOWS_AMD_GPU_VENDOR,
    windowsRenderer("AMD", "AMD Radeon RX 6600", "73FF"),
  ),

  appleProfile("mba_13_m1_2020", "MacBook Air", "MacBook Air 13 M1 (2020)", "M1", 1440, 900, 8),
  appleProfile("mba_13_m2_2022", "MacBook Air", "MacBook Air 13 M2 (2022)", "M2", 1470, 956, 8),
  appleProfile("mba_15_m2_2023", "MacBook Air", "MacBook Air 15 M2 (2023)", "M2", 1710, 1107, 8),
  appleProfile("mba_13_m3_2024", "MacBook Air", "MacBook Air 13 M3 (2024)", "M3", 1470, 956, 8),
  appleProfile("mba_15_m3_2024", "MacBook Air", "MacBook Air 15 M3 (2024)", "M3", 1710, 1107, 8),
  appleProfile("mba_13_m4_2025", "MacBook Air", "MacBook Air 13 M4 (2025)", "M4", 1470, 956, 10),
  appleProfile("mba_15_m4_2025", "MacBook Air", "MacBook Air 15 M4 (2025)", "M4", 1710, 1107, 10),
  appleProfile("mba_13_m5", "MacBook Air", "MacBook Air 13 M5", "M5", 1470, 956, 10),
  appleProfile("mba_15_m5", "MacBook Air", "MacBook Air 15 M5", "M5", 1710, 1107, 10),

  appleProfile("mbp_13_m1_2020", "MacBook Pro", "MacBook Pro 13 M1 (2020)", "M1", 1440, 900, 8),
  appleProfile("mbp_13_m2_2022", "MacBook Pro", "MacBook Pro 13 M2 (2022)", "M2", 1440, 900, 8),
  appleProfile("mbp_14_m1_pro_2021", "MacBook Pro", "MacBook Pro 14 M1 Pro (2021)", "M1 Pro", 1512, 982, 10),
  appleProfile("mbp_14_m1_max_2021", "MacBook Pro", "MacBook Pro 14 M1 Max (2021)", "M1 Max", 1512, 982, 10),
  appleProfile("mbp_16_m1_pro_2021", "MacBook Pro", "MacBook Pro 16 M1 Pro (2021)", "M1 Pro", 1728, 1117, 10),
  appleProfile("mbp_16_m1_max_2021", "MacBook Pro", "MacBook Pro 16 M1 Max (2021)", "M1 Max", 1728, 1117, 10),
  appleProfile("mbp_14_m2_pro_2023", "MacBook Pro", "MacBook Pro 14 M2 Pro (2023)", "M2 Pro", 1512, 982, 12),
  appleProfile("mbp_14_m2_max_2023", "MacBook Pro", "MacBook Pro 14 M2 Max (2023)", "M2 Max", 1512, 982, 12),
  appleProfile("mbp_16_m2_pro_2023", "MacBook Pro", "MacBook Pro 16 M2 Pro (2023)", "M2 Pro", 1728, 1117, 12),
  appleProfile("mbp_16_m2_max_2023", "MacBook Pro", "MacBook Pro 16 M2 Max (2023)", "M2 Max", 1728, 1117, 12),
  appleProfile("mbp_14_m3_2023", "MacBook Pro", "MacBook Pro 14 M3 (2023)", "M3", 1512, 982, 8),
  appleProfile("mbp_14_m3_pro_2023", "MacBook Pro", "MacBook Pro 14 M3 Pro (2023)", "M3 Pro", 1512, 982, 12),
  appleProfile("mbp_14_m3_max_2023", "MacBook Pro", "MacBook Pro 14 M3 Max (2023)", "M3 Max", 1512, 982, 16),
  appleProfile("mbp_16_m3_pro_2023", "MacBook Pro", "MacBook Pro 16 M3 Pro (2023)", "M3 Pro", 1728, 1117, 12),
  appleProfile("mbp_16_m3_max_2023", "MacBook Pro", "MacBook Pro 16 M3 Max (2023)", "M3 Max", 1728, 1117, 16),
  appleProfile("mbp_14_m4_2024", "MacBook Pro", "MacBook Pro 14 M4 (2024)", "M4", 1512, 982, 10),
  appleProfile("mbp_14_m4_pro_2024", "MacBook Pro", "MacBook Pro 14 M4 Pro (2024)", "M4 Pro", 1512, 982, 14),
  appleProfile("mbp_14_m4_max_2024", "MacBook Pro", "MacBook Pro 14 M4 Max (2024)", "M4 Max", 1512, 982, 16),
  appleProfile("mbp_16_m4_pro_2024", "MacBook Pro", "MacBook Pro 16 M4 Pro (2024)", "M4 Pro", 1728, 1117, 14),
  appleProfile("mbp_16_m4_max_2024", "MacBook Pro", "MacBook Pro 16 M4 Max (2024)", "M4 Max", 1728, 1117, 16),
  appleProfile("mbp_14_m5", "MacBook Pro", "MacBook Pro 14 M5", "M5", 1512, 982, 10),
  appleProfile("mbp_14_m5_pro", "MacBook Pro", "MacBook Pro 14 M5 Pro", "M5 Pro", 1512, 982, 14),
  appleProfile("mbp_14_m5_max", "MacBook Pro", "MacBook Pro 14 M5 Max", "M5 Max", 1512, 982, 16),
  appleProfile("mbp_16_m5_pro", "MacBook Pro", "MacBook Pro 16 M5 Pro", "M5 Pro", 1728, 1117, 14),
  appleProfile("mbp_16_m5_max", "MacBook Pro", "MacBook Pro 16 M5 Max", "M5 Max", 1728, 1117, 16),

  appleProfile("imac_24_m1_2021", "iMac", "iMac 24 M1 (2021)", "M1", 2240, 1260, 8),
  appleProfile("imac_24_m3_2023", "iMac", "iMac 24 M3 (2023)", "M3", 2240, 1260, 8),
  appleProfile("imac_24_m4_2024", "iMac", "iMac 24 M4 (2024)", "M4", 2240, 1260, 10),

  appleProfile("mac_mini_m1_2020", "Mac mini", "Mac mini M1 (2020)", "M1", 2560, 1440, 8),
  appleProfile("mac_mini_m2_2023", "Mac mini", "Mac mini M2 (2023)", "M2", 2560, 1440, 8),
  appleProfile("mac_mini_m2_pro_2023", "Mac mini", "Mac mini M2 Pro (2023)", "M2 Pro", 3840, 2160, 12),
  appleProfile("mac_mini_m4_2024", "Mac mini", "Mac mini M4 (2024)", "M4", 2560, 1440, 10),
  appleProfile("mac_mini_m4_pro_2024", "Mac mini", "Mac mini M4 Pro (2024)", "M4 Pro", 3840, 2160, 14),

  appleProfile("mac_studio_m1_max_2022", "Mac Studio", "Mac Studio M1 Max (2022)", "M1 Max", 3840, 2160, 10),
  appleProfile("mac_studio_m1_ultra_2022", "Mac Studio", "Mac Studio M1 Ultra (2022)", "M1 Ultra", 5120, 2880, 20),
  appleProfile("mac_studio_m2_max_2023", "Mac Studio", "Mac Studio M2 Max (2023)", "M2 Max", 3840, 2160, 12),
  appleProfile("mac_studio_m2_ultra_2023", "Mac Studio", "Mac Studio M2 Ultra (2023)", "M2 Ultra", 5120, 2880, 24),
  appleProfile("mac_studio_m4_max_2025", "Mac Studio", "Mac Studio M4 Max (2025)", "M4 Max", 3840, 2160, 16),
  appleProfile("mac_studio_m3_ultra_2025", "Mac Studio", "Mac Studio M3 Ultra (2025)", "M3 Ultra", 5120, 2880, 28),

  appleProfile("mac_pro_m2_ultra_2023", "Mac Pro", "Mac Pro M2 Ultra (2023)", "M2 Ultra", 5120, 2880, 24),

  intelMacProfile(
    "mba_13_intel_2020",
    "MacBook Air",
    'MacBook Air 13" (Intel 2020)',
    "Intel Core i5",
    1440,
    900,
    8,
    MACOS_INTEL_GPU_VENDOR,
    intelMacRenderer("Intel", "Intel(R) Iris(TM) Plus Graphics"),
  ),
  intelMacProfile(
    "mbp_13_intel_2020",
    "MacBook Pro",
    'MacBook Pro 13" (Intel 2020)',
    "Intel Core i5",
    1440,
    900,
    8,
    MACOS_INTEL_GPU_VENDOR,
    intelMacRenderer("Intel", "Intel(R) Iris(TM) Plus Graphics"),
  ),
  intelMacProfile(
    "mbp_16_intel_2019",
    "MacBook Pro",
    'MacBook Pro 16" (Intel 2019)',
    "Intel Core i7",
    1792,
    1120,
    12,
    MACOS_AMD_GPU_VENDOR,
    intelMacRenderer("AMD", "AMD Radeon Pro 5300M"),
  ),
  intelMacProfile(
    "mbp_16_intel_i9_2019",
    "MacBook Pro",
    'MacBook Pro 16" (Intel i9 2019)',
    "Intel Core i9",
    1792,
    1120,
    16,
    MACOS_AMD_GPU_VENDOR,
    intelMacRenderer("AMD", "AMD Radeon Pro 5500M"),
  ),
  intelMacProfile(
    "imac_27_intel_2020",
    "iMac",
    'iMac 27" (Intel 2020)',
    "Intel Core i7",
    2560,
    1440,
    16,
    MACOS_AMD_GPU_VENDOR,
    intelMacRenderer("AMD", "AMD Radeon Pro 5500 XT"),
  ),
  intelMacProfile(
    "imac_21_intel_2019",
    "iMac",
    'iMac 21.5" (Intel 2019)',
    "Intel Core i5",
    2048,
    1152,
    6,
    MACOS_AMD_GPU_VENDOR,
    intelMacRenderer("AMD", "AMD Radeon Pro 560X"),
  ),
  intelMacProfile(
    "mac_mini_intel_2018",
    "Mac mini",
    "Mac mini (Intel 2018)",
    "Intel Core i7",
    1920,
    1080,
    12,
    MACOS_INTEL_GPU_VENDOR,
    intelMacRenderer("Intel", "Intel(R) UHD Graphics 630"),
  ),
  intelMacProfile(
    "mac_pro_intel_2019",
    "Mac Pro",
    "Mac Pro (Intel 2019)",
    "Intel Xeon W",
    2560,
    1440,
    16,
    MACOS_AMD_GPU_VENDOR,
    intelMacRenderer("AMD", "AMD Radeon Pro 580X"),
  ),

  iphoneProfile("iphone_se3", "iPhone SE (第 3 代)", 375, 667),
  iphoneProfile("iphone_13", "iPhone 13", 390, 844),
  iphoneProfile("iphone_14", "iPhone 14", 390, 844),
  iphoneProfile("iphone_15", "iPhone 15", 393, 852),
  iphoneProfile("iphone_15_pro_max", "iPhone 15 Pro Max", 430, 932),
  iphoneProfile("iphone_16", "iPhone 16", 393, 852),
  iphoneProfile("iphone_16_pro", "iPhone 16 Pro", 402, 874),
  iphoneProfile("iphone_16_pro_max", "iPhone 16 Pro Max", 440, 956),
];

export const DEVICE_PROFILE_FAMILIES: DeviceProfileFamily[] = [
  "原生",
  "Windows 笔记本",
  "Windows 台式机",
  "MacBook Air",
  "MacBook Pro",
  "iMac",
  "Mac mini",
  "Mac Studio",
  "Mac Pro",
  "iPhone",
];

export const DEFAULT_DEVICE_PROFILE_ID: DeviceProfileId = "native_macos";
export const DEFAULT_WINDOWS_CLOAK_DEVICE_PROFILE_ID: DeviceProfileId = "win_desktop_uhd_770_1080";
export const DEFAULT_DEVICE_PROFILE_IDS: Record<DevicePlatform, DeviceProfileId> = {
  macos: "native_macos",
  windows: "native_windows",
  ios: "iphone_15",
};

export function getDevicePlatformForHost(hostOS?: HostOS | null): DevicePlatform {
  return hostOS === "windows" ? "windows" : "macos";
}

export function getDefaultDeviceProfileId(hostOS?: HostOS | DevicePlatform | null): DeviceProfileId {
  if (hostOS === "ios") return DEFAULT_DEVICE_PROFILE_IDS.ios;
  return hostOS === "windows" ? DEFAULT_DEVICE_PROFILE_IDS.windows : DEFAULT_DEVICE_PROFILE_IDS.macos;
}

/** Default device preset for a newly created CloakBrowser profile on this host. */
export function getDefaultNewDeviceProfileId(hostOS?: HostOS | DevicePlatform | null): DeviceProfileId {
  if (hostOS === "ios") return DEFAULT_DEVICE_PROFILE_IDS.ios;
  return hostOS === "windows" ? DEFAULT_WINDOWS_CLOAK_DEVICE_PROFILE_ID : DEFAULT_DEVICE_PROFILE_IDS.macos;
}

export function getDeviceProfile(id?: string | null): DeviceProfilePreset {
  return DEVICE_PROFILES.find((profile) => profile.id === id) ?? DEVICE_PROFILES[0]!;
}

/** An iPhone look runs on a Mac (its fonts, GPU stack and input); a Windows PC has none. */
export function platformFitsHost(platform: string | undefined, host: DevicePlatform): boolean {
  return platform === host || (host === "macos" && platform === "ios");
}

export function isIntelMacHost(hostArch?: HostArch | null): boolean {
  const value = (hostArch ?? "").trim().toLowerCase();
  return value === "x86_64" || value === "amd64" || value === "x64";
}

/** Match macOS presets to the host CPU architecture; native/Windows/iPhone presets fit any arch. */
export function presetFitsHostArch(preset: DeviceProfilePreset, hostArch?: HostArch | null): boolean {
  if (preset.platform !== "macos" || !preset.arch) return true;
  return isIntelMacHost(hostArch) ? preset.arch === "x86_64" : preset.arch === "arm64";
}

/** The presets this computer can run: its own system's, plus the iPhones on a Mac. */
export function getDeviceProfilesForPlatform(platform: DevicePlatform, hostArch?: HostArch | null): DeviceProfilePreset[] {
  return DEVICE_PROFILES.filter((profile) => platformFitsHost(profile.platform, platform) && presetFitsHostArch(profile, hostArch));
}

export function getDeviceProfileFamiliesForPlatform(platform: DevicePlatform, hostArch?: HostArch | null): DeviceProfileFamily[] {
  return DEVICE_PROFILE_FAMILIES.filter((family) => (
    DEVICE_PROFILES.some((profile) => platformFitsHost(profile.platform, platform) && presetFitsHostArch(profile, hostArch) && profile.family === family)
  ));
}

/** Only the presets belonging to one chosen OS (e.g. macOS desktops vs iOS phones). */
export function getDeviceProfilesForExactPlatform(platform: DevicePlatform, hostArch?: HostArch | null): DeviceProfilePreset[] {
  return DEVICE_PROFILES.filter((profile) => profile.platform === platform && presetFitsHostArch(profile, hostArch));
}

export function getDeviceProfileFamiliesForExactPlatform(platform: DevicePlatform, hostArch?: HostArch | null): DeviceProfileFamily[] {
  return DEVICE_PROFILE_FAMILIES.filter((family) => (
    DEVICE_PROFILES.some((profile) => profile.platform === platform && presetFitsHostArch(profile, hostArch) && profile.family === family)
  ));
}

export function randomFingerprintSeed() {
  return Math.floor(Math.random() * 90000) + 10000;
}

export function applyDeviceProfile(
  current: ProfileCreateData,
  preset: DeviceProfilePreset,
): ProfileCreateData {
  // iOS defaults to real Apple WebKit (Safari engine), while allowing explicit cloakbrowser fallback.
  const browserEngine: BrowserEngine = preset.platform === "ios"
    ? (current.browser_engine === "cloakbrowser" ? "cloakbrowser" : "webkit")
    : (current.browser_engine === "cloakbrowser" ? "cloakbrowser" : "system_chrome");
  const isNative = browserEngine === "system_chrome";

  return {
    ...current,
    browser_engine: browserEngine,
    device_profile: preset.id,
    platform: preset.platform,
    screen_width: preset.screen_width,
    screen_height: preset.screen_height,
    gpu_vendor: isNative ? null : preset.gpu_vendor,
    gpu_renderer: isNative ? null : preset.gpu_renderer,
    hardware_concurrency: isNative ? null : preset.hardware_concurrency,
    device_memory: isNative ? null : preset.device_memory,
    user_agent: isNative ? null : preset.user_agent,
    color_scheme: preset.color_scheme ?? null,
    fingerprint_seed: current.fingerprint_seed ?? randomFingerprintSeed(),
  };
}
