/**
 * "The device went quiet. Why?"
 *
 * Three independent things can stop readings arriving, and they have
 * different owners and different fixes:
 *
 *   backend   the ingest function, KV or the actor is failing
 *   SIM       the SIM is disabled or out of data
 *   network   the SIM is allowed on the network but has no data session
 *             (no coverage, radio off, router or hotspot powered down)
 *   device    connectivity is fine and the device still is not reporting
 *
 * diagnose() combines one signal per layer and names the first layer that
 * explains the silence, checking in the order that rules the most out:
 *
 *   1. Device actor  - how stale is the last authenticated reading?
 *   2. Canary        - does a signed request through the public ingest URL
 *                      succeed right now? If not, silence says nothing about
 *                      any device.
 *   3. Wireless API  - SIM status, data used vs limit, live data session.
 *
 * It is pure so that every branch is unit-tested with fabricated inputs;
 * the fleet-api function gathers the inputs and calls it.
 */
import { type FleetConfig, offlineAfterMs } from "./config";
import { type DeviceSummary } from "./device-state";
import { type SimSnapshot } from "./sim";

export type Verdict =
  | "healthy"
  | "never_seen"
  | "ingest_down"
  | "device_refused"
  | "sim_not_enabled"
  | "sim_data_exhausted"
  | "no_data_session"
  | "device_silent";

export type Layer = "none" | "backend" | "sim" | "network" | "device";

export interface CanaryResult {
  ok: boolean;
  /** false when the probe could not be sent at all (fleet-api is misconfigured): not evidence about ingest. */
  ran?: boolean;
  detail: string;
  latency_ms: number | null;
}

export interface Evidence {
  check: string;
  ok: boolean;
  detail: string;
}

export interface Diagnosis {
  verdict: Verdict;
  layer: Layer;
  /** "high" when every layer the verdict rests on was observed; "low" when a signal was unavailable. */
  confidence: "high" | "low";
  summary: string;
  evidence: Evidence[];
  warnings: string[];
  next_steps: string[];
}

export interface DiagnoseInput {
  summary: DeviceSummary;
  /** The device's registry entry: what the backend will and will not accept from it. */
  device?: { enabled: boolean; key_gen: number; kid: string; updated_ms: number };
  /** null when the device has no sim_card_id or the Wireless API call failed. */
  sim: SimSnapshot | null;
  sim_error: string | null;
  /** null when the canary was not run. */
  canary: CanaryResult | null;
  config: FleetConfig;
  now_ms: number;
}

/**
 * Whether a SIM in this status may open a data session.
 *
 * `standby` counts as allowed. Seen on a real Telnyx SIM on 2026-12-09: put in standby, it kept
 * its open session for more than four minutes, and when it next attached Telnyx set it back to
 * `enabled` unasked. Standby parks a SIM; it does not cut it off. `disabled` does.
 */
export function simMayPassData(status: string): boolean {
  return status === "enabled" || status === "standby";
}

function fmtAge(seconds: number): string {
  if (seconds < 120) return `${Math.round(seconds)}s`;
  if (seconds < 7200) return `${Math.round(seconds / 60)}m`;
  return `${(seconds / 3600).toFixed(1)}h`;
}

export function diagnose(input: DiagnoseInput): Diagnosis {
  const { summary, sim, canary, config } = input;
  const evidence: Evidence[] = [];
  const warnings: string[] = [];
  const thresholdS = offlineAfterMs(config) / 1000;
  const stale = summary.staleness_s === null || summary.staleness_s > thresholdS;

  evidence.push({
    check: "device.last_seen",
    ok: !stale,
    detail:
      summary.staleness_s === null
        ? "no authenticated reading has ever arrived"
        : `last reading ${fmtAge(summary.staleness_s)} ago; offline threshold is ${fmtAge(thresholdS)}`,
  });
  const canaryRan = canary !== null && canary.ran !== false;
  if (canary) {
    evidence.push({ check: "ingest.canary", ok: canary.ok, detail: canary.detail });
    if (!canaryRan) warnings.push(`the ingest probe could not be sent, so ingest was not checked: ${canary.detail}`);
  }
  const { device } = input;
  if (device) {
    evidence.push({
      check: "registry.device",
      ok: device.enabled,
      detail: device.enabled
        ? `enabled, key ${device.kid} generation ${device.key_gen}`
        : "disabled in the registry: ingest answers 403 to this device",
    });
  }
  const sessionKnown = sim !== null && sim.live_data_session !== "unknown";
  if (sim) {
    evidence.push({
      check: "sim.status",
      ok: simMayPassData(sim.status),
      detail:
        (sim.status_reason ? `${sim.status} (${sim.status_reason})` : sim.status) +
        (sim.status === "standby" ? "; standby does not block data: the SIM returns to enabled when it next attaches" : ""),
    });
    evidence.push({
      check: "sim.live_data_session",
      ok: sim.live_data_session === "connected",
      detail:
        (sessionKnown ? sim.live_data_session : "unknown: the Wireless API did not say whether a data session is up") +
        (sim.plmn ? ` on PLMN ${sim.plmn}` : ""),
    });
    if (sim.consumed_mb !== null) {
      const limited = sim.limit_mb !== null;
      evidence.push({
        check: "sim.data_usage",
        ok: !limited || sim.consumed_mb < (sim.limit_mb as number),
        detail: limited
          ? `${sim.consumed_mb.toFixed(2)} MB of ${(sim.limit_mb as number).toFixed(2)} MB (${sim.used_pct}%, limit from ${sim.limit_source})`
          : `${sim.consumed_mb.toFixed(2)} MB used this billing period, no data limit set`,
      });
    }
  } else {
    evidence.push({
      check: "sim.status",
      ok: false,
      detail: input.sim_error ?? "device has no sim_card_id in the registry",
    });
  }

  if (sim && sim.used_pct !== null && sim.used_pct >= config.data_warn_pct && sim.used_pct < 100) {
    warnings.push(`SIM has used ${sim.used_pct}% of its data limit`);
  }
  if (sim && sim.limit_mb === null) {
    warnings.push("no data limit on this SIM or its group: a runaway device is uncapped");
  }
  if (summary.clock.suspect) {
    warnings.push(
      `device clock is off by ${fmtAge(Math.abs(summary.clock.skew_ms ?? 0) / 1000)}; timestamps are being corrected server-side`,
    );
  }
  if (summary.gaps_open > 0) warnings.push(`${summary.gaps_open} reading(s) skipped and not yet delivered`);
  for (const a of summary.alerts_active) warnings.push(`alert active: ${a}`);

  const done = (
    verdict: Verdict,
    layer: Layer,
    text: string,
    nextSteps: string[],
    confidence: "high" | "low" = "high",
  ): Diagnosis => ({ verdict, layer, confidence, summary: text, evidence, warnings, next_steps: nextSteps });

  // Checking in is not the same as delivering. A device whose envelopes
  // authenticate but whose readings are all refused, repeated or numbered from
  // an old epoch looks alive by last_seen alone.
  const lastAccepted = summary.last_accepted_ms ?? null;
  const acceptedAgeS = lastAccepted === null ? null : (input.now_ms - lastAccepted) / 1000;
  const notStoring = !stale && (acceptedAgeS === null || acceptedAgeS > thresholdS);
  const refusal =
    summary.last_rejected && (input.now_ms - summary.last_rejected.at_ms) / 1000 <= thresholdS
      ? summary.last_rejected
      : null;

  if (!stale && notStoring) {
    const c = summary.counters;
    return done(
      "device_refused",
      "device",
      "The device is reaching ingest and authenticating, but none of what it sends is being stored." +
        (refusal ? ` Last refusal: ${refusal.reason}.` : ""),
      [
        `Counters: ${c.duplicate} duplicate, ${c.stale_epoch} from an old sequence epoch, ${c.rejected} rejected`,
        "Duplicates only: the device is resending readings it already delivered (stuck outbox or a replay)",
        "Old epoch: the device re-created its store with its clock behind; the stock agent recovers by itself on the next reply",
        "Rejected: the payload fails validation; the ingest log line for this device has the field and reason",
      ],
    );
  }

  if (!stale) {
    // Readings are arriving, yet the SIM they are supposed to travel over is not
    // passing data. The device is fine; the claim "this telemetry is cellular" is not.
    if (sim && (!simMayPassData(sim.status) || sim.live_data_session === "disconnected")) {
      const state = !simMayPassData(sim.status) ? `'${sim.status}'` : `${sim.status} with no data session`;
      warnings.push(
        `readings are arriving while the mapped SIM is ${state}: they are travelling over another network, ` +
          "the registry maps the wrong sim_card_id, or the SIM state has not caught up yet",
      );
    }
    return done("healthy", "none", "Device is reporting on schedule.", []);
  }

  // From here on nothing authenticated is arriving. Name the first layer that explains it.
  if (canary && canaryRan && !canary.ok) {
    return done(
      "ingest_down",
      "backend",
      "The ingest path is failing its own end-to-end check, so this silence says nothing about the device.",
      [
        "telnyx-edge ship status telemetry-ingest",
        "telnyx-edge logs telemetry-ingest --since 10m",
        "telnyx-edge actors logs Device --since 10m",
      ],
    );
  }

  if (sim) {
    const exhausted =
      sim.status === "data_limit_exceeded" ||
      (sim.limit_mb !== null && sim.consumed_mb !== null && sim.consumed_mb >= sim.limit_mb);
    if (exhausted) {
      return done(
        "sim_data_exhausted",
        "sim",
        "The SIM has reached its data limit. The device cannot send until the limit is raised or the billing period resets.",
        [
          "Raise data_limit on the SIM card group (PATCH /v2/sim_card_groups/{id}) or on the SIM",
          "Find out what used the data before raising it: check the reporting interval and the benchmark numbers",
        ],
      );
    }
    if (!simMayPassData(sim.status)) {
      return done(
        "sim_not_enabled",
        "sim",
        `The SIM is '${sim.status}', so it is not allowed to pass data. The device is probably fine.`,
        [
          "POST /v1/devices/{id}/sim/enable on fleet-api (or enable it in the portal)",
          "State changes are asynchronous: expect 'enabling' for a short while",
        ],
      );
    }
    if (sim.live_data_session === "disconnected") {
      return done(
        "no_data_session",
        "network",
        `The SIM is ${sim.status} but has no data session: the modem or router is off, out of coverage, or not attached with APN data00.telnyx.`,
        [
          "Check the router/hotspot has power and signal",
          "Check data roaming is on and the APN is data00.telnyx",
          "GET /v2/sim_cards/{id}/wireless_connectivity_logs for the last registration attempt",
        ],
      );
    }
  }

  // The backend itself is turning this device away: that is not the device being silent.
  if (device && !device.enabled) {
    return done(
      "device_refused",
      "backend",
      "The device is disabled in the registry, so ingest answers 403 to everything it sends. It keeps its readings and retries.",
      ["PATCH /v1/devices/{id} with {\"enabled\": true} on fleet-api to let it back in"],
    );
  }
  if (refusal) {
    return done(
      "device_refused",
      "device",
      `The device is reaching ingest, but its requests are being rejected after authentication: ${refusal.reason}.`,
      [
        "The ingest log line for this device names the field and the reason",
        "A 400 is never retried as sent: the stock agent isolates the bad reading and dead-letters it",
      ],
      "high",
    );
  }
  if (device && summary.key_gen !== null && summary.key_gen !== device.key_gen) {
    warnings.push(
      `the last request that authenticated used key generation ${summary.key_gen}; the registry now expects ` +
        `${device.key_gen}. If the device still holds the old secret, ingest is answering 401 and the device is not silent, it is locked out`,
    );
  }

  if (summary.staleness_s === null) {
    return done(
      "never_seen",
      "device",
      "This device is registered but has never delivered a reading.",
      [
        "Check the device secret matches the registry entry's kid and key_gen",
        "Look for 401/403 lines for this device in: telnyx-edge logs telemetry-ingest --since 1h",
      ],
      sim ? "high" : "low",
    );
  }

  return done(
    "device_silent",
    "device",
    !sim
      ? "SIM state could not be checked, so this may be the device or its connectivity."
      : !sessionKnown
        ? `The SIM is ${sim.status}, but the Wireless API did not report whether it has a data session, so this may be the device or its connectivity.`
        : `The SIM is ${sim.status} with a live data session${
            sim.limit_mb !== null && sim.consumed_mb !== null ? " and data to spare" : ""
          }${canaryRan ? ", and the ingest path is healthy" : ""}, so the device itself has stopped reporting.`,
    [
      "Check device power and that the agent process is running",
      "Check the agent log for send errors (401/403 mean the backend is refusing it) and its outbox depth",
    ],
    sim && sessionKnown && canaryRan ? "high" : "low",
  );
}
