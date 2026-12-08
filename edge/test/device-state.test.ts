import { describe, expect, it } from "vitest";
import { DEFAULT_CONFIG, type FleetConfig } from "../shared/src/config";
import {
  type DeviceEvent,
  type DeviceState,
  type EnvelopeInput,
  MAX_MISSING,
  REORDER_HORIZON,
  WINDOW_SIZE,
  applyEnvelope,
  initialState,
  markOffline,
  percentile,
  summarize,
} from "../shared/src/device-state";
import { type Reading } from "../shared/src/protocol";
import { T0, reading } from "./helpers";

const cfg: FleetConfig = { ...DEFAULT_CONFIG, temp_high_c: 8, temp_clear_c: 6, consecutive: 3 };

function apply(
  state: DeviceState,
  readings: Reading[],
  over: Partial<EnvelopeInput> = {},
  config: FleetConfig = cfg,
) {
  const recv = over.recv_ms ?? T0;
  return applyEnvelope(
    state,
    {
      epoch: 0,
      sent_ts: recv,
      readings,
      recv_ms: recv,
      rejected_count: 0,
      kid: "k1",
      key_gen: 1,
      sim_card_id: null,
      ...over,
    },
    config,
  );
}

const outcomes = (r: { results: { seq: number; outcome: string }[] }) =>
  Object.fromEntries(r.results.map((x) => [x.seq, x.outcome]));

/** Alert transitions only (first contact also emits device_online). */
const alertEvents = (r: { events: DeviceEvent[] }) => r.events.filter((e) => e.type.startsWith("alert_"));

describe("dedupe and ordering", () => {
  it("accepts in-order readings and rejects a replay", () => {
    const s = initialState("d1");
    expect(outcomes(apply(s, [reading(0, T0)]))).toEqual({ 0: "accepted" });
    expect(outcomes(apply(s, [reading(1, T0)]))).toEqual({ 1: "accepted" });
    expect(outcomes(apply(s, [reading(1, T0)]))).toEqual({ 1: "duplicate" });
    expect(outcomes(apply(s, [reading(0, T0)]))).toEqual({ 0: "duplicate" });
    expect(s.counters).toMatchObject({ accepted: 2, duplicate: 2, late: 0, envelopes: 4 });
    expect(s.window.map((e) => e.seq)).toEqual([0, 1]);
  });

  it("treats the first seq it ever sees as the baseline, not as a gap", () => {
    const s = initialState("d1");
    apply(s, [reading(500, T0)]);
    expect(s.missing).toEqual([]);
    expect(s.counters.gap_events).toBe(0);
    expect(s.max_seq).toBe(500);
  });

  it("accepts a late reading that fills a gap (the case `seq <= lastSeq` gets wrong)", () => {
    const s = initialState("d1");
    apply(s, [reading(8, T0)]);
    const jump = apply(s, [reading(10, T0 + 20_000)]);
    expect(outcomes(jump)).toEqual({ 10: "accepted" });
    expect(s.missing).toEqual([9]);
    expect(jump.events.map((e) => e.type)).toEqual(["gap_detected"]);

    const late = apply(s, [reading(9, T0 + 10_000)], { recv_ms: T0 + 30_000 });
    expect(outcomes(late)).toEqual({ 9: "late" });
    expect(s.missing).toEqual([]);
    expect(s.counters).toMatchObject({ accepted: 3, late: 1, duplicate: 0 });
    // Stored in seq order, and "latest" is still the highest seq, not the last to arrive.
    expect(s.window.map((e) => e.seq)).toEqual([8, 9, 10]);
    expect(summarize(s, T0 + 30_000).latest?.seq).toBe(10);

    // Delivering 9 again is now a plain duplicate.
    expect(outcomes(apply(s, [reading(9, T0 + 10_000)]))).toEqual({ 9: "duplicate" });
  });

  it("sorts a batch before applying it, so shuffled delivery creates no false gaps", () => {
    const s = initialState("d1");
    apply(s, [reading(0, T0)]);
    const r = apply(s, [reading(3, T0), reading(1, T0), reading(2, T0)]);
    expect(outcomes(r)).toEqual({ 1: "accepted", 2: "accepted", 3: "accepted" });
    expect(s.counters.gap_events).toBe(0);
    expect(s.counters.late).toBe(0);
  });

  it("handles a burst after a dead zone: backlog in batches, then duplicates of the retried batch", () => {
    const s = initialState("d1");
    apply(s, [reading(0, T0)]);
    const backlog = Array.from({ length: 120 }, (_, i) => reading(i + 1, T0 + (i + 1) * 10_000));
    const recv = T0 + 121 * 10_000;
    const first = apply(s, backlog.slice(0, 100), { recv_ms: recv, sent_ts: recv });
    expect(first.results.every((r) => r.outcome === "accepted")).toBe(true);
    // The response to that batch was lost, so the device sends it again.
    const retry = apply(s, backlog.slice(0, 100), { recv_ms: recv + 500, sent_ts: recv + 500 });
    expect(retry.results.every((r) => r.outcome === "duplicate")).toBe(true);
    apply(s, backlog.slice(100), { recv_ms: recv + 900, sent_ts: recv + 900 });

    expect(s.counters).toMatchObject({ accepted: 121, duplicate: 100, lost: 0 });
    expect(s.max_seq).toBe(120);
    expect(s.window).toHaveLength(WINDOW_SIZE);
    expect(s.window[0]?.seq).toBe(61);
    // The oldest reading in the window waited in the outbox; lag says how long.
    expect(s.window[0]?.lag_ms).toBe(recv - (T0 + 61 * 10_000));
  });

  it("bounds what it remembers about a huge gap and counts the rest as lost", () => {
    const s = initialState("d1");
    apply(s, [reading(0, T0)]);
    apply(s, [reading(10_000, T0)]);
    expect(s.missing).toHaveLength(MAX_MISSING);
    expect(s.missing[0]).toBe(10_000 - MAX_MISSING);
    expect(s.counters.lost).toBe(9_999 - MAX_MISSING);
    // A seq that was given up on can no longer be told from a replay.
    expect(outcomes(apply(s, [reading(5, T0)]))).toEqual({ 5: "duplicate" });
    // One still inside the remembered range is recovered.
    expect(outcomes(apply(s, [reading(9_999, T0)]))).toEqual({ 9999: "late" });
  });

  it("gives up on a skipped seq once it falls behind the reorder horizon", () => {
    const s = initialState("d1");
    apply(s, [reading(0, T0)]);
    apply(s, [reading(2, T0)]);
    expect(s.missing).toEqual([1]);
    apply(s, [reading(2 + REORDER_HORIZON + 2, T0)]);
    expect(s.missing.includes(1)).toBe(false);
    expect(s.counters.lost).toBeGreaterThanOrEqual(1);
  });
});

describe("sequence epochs", () => {
  it("restarts seq tracking when the device starts a new epoch", () => {
    const s = initialState("d1");
    apply(s, [reading(40, T0), reading(42, T0)], { epoch: 100 });
    expect(s.counters.epoch_resets).toBe(0); // first contact is not a reset
    expect(s.missing).toEqual([41]);

    const r = apply(s, [reading(0, T0)], { epoch: 200 });
    expect(outcomes(r)).toEqual({ 0: "accepted" });
    expect(r.events.map((e) => e.type)).toContain("seq_epoch_reset");
    expect(s).toMatchObject({ epoch: 200, max_seq: 0, missing: [] });
    expect(s.counters).toMatchObject({ epoch_resets: 1, lost: 1 });
    expect(s.window.map((e) => e.seq)).toEqual([0]);
  });

  it("refuses readings from an older epoch", () => {
    const s = initialState("d1");
    apply(s, [reading(0, T0)], { epoch: 200 });
    const r = apply(s, [reading(99, T0)], { epoch: 100 });
    expect(outcomes(r)).toEqual({ 99: "stale_epoch" });
    expect(s.max_seq).toBe(0);
    expect(s.counters.stale_epoch).toBe(1);
  });
});

describe("clock skew", () => {
  it("trusts a device clock that agrees with the server", () => {
    const s = initialState("d1");
    apply(s, [reading(0, T0 - 400)], { recv_ms: T0 + 250, sent_ts: T0 });
    expect(s.clock).toEqual({ skew_ms: 250, suspect: false });
    expect(s.window[0]).toMatchObject({ ts_adj: T0 - 400, lag_ms: 650 });
  });

  it("rebuilds timestamps from reading age when the device clock is wrong", () => {
    const s = initialState("d1");
    const wrong = 946_684_800_000; // device thinks it is 2000-01-01
    // Sampled 30 s before sending, by the device's own clock.
    const r = apply(s, [reading(0, wrong - 30_000)], { recv_ms: T0, sent_ts: wrong });
    expect(s.clock.suspect).toBe(true);
    expect(r.events.map((e) => e.type)).toContain("clock_suspect");
    expect(s.window[0]).toMatchObject({ ts: wrong - 30_000, ts_adj: T0 - 30_000, lag_ms: 30_000 });
    expect(s.counters.clock_suspect).toBe(1);

    const fixed = apply(s, [reading(1, T0 + 10_000)], { recv_ms: T0 + 10_100, sent_ts: T0 + 10_000 });
    expect(fixed.events.map((e) => e.type)).toContain("clock_ok");
    expect(s.clock.suspect).toBe(false);
  });

  it("does not mistake a legitimately old backlog for a bad clock", () => {
    const s = initialState("d1");
    // Reading is two hours old, but sent_ts agrees with the server: store-and-forward.
    apply(s, [reading(0, T0 - 7_200_000)], { recv_ms: T0 + 300, sent_ts: T0 });
    expect(s.clock.suspect).toBe(false);
    expect(s.window[0]).toMatchObject({ ts_adj: T0 - 7_200_000, lag_ms: 7_200_300 });
  });

  it("clamps a future timestamp when there is no sent_ts to correct it with", () => {
    const s = initialState("d1");
    applyEnvelope(
      s,
      {
        epoch: 0,
        readings: [reading(0, T0 + 86_400_000)],
        recv_ms: T0,
        rejected_count: 0,
        kid: "k1",
        key_gen: 1,
        sim_card_id: null,
      },
      cfg,
    );
    expect(s.window[0]).toMatchObject({ ts_adj: T0, lag_ms: 0 });
  });
});

describe("alerts", () => {
  const temps = (s: DeviceState, startSeq: number, values: number[], over: Partial<EnvelopeInput> = {}) =>
    apply(
      s,
      values.map((t, i) => reading(startSeq + i, T0 + (startSeq + i) * 10_000, { temp_c: t })),
      over,
    );

  it("raises over_temp only after N consecutive high readings", () => {
    const s = initialState("d1");
    expect(alertEvents(temps(s, 0, [5, 9, 9]))).toEqual([]);
    expect(s.alerts.over_temp.active).toBe(false);
    const third = temps(s, 3, [9]);
    expect(third.events).toHaveLength(1);
    expect(third.events[0]).toMatchObject({ type: "alert_raised", seq: 3, detail: { alert: "over_temp" } });
    expect(s.alerts.over_temp).toMatchObject({ active: true, since_seq: 3, raised_count: 1 });
  });

  it("does not raise when a normal reading interrupts the run", () => {
    const s = initialState("d1");
    temps(s, 0, [9, 9, 5, 9, 9]);
    expect(s.alerts.over_temp.active).toBe(false);
  });

  it("holds the alert between the thresholds and clears after N readings at or below clear", () => {
    const s = initialState("d1");
    temps(s, 0, [9, 9, 9]);
    temps(s, 3, [7, 7, 7]); // below high (8) but above clear (6): hysteresis holds
    expect(s.alerts.over_temp.active).toBe(true);
    const cleared = temps(s, 6, [6, 5, 5]);
    expect(cleared.events.map((e) => e.type)).toEqual(["alert_cleared"]);
    expect(s.alerts.over_temp).toMatchObject({ active: false, raised_count: 1 });
  });

  it("records an excursion that started and ended inside one backlog batch", () => {
    const s = initialState("d1");
    // 12 readings buffered through a dead zone: warm in the middle, cold again by the end.
    const batch = temps(s, 0, [4, 4, 9, 9, 9, 9, 9, 4, 4, 4, 4, 4], { recv_ms: T0 + 600_000, sent_ts: T0 + 600_000 });
    expect(alertEvents(batch).map((e) => e.type)).toEqual(["alert_raised", "alert_cleared"]);
    // Stamped with when it happened on the device, not when the batch arrived.
    expect(alertEvents(batch)[0]?.at_ms).toBe(T0 + 4 * 10_000);
    expect(alertEvents(batch)[0]?.detail?.reported_ms).toBe(T0 + 600_000);
    expect(s.alerts.over_temp).toMatchObject({ active: false, raised_count: 1 });
  });

  it("ignores a late reading that lands behind the tail", () => {
    const s = initialState("d1");
    temps(s, 0, [4]);
    temps(s, 2, [9, 9, 9]); // seq 1 skipped
    expect(s.alerts.over_temp.active).toBe(true);
    const late = temps(s, 1, [4]);
    expect(outcomes(late)).toEqual({ 1: "late" });
    expect(late.events).toEqual([]);
    expect(s.alerts.over_temp.active).toBe(true);
  });

  it("raises power_lost on the first battery reading and clears when mains returns", () => {
    const s = initialState("d1");
    apply(s, [reading(0, T0, { temp_c: 5 })]);
    const lost = apply(s, [reading(1, T0, { temp_c: 5, on_mains: false, battery_pct: 87 })]);
    expect(lost.events).toHaveLength(1);
    expect(lost.events[0]).toMatchObject({ type: "alert_raised", detail: { alert: "power_lost", battery_pct: 87 } });
    const back = apply(s, [reading(2, T0, { temp_c: 5, on_mains: true })]);
    expect(back.events).toHaveLength(1);
    expect(back.events[0]).toMatchObject({ type: "alert_cleared", detail: { alert: "power_lost" } });
  });

  it("applies hysteresis to low_battery and skips devices with no battery", () => {
    const s = initialState("d1");
    apply(s, [reading(0, T0)]);
    expect(s.alerts.low_battery.active).toBe(false);
    apply(s, [reading(1, T0, { battery_pct: 19 })]);
    expect(s.alerts.low_battery.active).toBe(true);
    apply(s, [reading(2, T0, { battery_pct: 22 })]);
    expect(s.alerts.low_battery.active).toBe(true);
    apply(s, [reading(3, T0, { battery_pct: 25 })]);
    expect(s.alerts.low_battery.active).toBe(false);
  });

  it("evaluates nothing when the alerts flag is off", () => {
    const s = initialState("d1");
    const off = { ...cfg, flags: { ...cfg.flags, alerts: false } };
    apply(s, [9, 9, 9, 9].map((t, i) => reading(i, T0, { temp_c: t, on_mains: false })), {}, off);
    expect(summarize(s, T0).alerts_active).toEqual([]);
  });

  it("never raises power_lost for a device that never sends on_mains", () => {
    const s = initialState("d1");
    // Built by hand, not by reading(): the helper defaults on_mains to true,
    // which would make this test pass against the old rule without proving anything.
    const batch: Reading[] = [
      { seq: 0, ts: T0, temp_c: 5, humidity_pct: 45.5 },
      { seq: 1, ts: T0, temp_c: 5 },
      { seq: 2, ts: T0, temp_c: 5, pressure_hpa: 1013.2 },
    ];
    expect(batch.every((r) => !("on_mains" in r))).toBe(true);
    const r = apply(s, batch);
    expect(s.window).toHaveLength(3);
    expect(s.window.every((e) => !("on_mains" in e))).toBe(true);
    expect(s.alerts.power_lost.active).toBe(false);
    expect(alertEvents(r)).toEqual([]);
  });

  it("leaves an active power_lost alone while readings without on_mains arrive", () => {
    const s = initialState("d1");
    apply(s, [reading(0, T0, { temp_c: 5 })]);
    const lost = apply(s, [reading(1, T0, { temp_c: 5, on_mains: false })]);
    expect(alertEvents(lost)).toHaveLength(1);
    expect(s.alerts.power_lost.active).toBe(true);
    const batch: Reading[] = [
      { seq: 2, ts: T0, temp_c: 5 },
      { seq: 3, ts: T0, temp_c: 5 },
    ];
    expect(batch.every((r) => !("on_mains" in r))).toBe(true);
    const r = apply(s, batch);
    expect(s.alerts.power_lost.active).toBe(true);
    expect(alertEvents(r)).toEqual([]);
  });

  it("ignores a tail that mixes readings with and without on_mains", () => {
    const wide = { ...cfg, power_lost_consecutive: 2 };
    const s = initialState("d1");
    apply(s, [reading(0, T0, { temp_c: 5 }), reading(1, T0, { temp_c: 5 })], {}, wide);
    const noMains: Reading = { seq: 2, ts: T0, temp_c: 5 };
    expect(noMains).not.toHaveProperty("on_mains");
    // Window tail is [mains, absent] then [absent, battery]: neither is a verdict.
    const mixed = apply(s, [noMains, reading(3, T0, { temp_c: 5, on_mains: false })], {}, wide);
    expect(s.alerts.power_lost.active).toBe(false);
    expect(alertEvents(mixed)).toEqual([]);
    // Once the tail is all battery readings again the rule still fires.
    const lost = apply(s, [reading(4, T0, { temp_c: 5, on_mains: false })], {}, wide);
    expect(alertEvents(lost).map((e) => e.type)).toEqual(["alert_raised"]);
    expect(s.alerts.power_lost.active).toBe(true);
  });

  it("still raises and clears power_lost for a device that sends on_mains", () => {
    const s = initialState("d1");
    apply(s, [reading(0, T0, { temp_c: 5, on_mains: true })]);
    const lost = apply(s, [reading(1, T0, { temp_c: 5, on_mains: false })]);
    expect(alertEvents(lost)).toHaveLength(1);
    expect(alertEvents(lost)[0]).toMatchObject({ type: "alert_raised", detail: { alert: "power_lost" } });
    const back = apply(s, [reading(2, T0, { temp_c: 5, on_mains: true })]);
    expect(alertEvents(back)).toHaveLength(1);
    expect(alertEvents(back)[0]).toMatchObject({ type: "alert_cleared", detail: { alert: "power_lost" } });
  });
});

describe("liveness and summary", () => {
  it("emits device_online on first contact and after an offline period", () => {
    const s = initialState("d1");
    expect(apply(s, [reading(0, T0)]).events.map((e) => e.type)).toEqual(["device_online"]);
    const events: Parameters<typeof markOffline>[2] = [];
    expect(markOffline(s, T0 + 60_000, events)).toBe(true);
    expect(markOffline(s, T0 + 61_000, events)).toBe(false); // idempotent: alarms are at-least-once
    expect(events).toHaveLength(1);
    expect(s).toMatchObject({ online: false, offline_since_ms: T0 });
    const back = apply(s, [reading(1, T0 + 120_000)], { recv_ms: T0 + 120_000 });
    expect(back.events[0]).toMatchObject({ type: "device_online", detail: { offline_s: 120 } });
  });

  it("summarises staleness, rates, lag percentiles and delivery", () => {
    const s = initialState("d1");
    for (let i = 0; i < 12; i++) {
      const recv = T0 + i * 10_000 + 300;
      apply(s, [reading(i, T0 + i * 10_000, { temp_c: 20 + i })], { recv_ms: recv, sent_ts: recv - 300 });
    }
    apply(s, [reading(11, T0)], { recv_ms: T0 + 115_000 }); // one duplicate
    apply(s, [reading(14, T0 + 140_000)], { recv_ms: T0 + 140_300, sent_ts: T0 + 140_000 }); // skips 12, 13

    const sum = summarize(s, T0 + 150_000);
    expect(sum.staleness_s).toBe(9.7);
    expect(sum.latest?.seq).toBe(14);
    expect(sum.gaps_open).toBe(2);
    expect(sum.window).toMatchObject({ count: 13, temp_min_c: 20, temp_max_c: 31, lag_p50_ms: 300, lag_p95_ms: 300 });
    expect(sum.rate.readings_last_min).toBe(6); // minute T0+60s..T0+120s holds seq 6..11
    expect(sum.duplicate_rate).toBeCloseTo(1 / 14, 4);
    expect(sum.delivery_rate).toBeCloseTo(13 / 15, 4);
  });

  it("computes nearest-rank percentiles", () => {
    const xs = Array.from({ length: 100 }, (_, i) => i + 1);
    expect(percentile(xs, 50)).toBe(50);
    expect(percentile(xs, 95)).toBe(95);
    expect(percentile(xs, 99)).toBe(99);
    expect(percentile([7], 99)).toBe(7);
    expect(percentile([], 50)).toBeNull();
  });
});
