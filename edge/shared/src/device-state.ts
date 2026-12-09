/**
 * Per-device state machine. Pure: no I/O, no clock, no platform imports.
 *
 * The Stateful Actor (edge/ingest/src/device-actor.ts) is a thin shell that
 * loads a DeviceState from storage, calls applyEnvelope(), and writes the
 * result back. Because an actor runs one call at a time, everything in here
 * is an ordinary read-modify-write with no locking — which is the reason this
 * state lives in an actor and not in KV.
 *
 * What "messy device behaviour" means here, and what happens to it:
 *
 *   retry / replay        seq already processed            -> duplicate, no state change
 *   out-of-order          seq below max, but in `missing`  -> late: accepted, slotted into
 *                                                             the window in seq order
 *   gap                   seq jumps ahead                  -> the skipped seqs are remembered
 *                                                             in `missing` so they can still
 *                                                             land later (gap recovery)
 *   burst after dead zone 1..100 readings per envelope     -> applied in seq order in one
 *                                                             actor turn; alert rules run per
 *                                                             reading, so an excursion that
 *                                                             began and ended inside the dead
 *                                                             zone is still recorded
 *   counter reset         envelope epoch is larger         -> seq tracking restarts, recorded
 *                                                             as an event
 *   wrong device clock    |recv - sent_ts| too large       -> timestamps are rebuilt from the
 *                                                             reading's age (sent_ts - ts),
 *                                                             which does not depend on the
 *                                                             device's idea of wall time
 */
import { type FleetConfig } from "./config";
import { type Reading } from "./protocol";

/** Readings kept per device for aggregates, alert rules and the dashboard. */
export const WINDOW_SIZE = 60;
/** Skipped seqs remembered per device while waiting for them to arrive. */
export const MAX_MISSING = 256;
/** A skipped seq this far behind max_seq is given up on and counted lost. */
export const REORDER_HORIZON = 4096;
/** Minutes of per-minute counters kept for rate calculations. */
export const RATE_MINUTES = 15;

/**
 * A reading whose seq is further ahead than any real counter gets between two
 * reports is a corrupt counter, not 4 billion lost readings. Accepting it would
 * move max_seq out of reach and turn everything the device sends afterwards
 * into "duplicate".
 */
export const MAX_SEQ_JUMP = 2 ** 32;

export type Outcome = "accepted" | "late" | "duplicate" | "stale_epoch" | "seq_jump";
export type AlertName = "over_temp" | "power_lost" | "low_battery";
export const ALERT_NAMES: readonly AlertName[] = ["over_temp", "power_lost", "low_battery"];

export interface WindowEntry extends Reading {
  /** Device timestamp after clock correction (equals ts when the clock is trusted). */
  ts_adj: number;
  /** Server receive time of the request that carried this reading. */
  recv_ms: number;
  /** recv_ms - ts_adj: how old the reading was when the backend got it. */
  lag_ms: number;
}

export interface AlertState {
  active: boolean;
  since_ms: number | null;
  since_seq: number | null;
  cleared_ms: number | null;
  raised_count: number;
}

export interface Counters {
  envelopes: number;
  /** Readings stored, including late ones. */
  accepted: number;
  /** Subset of accepted that arrived after a higher seq (gap recovery). */
  late: number;
  duplicate: number;
  stale_epoch: number;
  /** Readings refused by schema validation after the request authenticated. */
  rejected: number;
  /** Skipped seqs that never arrived. */
  lost: number;
  gap_events: number;
  epoch_resets: number;
  clock_suspect: number;
  went_offline: number;
}

export interface DeviceState {
  v: 1;
  device_id: string;
  sim_card_id: string | null;
  epoch: number;
  /** Highest seq processed in the current epoch; -1 before the first reading. */
  max_seq: number;
  /**
   * Lowest seq processed in the current epoch; -1 before the first reading.
   * Nothing below it has been seen, so a reading below it is new, not a duplicate.
   */
  base_seq: number;
  /** Sorted ascending: seqs below max_seq that have not arrived yet. */
  missing: number[];
  /** Sorted by seq ascending, at most WINDOW_SIZE entries. */
  window: WindowEntry[];
  first_seen_ms: number | null;
  /** Last authenticated, well-formed envelope, whether or not it carried anything new. */
  last_seen_ms: number | null;
  /** Last time a reading was actually stored. Trails last_seen_ms when a device is only resending. */
  last_accepted_ms: number | null;
  /** Last envelope or reading the backend refused after authenticating it, and why. */
  last_rejected: { at_ms: number; reason: string } | null;
  online: boolean;
  offline_since_ms: number | null;
  clock: { skew_ms: number | null; suspect: boolean };
  alerts: Record<AlertName, AlertState>;
  counters: Counters;
  /** [minute index, readings accepted, duplicates] for the last RATE_MINUTES minutes. */
  rate: [number, number, number][];
  /** Key id and generation of the last request that authenticated. */
  kid: string | null;
  key_gen: number | null;
}

export interface DeviceEvent {
  /** When it happened, in corrected device time where that is known. */
  at_ms: number;
  type:
    | "device_online"
    | "device_offline"
    | "alert_raised"
    | "alert_cleared"
    | "gap_detected"
    | "seq_epoch_reset"
    | "seq_rebased"
    | "clock_suspect"
    | "clock_ok";
  seq?: number;
  detail?: Record<string, string | number | boolean | null>;
}

export interface EnvelopeInput {
  epoch: number;
  sent_ts?: number;
  readings: Reading[];
  /** Server receive time, taken by the ingest function before anything else. */
  recv_ms: number;
  /** Readings in this envelope that failed validation. */
  rejected_count: number;
  /**
   * Their seqs, where the seq itself was readable. The device will never send
   * these again, so they must not be left open as gaps waiting to be filled.
   */
  rejected_seqs?: number[];
  rejected_reason?: string;
  kid: string;
  key_gen: number;
  sim_card_id: string | null;
}

export interface ReadingResult {
  seq: number;
  outcome: Outcome;
}

export interface ApplyResult {
  state: DeviceState;
  results: ReadingResult[];
  events: DeviceEvent[];
}

function newAlert(): AlertState {
  return { active: false, since_ms: null, since_seq: null, cleared_ms: null, raised_count: 0 };
}

export function initialState(deviceId: string): DeviceState {
  return {
    v: 1,
    device_id: deviceId,
    sim_card_id: null,
    epoch: 0,
    max_seq: -1,
    base_seq: -1,
    missing: [],
    window: [],
    first_seen_ms: null,
    last_seen_ms: null,
    last_accepted_ms: null,
    last_rejected: null,
    online: false,
    offline_since_ms: null,
    clock: { skew_ms: null, suspect: false },
    alerts: { over_temp: newAlert(), power_lost: newAlert(), low_battery: newAlert() },
    counters: {
      envelopes: 0,
      accepted: 0,
      late: 0,
      duplicate: 0,
      stale_epoch: 0,
      rejected: 0,
      lost: 0,
      gap_events: 0,
      epoch_resets: 0,
      clock_suspect: 0,
      went_offline: 0,
    },
    rate: [],
    kid: null,
    key_gen: null,
  };
}

/** Index of the first element >= x in a sorted array. */
function lowerBound(sorted: number[], x: number): number {
  let lo = 0;
  let hi = sorted.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if ((sorted[mid] as number) < x) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

function bumpRate(state: DeviceState, recvMs: number, accepted: number, duplicate: number): void {
  const minute = Math.floor(recvMs / 60000);
  const last = state.rate[state.rate.length - 1];
  if (last && last[0] === minute) {
    last[1] += accepted;
    last[2] += duplicate;
  } else {
    state.rate.push([minute, accepted, duplicate]);
  }
  while (state.rate.length > 0 && (state.rate[0] as [number, number, number])[0] <= minute - RATE_MINUTES) {
    state.rate.shift();
  }
}

function insertIntoWindow(state: DeviceState, entry: WindowEntry): void {
  const w = state.window;
  const first = w[0];
  if (w.length >= WINDOW_SIZE && first && entry.seq < first.seq) return; // older than the window
  let i = w.length;
  while (i > 0 && (w[i - 1] as WindowEntry).seq > entry.seq) i--;
  w.splice(i, 0, entry);
  if (w.length > WINDOW_SIZE) w.shift();
}

function setAlert(
  state: DeviceState,
  name: AlertName,
  active: boolean,
  entry: WindowEntry,
  events: DeviceEvent[],
  detail: Record<string, string | number | boolean | null>,
): void {
  const a = state.alerts[name];
  if (a.active === active) return;
  a.active = active;
  if (active) {
    a.since_ms = entry.ts_adj;
    a.since_seq = entry.seq;
    a.cleared_ms = null;
    a.raised_count += 1;
  } else {
    a.cleared_ms = entry.ts_adj;
  }
  events.push({
    at_ms: entry.ts_adj,
    type: active ? "alert_raised" : "alert_cleared",
    seq: entry.seq,
    detail: { alert: name, reported_ms: entry.recv_ms, ...detail },
  });
}

/**
 * Re-evaluate alert rules against the tail of the window (highest seqs).
 *
 * Rules look at the window in seq order, not arrival order, so a late reading
 * that slots in behind the tail changes nothing, and a late reading that
 * lands inside the tail is judged where it belongs in the sequence.
 */
function evaluateAlerts(state: DeviceState, cfg: FleetConfig, events: DeviceEvent[]): void {
  const w = state.window;
  const latest = w[w.length - 1];
  if (!latest) return;

  if (w.length >= cfg.consecutive) {
    const tail = w.slice(-cfg.consecutive);
    if (tail.every((e) => e.temp_c > cfg.temp_high_c)) {
      setAlert(state, "over_temp", true, latest, events, {
        temp_c: latest.temp_c,
        threshold_c: cfg.temp_high_c,
        consecutive: cfg.consecutive,
      });
    } else if (tail.every((e) => e.temp_c <= cfg.temp_clear_c)) {
      setAlert(state, "over_temp", false, latest, events, {
        temp_c: latest.temp_c,
        threshold_c: cfg.temp_clear_c,
      });
    }
  }

  if (w.length >= cfg.power_lost_consecutive) {
    const tail = w.slice(-cfg.power_lost_consecutive);
    const allHaveMains = tail.every((e) => e.on_mains !== undefined);
    if (allHaveMains) {
      if (tail.every((e) => !e.on_mains)) {
        setAlert(state, "power_lost", true, latest, events, {
          battery_pct: latest.battery_pct ?? null,
        });
      } else if (tail.every((e) => e.on_mains)) {
        setAlert(state, "power_lost", false, latest, events, {
          battery_pct: latest.battery_pct ?? null,
        });
      }
    }
  }

  if (latest.battery_pct !== undefined) {
    if (latest.battery_pct < cfg.battery_low_pct) {
      setAlert(state, "low_battery", true, latest, events, {
        battery_pct: latest.battery_pct,
        threshold_pct: cfg.battery_low_pct,
      });
    } else if (latest.battery_pct >= cfg.battery_low_pct + 5) {
      setAlert(state, "low_battery", false, latest, events, {
        battery_pct: latest.battery_pct,
      });
    }
  }
}

/** Give up on skipped seqs that are too old or too numerous to keep waiting for. */
function pruneMissing(state: DeviceState): void {
  const horizon = state.max_seq - REORDER_HORIZON;
  let drop = 0;
  while (drop < state.missing.length && (state.missing[drop] as number) < horizon) drop++;
  drop = Math.max(drop, state.missing.length - MAX_MISSING);
  if (drop > 0) {
    state.missing.splice(0, drop);
    state.counters.lost += drop;
  }
}

/**
 * Apply one authenticated envelope. Mutates and returns `state` (the caller
 * owns the object; the actor persists it only if the whole turn succeeds).
 */
export function applyEnvelope(
  state: DeviceState,
  input: EnvelopeInput,
  cfg: FleetConfig,
): ApplyResult {
  const events: DeviceEvent[] = [];
  const results: ReadingResult[] = [];
  const recv = input.recv_ms;
  const c = state.counters;

  c.envelopes += 1;
  c.rejected += input.rejected_count;
  if (input.rejected_count > 0) {
    state.last_rejected = { at_ms: recv, reason: input.rejected_reason ?? "reading failed validation" };
  }
  if (state.first_seen_ms === null) state.first_seen_ms = recv;
  if (!state.online) {
    events.push({
      at_ms: recv,
      type: "device_online",
      detail: {
        offline_s:
          state.offline_since_ms === null ? null : Math.round((recv - state.offline_since_ms) / 1000),
      },
    });
    state.online = true;
    state.offline_since_ms = null;
  }
  state.last_seen_ms = recv;
  state.kid = input.kid;
  state.key_gen = input.key_gen;
  state.sim_card_id = input.sim_card_id;

  // --- sequence epoch -------------------------------------------------------
  if (input.epoch < state.epoch) {
    for (const r of input.readings) results.push({ seq: r.seq, outcome: "stale_epoch" });
    c.stale_epoch += input.readings.length;
    return { state, results, events };
  }
  if (input.epoch > state.epoch) {
    const hadHistory = state.max_seq >= 0;
    if (hadHistory) {
      c.epoch_resets += 1;
      c.lost += state.missing.length;
      events.push({
        at_ms: recv,
        type: "seq_epoch_reset",
        detail: { from_epoch: state.epoch, to_epoch: input.epoch, last_seq: state.max_seq },
      });
    }
    state.epoch = input.epoch;
    state.max_seq = -1;
    state.base_seq = -1;
    state.missing = [];
    state.window = [];
  }

  // --- clock ----------------------------------------------------------------
  const maxSkewMs = cfg.max_clock_skew_s * 1000;
  let suspect = false;
  if (input.sent_ts !== undefined) {
    const skew = recv - input.sent_ts;
    state.clock.skew_ms = skew;
    suspect = Math.abs(skew) > maxSkewMs;
    if (suspect) c.clock_suspect += 1;
    if (suspect !== state.clock.suspect) {
      events.push({
        at_ms: recv,
        type: suspect ? "clock_suspect" : "clock_ok",
        detail: { skew_ms: skew, max_skew_ms: maxSkewMs },
      });
    }
    state.clock.suspect = suspect;
  }

  // --- readings, in seq order -----------------------------------------------
  // Readings the function refused are walked through the same sequence logic
  // (so they close their gap instead of being reported missing and then lost)
  // but are never stored.
  const refused = new Set(input.rejected_seqs ?? []);
  for (const r of input.readings) refused.delete(r.seq);
  const ordered: (Reading | { seq: number; refused: true })[] = [
    ...input.readings,
    ...[...refused].map((seq) => ({ seq, refused: true as const })),
  ].sort((a, b) => a.seq - b.seq);
  const baseSeq = () => state.base_seq ?? 0; // documents written before base_seq existed

  for (const r of ordered) {
    const isRefused = "refused" in r;
    // A refused reading never sets the baseline: its seq is the least trustworthy thing about it.
    if (isRefused && state.max_seq < 0) continue;
    let outcome: Outcome;
    if (r.seq > state.max_seq) {
      if (state.max_seq >= 0 && r.seq - state.max_seq > MAX_SEQ_JUMP) {
        if (!isRefused) {
          results.push({ seq: r.seq, outcome: "seq_jump" });
          c.rejected += 1;
          state.last_rejected = { at_ms: recv, reason: `seq ${r.seq} is implausibly far ahead of ${state.max_seq}` };
        }
        continue;
      }
      // max_seq === -1 means first contact in this epoch: whatever seq arrives
      // first is the baseline, not evidence that 0..seq-1 went missing.
      if (state.max_seq >= 0 && r.seq > state.max_seq + 1) {
        const from = state.max_seq + 1;
        const to = r.seq - 1;
        const size = to - from + 1;
        const keepFrom = Math.max(from, to - MAX_MISSING + 1);
        c.lost += keepFrom - from;
        for (let s = keepFrom; s <= to; s++) state.missing.push(s);
        c.gap_events += 1;
        events.push({ at_ms: recv, type: "gap_detected", seq: r.seq, detail: { from, to, size } });
      }
      if (state.max_seq < 0) state.base_seq = r.seq;
      state.max_seq = r.seq;
      outcome = "accepted";
    } else if (!isRefused && baseSeq() - r.seq > MAX_SEQ_JUMP) {
      // The mirror image of the jump guard: what is on record is implausibly
      // far above a reading that just authenticated. The record is the
      // corrupt side (its baseline was set by one bad seq), so start over
      // from this reading rather than call everything after it a duplicate.
      events.push({
        at_ms: recv,
        type: "seq_rebased",
        seq: r.seq,
        detail: { from_max_seq: state.max_seq, reason: "sequence on record was implausibly far ahead" },
      });
      state.missing = [];
      state.base_seq = r.seq;
      state.max_seq = r.seq;
      outcome = "accepted";
    } else if (r.seq < baseSeq()) {
      // Below everything seen in this epoch, so it cannot be a repeat: the
      // epoch's first requests arrived out of order. Track what lies between.
      const to = baseSeq() - 1;
      const keepFrom = Math.max(r.seq + 1, to - MAX_MISSING + 1);
      const between: number[] = [];
      for (let s = keepFrom; s <= to; s++) between.push(s);
      c.lost += keepFrom - (r.seq + 1);
      state.missing.unshift(...between);
      state.base_seq = r.seq;
      outcome = "late";
    } else {
      const i = lowerBound(state.missing, r.seq);
      if (state.missing[i] === r.seq) {
        state.missing.splice(i, 1);
        outcome = "late";
      } else {
        outcome = "duplicate";
      }
    }
    if (isRefused) continue;
    results.push({ seq: r.seq, outcome });

    if (outcome === "duplicate") {
      c.duplicate += 1;
      bumpRate(state, recv, 0, 1);
      continue;
    }
    state.last_accepted_ms = recv;

    let tsAdj: number;
    if (suspect && input.sent_ts !== undefined) {
      // Rebuild wall time from the reading's age, which the device measures
      // against its own clock and is therefore right even when that clock is not.
      tsAdj = recv - Math.max(0, input.sent_ts - r.ts);
    } else if (r.ts > recv + maxSkewMs) {
      tsAdj = recv; // a timestamp from the future, with no sent_ts to correct it
    } else {
      tsAdj = Math.min(r.ts, recv);
    }
    const entry: WindowEntry = { ...r, ts_adj: tsAdj, recv_ms: recv, lag_ms: Math.max(0, recv - tsAdj) };

    c.accepted += 1;
    if (outcome === "late") c.late += 1;
    bumpRate(state, recv, 1, 0);
    insertIntoWindow(state, entry);
    if (cfg.flags.alerts) evaluateAlerts(state, cfg, events);
  }

  pruneMissing(state);
  return { state, results, events };
}

/** Called by the watchdog alarm. Returns true if the device was just marked offline. */
export function markOffline(state: DeviceState, nowMs: number, events: DeviceEvent[]): boolean {
  if (!state.online) return false;
  state.online = false;
  state.offline_since_ms = state.last_seen_ms ?? nowMs;
  state.counters.went_offline += 1;
  events.push({
    at_ms: nowMs,
    type: "device_offline",
    detail: {
      last_seen_ms: state.last_seen_ms,
      silent_s: state.last_seen_ms === null ? null : Math.round((nowMs - state.last_seen_ms) / 1000),
    },
  });
  return true;
}

// ---------------------------------------------------------------------------
// Read-side summary
// ---------------------------------------------------------------------------

export function percentile(sortedAsc: number[], p: number): number | null {
  if (sortedAsc.length === 0) return null;
  // Nearest-rank: the smallest value with at least p% of samples at or below it.
  const rank = Math.max(1, Math.ceil((p / 100) * sortedAsc.length));
  return sortedAsc[Math.min(rank, sortedAsc.length) - 1] as number;
}

export interface DeviceSummary {
  device_id: string;
  sim_card_id: string | null;
  online: boolean;
  /** Seconds since the last authenticated request; null if never seen. */
  staleness_s: number | null;
  last_seen_ms: number | null;
  /** Last time a reading was stored; null if none ever was. */
  last_accepted_ms: number | null;
  /** Last refusal after authentication (bad payload, implausible seq), and why. */
  last_rejected: { at_ms: number; reason: string } | null;
  first_seen_ms: number | null;
  offline_since_ms: number | null;
  epoch: number;
  max_seq: number;
  gaps_open: number;
  latest: WindowEntry | null;
  window: {
    count: number;
    temp_min_c: number | null;
    temp_max_c: number | null;
    temp_avg_c: number | null;
    lag_p50_ms: number | null;
    lag_p95_ms: number | null;
    lag_max_ms: number | null;
  };
  rate: {
    /** Readings accepted in the last complete minute. */
    readings_last_min: number;
    /** Average over the complete minutes on record (up to RATE_MINUTES - 1). */
    readings_per_min_avg: number | null;
    duplicate_rate_recent: number | null;
  };
  /** duplicate / (accepted + duplicate), lifetime. */
  duplicate_rate: number | null;
  /** accepted / (accepted + lost + gaps_open), lifetime. */
  delivery_rate: number | null;
  alerts: Record<AlertName, AlertState>;
  alerts_active: AlertName[];
  clock: { skew_ms: number | null; suspect: boolean };
  counters: Counters;
  kid: string | null;
  key_gen: number | null;
}

export function summarize(state: DeviceState, nowMs: number): DeviceSummary {
  const w = state.window;
  const temps = w.map((e) => e.temp_c);
  const lags = w.map((e) => e.lag_ms).sort((a, b) => a - b);
  const c = state.counters;

  // Buckets are only pruned when a reading arrives, so a silent device still
  // holds its last busy minutes. Judge "recent" against the clock, not the list.
  const nowMinute = Math.floor(nowMs / 60000);
  const recent = state.rate.filter((b) => b[0] > nowMinute - RATE_MINUTES);
  const complete = recent.filter((b) => b[0] < nowMinute);
  const lastMin = recent.find((b) => b[0] === nowMinute - 1);
  let readingsAvg: number | null = null;
  if (complete.length > 0) {
    const oldest = (complete[0] as [number, number, number])[0];
    const minutes = Math.max(1, nowMinute - oldest);
    readingsAvg = complete.reduce((s, b) => s + b[1], 0) / Math.min(minutes, RATE_MINUTES);
  } else if (state.rate.length > 0 && recent.length === 0) {
    readingsAvg = 0;
  }
  const recentAccepted = recent.reduce((s, b) => s + b[1], 0);
  const recentDup = recent.reduce((s, b) => s + b[2], 0);

  const round = (x: number, d = 2) => Math.round(x * 10 ** d) / 10 ** d;
  const deliveredDenominator = c.accepted + c.lost + state.missing.length;
  // Copy, do not alias: the summary and `window` reach the caller in one
  // document, and the platform's actor codec refuses a repeated reference
  // ("cannot encode circular reference") where JSON would not.
  const latestEntry = w[w.length - 1];

  return {
    device_id: state.device_id,
    sim_card_id: state.sim_card_id,
    online: state.online,
    staleness_s: state.last_seen_ms === null ? null : round((nowMs - state.last_seen_ms) / 1000, 1),
    last_seen_ms: state.last_seen_ms,
    // Documents written before this field existed: the newest stored reading is the best evidence.
    last_accepted_ms: state.last_accepted_ms ?? w[w.length - 1]?.recv_ms ?? null,
    last_rejected: state.last_rejected ?? null,
    first_seen_ms: state.first_seen_ms,
    offline_since_ms: state.offline_since_ms,
    epoch: state.epoch,
    max_seq: state.max_seq,
    gaps_open: state.missing.length,
    latest: latestEntry ? { ...latestEntry } : null,
    window: {
      count: w.length,
      temp_min_c: temps.length ? Math.min(...temps) : null,
      temp_max_c: temps.length ? Math.max(...temps) : null,
      temp_avg_c: temps.length ? round(temps.reduce((s, t) => s + t, 0) / temps.length) : null,
      lag_p50_ms: percentile(lags, 50),
      lag_p95_ms: percentile(lags, 95),
      lag_max_ms: lags.length ? (lags[lags.length - 1] as number) : null,
    },
    rate: {
      readings_last_min: lastMin ? lastMin[1] : 0,
      readings_per_min_avg: readingsAvg === null ? null : round(readingsAvg),
      duplicate_rate_recent:
        recentAccepted + recentDup > 0 ? round(recentDup / (recentAccepted + recentDup), 4) : null,
    },
    duplicate_rate:
      c.accepted + c.duplicate > 0 ? round(c.duplicate / (c.accepted + c.duplicate), 4) : null,
    delivery_rate: deliveredDenominator > 0 ? round(c.accepted / deliveredDenominator, 4) : null,
    alerts: state.alerts,
    alerts_active: ALERT_NAMES.filter((n) => state.alerts[n].active),
    clock: state.clock,
    counters: c,
    kid: state.kid,
    key_gen: state.key_gen,
  };
}
