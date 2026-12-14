import type { components } from "../../shared/api/schema";

type Schemas = components["schemas"];

export type Profile = Schemas["ProfileResponse"] & {
  google_account_count?: number;
  has_google_session_binding?: boolean;
  last_edited_at?: string | null;
};
export type ProfileCreate = Schemas["ProfileCreate"];
export type ProfileGroup = Schemas["GroupResponse"];
export type LaunchMode = "manual" | "debug";
export type LaunchResult = Schemas["LaunchResponse"];
export type Preflight = Schemas["PreflightResponse"];
export type PreflightIssue = Schemas["PreflightIssue"];
export type DeviceTemplate = Schemas["DeviceTemplateResponse"];
export type BurnResult = Schemas["BurnResponse"];
export type ResetResult = Schemas["ProfileResetResponse"];
/** What a reset does with the profile's mail addresses and vault entries. */
export type ResetBindings = NonNullable<Schemas["ProfileResetRequest"]["bindings"]>;

/** Who drives a running profile: an AI agent, or the person after a takeover. `agent_lease` is an untyped dict in the schema. */
export interface AgentLease {
  holder: string;
  kind: "agent" | "human";
  acquired_at: string;
  expires_at: string;
  seconds_left: number;
}

// The endpoints below return plain dicts on the backend (no response model),
// so their shapes are written out here, matching backend/main.py.

export interface FingerprintIssue {
  severity: "error" | "warning";
  signal: string;
  scope: string;
  expected: unknown;
  actual: unknown;
  message: string;
}

export interface ExternalNetworkProbe {
  egress?: { ip?: string | null; country?: string | null; region?: string | null; city?: string | null; timezone?: string | null };
  transport?: { http_protocol?: string | null; tls_version?: string | null; tls_cipher?: string | null };
  error?: string;
}

export interface FingerprintReport {
  profile_id: string;
  expected: {
    browser_engine: string | null;
    launch_mode: LaunchMode | null;
    external_cdp: boolean;
    locale: string | null;
    timezone: string | null;
  };
  collection: "active" | "passive";
  proxy_geo: { ip?: string | null; country?: string | null; region?: string | null; city?: string | null; source?: string } | null;
  network: { dns_externally_verified: boolean };
  analysis: {
    status: "pass" | "warning" | "fail";
    error_count: number;
    warning_count: number;
    issues: FingerprintIssue[];
  };
  raw: Record<string, unknown>;
}

export interface SentenceSpec {
  country: string;
  city: string | null;
  interests: string[];
  persona_notes: string | null;
  purpose: string | null;
  disposable: boolean;
}

export interface SentenceAssembled {
  name: string;
  platform: string;
  device_profile: string;
  screen_width: number;
  screen_height: number;
  gpu_vendor: string;
  gpu_renderer: string;
  hardware_concurrency: number;
  device_memory: number;
  timezone: string;
  locale: string;
  warmup_targets: string[];
  warmup_enabled: boolean;
  warmup_persona: string | null;
  notes: string | null;
  disposable: boolean;
  fingerprint_options: Record<string, unknown>;
}

export interface SentenceDraft {
  source: "llm" | "fallback";
  spec: SentenceSpec;
  assembled: SentenceAssembled;
  warnings: string[];
}

export interface SentenceOptions {
  countries: { code: string; name: string; locale: string | null; timezone: string | null }[];
  cities: Record<string, { name: string; name_zh: string; timezone: string }[]>;
  interests: { id: string; name: string; targets: string[] }[];
  targets: { id: string; name: string }[];
}

export type SentenceCreated = Profile & { warnings: string[] };

export interface SwitchProxyInput {
  proxy: string | null;
  proxy_id?: string | null;
  proxy_connection_mode?: "direct" | "relay";
  relay_id?: string | null;
  reset_identity?: boolean;
  save_preset_name?: string | null;
}

export interface SwitchProxyResult {
  ok: boolean;
  applied_live: boolean;
  relaunched?: boolean;
  was_reset?: boolean;
  region_changed?: boolean;
  requires_restart: boolean;
  proxy_geo: {
    ip?: string | null;
    country?: string | null;
    country_code?: string | null;
    region?: string | null;
    city?: string | null;
    timezone?: string | null;
    connection_mode?: string | null;
  } | null;
  profile: Profile;
}

export type LicenseSeatState =
  | "ready"
  | "occupied_local"
  | "occupied_headless"
  | "releasing_cloud"
  | "keyless"
  | "unknown";

export interface LicenseSeatStatus {
  tier: "none" | "free" | "paid" | "invalid" | "unknown";
  plan?: string | null;
  active?: number | null;
  limit?: number | null;
  local_running: number;
  local_headless: number;
  releasing: boolean;
  can_open_now: boolean;
  state: LicenseSeatState;
  label: string;
  detail?: string | null;
}
