/**
 * Runtime configuration, stored as JSON in KV under `config/fleet`.
 *
 * Changing it takes effect within CONFIG_CACHE_TTL_MS on every container,
 * with no deploy. A typo in KV must never take ingest down, so parsing is
 * field-by-field: anything missing or invalid falls back to its default and
 * is reported in `problems` (which the ingest function logs).
 */

export interface FleetConfig {
  /** over_temp raises after `consecutive` readings above this (°C). */
  temp_high_c: number;
  /** over_temp clears after `consecutive` readings at or below this (°C). */
  temp_clear_c: number;
  /** How many consecutive readings a temperature transition needs. */
  consecutive: number;
  /** power_lost raises after this many consecutive on_mains=false readings. */
  power_lost_consecutive: number;
  /** low_battery raises below this, clears at +5 (hysteresis). */
  battery_low_pct: number;
  /** Nominal seconds between reports; the watchdog and staleness use it. */
  expected_interval_s: number;
  /** The watchdog marks a device offline after this many missed reports. */
  offline_after_missed: number;
  /** Device clocks further than this from server time are not trusted. */
  max_clock_skew_s: number;
  /** Warn when a SIM has used this share of its data limit. */
  data_warn_pct: number;
  flags: {
    /** Arm the per-device silent-device alarm. */
    watchdog: boolean;
    /** Deliver queued downlink commands in ingest responses. */
    downlink: boolean;
    /** Evaluate alert rules at all (kill switch for a noisy fleet). */
    alerts: boolean;
  };
}

export const DEFAULT_CONFIG: FleetConfig = Object.freeze({
  temp_high_c: 35,
  temp_clear_c: 33,
  consecutive: 3,
  power_lost_consecutive: 1,
  battery_low_pct: 20,
  expected_interval_s: 10,
  offline_after_missed: 3,
  max_clock_skew_s: 300,
  data_warn_pct: 80,
  flags: Object.freeze({ watchdog: true, downlink: true, alerts: true }),
}) as FleetConfig;

export const CONFIG_KEY = "config/fleet";

const NUMERIC_BOUNDS: Record<
  Exclude<keyof FleetConfig, "flags">,
  { min: number; max: number; integer: boolean }
> = {
  temp_high_c: { min: -90, max: 200, integer: false },
  temp_clear_c: { min: -90, max: 200, integer: false },
  consecutive: { min: 1, max: 20, integer: true },
  power_lost_consecutive: { min: 1, max: 20, integer: true },
  battery_low_pct: { min: 0, max: 95, integer: false },
  expected_interval_s: { min: 1, max: 86400, integer: false },
  offline_after_missed: { min: 1, max: 100, integer: true },
  max_clock_skew_s: { min: 1, max: 86400, integer: false },
  data_warn_pct: { min: 1, max: 100, integer: false },
};

export function parseConfig(raw: string | null | undefined): {
  config: FleetConfig;
  problems: string[];
} {
  const config: FleetConfig = { ...DEFAULT_CONFIG, flags: { ...DEFAULT_CONFIG.flags } };
  const problems: string[] = [];
  if (raw === null || raw === undefined || raw === "") return { config, problems };

  let obj: unknown;
  try {
    obj = JSON.parse(raw);
  } catch {
    return { config, problems: ["config is not valid JSON; using defaults"] };
  }
  if (typeof obj !== "object" || obj === null || Array.isArray(obj)) {
    return { config, problems: ["config must be a JSON object; using defaults"] };
  }
  const o = obj as Record<string, unknown>;

  for (const [key, bounds] of Object.entries(NUMERIC_BOUNDS) as [
    Exclude<keyof FleetConfig, "flags">,
    { min: number; max: number; integer: boolean },
  ][]) {
    const v = o[key];
    if (v === undefined) continue;
    const valid =
      typeof v === "number" &&
      Number.isFinite(v) &&
      v >= bounds.min &&
      v <= bounds.max &&
      (!bounds.integer || Number.isInteger(v));
    if (valid) config[key] = v as number;
    else problems.push(`${key}: invalid value, using default ${DEFAULT_CONFIG[key]}`);
  }

  if (o.flags !== undefined) {
    if (typeof o.flags !== "object" || o.flags === null || Array.isArray(o.flags)) {
      problems.push("flags: must be an object, using defaults");
    } else {
      const f = o.flags as Record<string, unknown>;
      for (const key of Object.keys(DEFAULT_CONFIG.flags) as (keyof FleetConfig["flags"])[]) {
        if (f[key] === undefined) continue;
        if (typeof f[key] === "boolean") config.flags[key] = f[key] as boolean;
        else problems.push(`flags.${key}: must be boolean, using default`);
      }
    }
  }

  if (config.temp_clear_c > config.temp_high_c) {
    problems.push("temp_clear_c is above temp_high_c; clamping it to temp_high_c");
    config.temp_clear_c = config.temp_high_c;
  }
  return { config, problems };
}

/** How long without a report before the watchdog calls a device offline. */
export function offlineAfterMs(cfg: FleetConfig): number {
  // The grace term covers a single slow request on a marginal link.
  const graceMs = 5000;
  return Math.round(cfg.expected_interval_s * 1000 * cfg.offline_after_missed) + graceMs;
}
