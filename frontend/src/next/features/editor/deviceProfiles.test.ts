import { describe, expect, it } from "vitest";
import {
  applyDeviceProfile,
  getDefaultDeviceProfileId,
  getDeviceProfile,
  getDeviceProfileFamiliesForExactPlatform,
  getDeviceProfilesForExactPlatform,
  getDeviceProfilesForPlatform,
  getDevicePlatformForHost,
} from "./deviceProfiles";
import { gpuPresetNamesForHost, initialState, randomizeDevice } from "./model";
import type { Profile } from "../profiles/types";

describe("deviceProfiles", () => {
  it("uses host-specific native defaults", () => {
    expect(getDefaultDeviceProfileId("macos")).toBe("native_macos");
    expect(getDefaultDeviceProfileId("windows")).toBe("native_windows");
    expect(getDevicePlatformForHost("windows")).toBe("windows");
    expect(getDevicePlatformForHost("macos")).toBe("macos");
  });

  it("keeps Windows profiles on the Windows platform", () => {
    const profile = getDeviceProfile("native_windows");
    const next = applyDeviceProfile({ name: "test", browser_engine: "cloakbrowser" }, profile);

    expect(next.platform).toBe("windows");
    expect(next.device_profile).toBe("native_windows");
    expect(next.device_memory).toBeNull();
  });

  it("uses logical CSS screen sizes for Retina Mac profiles", () => {
    const macbook = getDeviceProfile("mbp_14_m4_2024");
    const imac = getDeviceProfile("imac_24_m4_2024");

    expect([macbook.screen_width, macbook.screen_height]).toEqual([1512, 982]);
    expect([imac.screen_width, imac.screen_height]).toEqual([2240, 1260]);
  });

  it("applies the browser-visible memory cap to CloakBrowser presets", () => {
    const preset = getDeviceProfile("mbp_14_m4_2024");
    const next = applyDeviceProfile({ name: "test", browser_engine: "cloakbrowser" }, preset);

    expect(next.device_memory).toBe(8);
  });

  it("filters profile lists by platform", () => {
    const windowsProfiles = getDeviceProfilesForPlatform("windows");
    const macProfiles = getDeviceProfilesForPlatform("macos");

    expect(windowsProfiles.length).toBeGreaterThan(1);
    expect(windowsProfiles.every((profile) => profile.platform === "windows")).toBe(true);
    // A Mac also runs the iPhone looks; nothing else but its own system.
    expect(macProfiles.every((profile) => profile.platform === "macos" || profile.platform === "ios")).toBe(true);
    expect(macProfiles.filter((profile) => profile.platform === "macos").length).toBeGreaterThan(1);
  });

  it("filters macOS presets and randomizer by host architecture (x86_64 vs arm64)", () => {
    const intelIds = [
      "mba_13_intel_2020",
      "mbp_13_intel_2020",
      "mbp_16_intel_2019",
      "mbp_16_intel_i9_2019",
      "imac_27_intel_2020",
      "imac_21_intel_2019",
      "mac_mini_intel_2018",
      "mac_pro_intel_2019",
    ];
    const intelMacs = getDeviceProfilesForExactPlatform("macos", "x86_64");
    expect(intelMacs.map((p) => p.id)).toEqual(["native_macos", ...intelIds]);
    expect(getDeviceProfileFamiliesForExactPlatform("macos", "x86_64")).not.toContain("Mac Studio");

    const armMacs = getDeviceProfilesForExactPlatform("macos", "arm64");
    expect(armMacs.some((p) => p.id === "mbp_14_m4_2024")).toBe(true);
    expect(armMacs.some((p) => intelIds.includes(p.id))).toBe(false);

    const mbp16 = getDeviceProfile("mbp_16_intel_2019");
    expect(mbp16).toMatchObject({
      screen_width: 1792,
      screen_height: 1120,
      hardware_concurrency: 12,
      device_memory: 8,
      gpu_vendor: "Google Inc. (AMD)",
      gpu_renderer: "ANGLE (ATI Technologies Inc., ANGLE Metal Renderer: AMD Radeon Pro 5300M, Unspecified Version)",
    });

    const base = initialState(null, "macos", "x86_64").form;
    for (let i = 0; i < intelIds.length; i += 1) {
      const rolled = randomizeDevice(base, "macos", () => i / intelIds.length, "x86_64");
      expect(intelIds).toContain(rolled.device_profile);
    }

    const armRolled = randomizeDevice(base, "macos", () => 0.5, "arm64");
    expect(intelIds).not.toContain(armRolled.device_profile);

    // Editing an ARM preset on an Intel Mac coerces safely back to native_macos.
    const armStored = { ...base, id: "p-arm", name: "ARM", device_profile: "mbp_14_m4_2024" } as unknown as Profile;
    expect(initialState(armStored, "macos", "x86_64").form.device_profile).toBe("native_macos");

    // Host GPU presets match Intel vs Apple Silicon.
    expect(gpuPresetNamesForHost("macos", "x86_64")).toContain("macOS Intel Iris Plus Graphics");
    expect(gpuPresetNamesForHost("macos", "x86_64")).not.toContain("Apple M4");
    expect(gpuPresetNamesForHost("macos", "arm64")).toContain("Apple M4");
    expect(gpuPresetNamesForHost("macos", "arm64")).not.toContain("macOS Intel Iris Plus Graphics");
  });
});
