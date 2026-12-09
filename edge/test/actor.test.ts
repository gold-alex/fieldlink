import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Device } from "../ingest/src/device-actor";
import { FakeActorRuntime } from "../local/fakes";
import { COMMAND_REDELIVER_MS, type IngestCall } from "../shared/src/actor-contract";
import { DEFAULT_CONFIG, type FleetConfig, offlineAfterMs } from "../shared/src/config";
import { type Reading } from "../shared/src/protocol";
import { T0, reading } from "./helpers";

const cfg: FleetConfig = { ...DEFAULT_CONFIG, expected_interval_s: 10, offline_after_missed: 3 };

function call(readings: Reading[], recv: number, over: Partial<IngestCall> = {}): IngestCall {
  return {
    input: {
      epoch: 0,
      sent_ts: recv,
      readings,
      recv_ms: recv,
      rejected_count: 0,
      kid: "k1",
      key_gen: 1,
      sim_card_id: "sim-1",
    },
    acks: [],
    config: cfg,
    ...over,
  };
}

describe("Device actor", () => {
  beforeEach(() => {
    // The actor's alarm handler reads the real clock, so tests drive it.
    vi.useFakeTimers();
    vi.setSystemTime(T0);
    vi.spyOn(console, "log").mockImplementation(() => {});
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  const make = () => {
    const runtime = new FakeActorRuntime(Device, Date.now);
    return { runtime, ns: runtime.namespace() };
  };

  it("returns snapshots with no repeated reference (the platform codec rejects those as circular)", async () => {
    // On the deployed platform, Device.snapshot failed to encode because
    // summary.latest and window[last] were the same object:
    //   "failed to encode response: cannot encode circular reference at .window[N]"
    // The fake now refuses that shape itself, so this call throws if the
    // alias ever comes back; the assertions name the required relationship.
    const { ns } = make();
    const stub = ns.idFromName("d1");
    await stub.ingest(call([reading(1, T0), reading(2, T0)], T0));
    await stub.enqueueCommand("set_interval", { seconds: 30 }, T0);
    const snap = await stub.snapshot(T0);
    expect(snap.summary.latest).toEqual(snap.window[1]);
    expect(snap.summary.latest).not.toBe(snap.window[1]);
  });

  it("accepts a reading exactly once when 50 copies race", async () => {
    const { ns } = make();
    const stub = ns.idFromName("d1");
    const replies = await Promise.all(
      Array.from({ length: 50 }, () => stub.ingest(call([reading(7, T0)], T0))),
    );
    const accepted = replies.filter((r) => r.counts.accepted === 1);
    expect(accepted).toHaveLength(1);
    expect(replies.filter((r) => r.counts.duplicate === 1)).toHaveLength(49);
    const snap = await stub.snapshot(T0);
    expect(snap.summary.counters).toMatchObject({ accepted: 1, duplicate: 49, envelopes: 50 });
    expect(snap.window).toHaveLength(1);
  });

  it("keeps each device's state separate", async () => {
    const { ns } = make();
    await ns.idFromName("a").ingest(call([reading(1, T0)], T0));
    await ns.idFromName("b").ingest(call([reading(1, T0), reading(2, T0)], T0));
    expect((await ns.idFromName("a").snapshot(T0)).summary.max_seq).toBe(1);
    expect((await ns.idFromName("b").snapshot(T0)).summary.max_seq).toBe(2);
    expect((await ns.idFromName("never-seen").snapshot(T0)).exists).toBe(false);
  });

  it("commits nothing when a turn throws", async () => {
    const { ns } = make();
    const stub = ns.idFromName("d1");
    await stub.ingest(call([reading(0, T0)], T0));
    await expect(stub.enqueueCommand("Not A Name", {})).rejects.toThrow("invalid command name");
    await expect(stub.enqueueCommand("ping", { nested: {} as never })).rejects.toThrow();
    const snap = await stub.snapshot(T0);
    expect(snap.commands).toEqual([]);
    expect(snap.summary.counters.accepted).toBe(1);
  });

  it("does not expose underscore-prefixed helpers over RPC", async () => {
    const { ns } = make();
    const stub = ns.idFromName("d1") as unknown as { _load(): Promise<unknown> };
    await expect(stub._load()).rejects.toMatchObject({ name: "ActorPrivateMethodError" });
  });

  it("marks a silent device offline when the watchdog fires, and online again on the next reading", async () => {
    const { runtime, ns } = make();
    const stub = ns.idFromName("d1");
    await stub.ingest(call([reading(0, T0)], T0));
    const deadline = T0 + offlineAfterMs(cfg);
    expect(runtime.alarmAt("d1")).toBe(deadline);

    vi.setSystemTime(deadline - 1000);
    expect(await runtime.fireDueAlarms()).toBe(0);
    expect((await stub.snapshot()).summary.online).toBe(true);

    vi.setSystemTime(deadline + 100);
    expect(await runtime.fireDueAlarms()).toBe(1);
    let snap = await stub.snapshot();
    expect(snap.summary).toMatchObject({ online: false, offline_since_ms: T0 });
    expect(snap.events.at(-1)).toMatchObject({ type: "device_offline", detail: { silent_s: 35 } });
    expect(snap.summary.counters.went_offline).toBe(1);

    const back = T0 + 300_000;
    vi.setSystemTime(back);
    await stub.ingest(call([reading(1, back)], back));
    snap = await stub.snapshot();
    expect(snap.summary.online).toBe(true);
    expect(snap.events.at(-1)).toMatchObject({ type: "device_online", detail: { offline_s: 300 } });
    expect(runtime.alarmAt("d1")).toBe(back + offlineAfterMs(cfg));
  });

  it("every reading pushes the watchdog back", async () => {
    const { runtime, ns } = make();
    const stub = ns.idFromName("d1");
    for (let i = 0; i < 5; i++) {
      const t = T0 + i * 10_000;
      vi.setSystemTime(t);
      await stub.ingest(call([reading(i, t)], t));
      expect(await runtime.fireDueAlarms()).toBe(0);
    }
    expect(runtime.alarmAt("d1")).toBe(T0 + 40_000 + offlineAfterMs(cfg));
    expect((await stub.snapshot()).summary.counters.went_offline).toBe(0);
  });

  it("an early or repeated alarm re-arms instead of declaring the device offline", async () => {
    const { ns } = make();
    const stub = ns.idFromName("d1") as ReturnType<typeof ns.idFromName> & {
      alarm(info: { retryCount: number; isRetry: boolean }): Promise<void>;
    };
    await stub.ingest(call([reading(0, T0)], T0));
    vi.setSystemTime(T0 + 5_000); // alarm delivered long before the deadline
    await stub.alarm({ retryCount: 1, isRetry: true });
    expect((await stub.snapshot()).summary.online).toBe(true);

    vi.setSystemTime(T0 + offlineAfterMs(cfg) + 1);
    await stub.alarm({ retryCount: 0, isRetry: false });
    await stub.alarm({ retryCount: 1, isRetry: true }); // at-least-once delivery
    const snap = await stub.snapshot();
    expect(snap.summary.counters.went_offline).toBe(1);
    expect(snap.events.filter((e) => e.type === "device_offline")).toHaveLength(1);
  });

  it("disarms the watchdog when the flag is turned off", async () => {
    const { runtime, ns } = make();
    const stub = ns.idFromName("d1");
    await stub.ingest(call([reading(0, T0)], T0));
    expect(runtime.alarmAt("d1")).not.toBeNull();
    const off = { ...cfg, flags: { ...cfg.flags, watchdog: false } };
    await stub.ingest(call([reading(1, T0)], T0, { config: off }));
    expect(runtime.alarmAt("d1")).toBeNull();
    expect((await stub.snapshot()).watchdog_ms).toBeNull();
  });

  it("delivers a queued command, re-sends it until acknowledged, then stops", async () => {
    const { ns } = make();
    const stub = ns.idFromName("d1");
    const queued = await stub.enqueueCommand("set_interval", { seconds: 30 }, T0);
    expect(queued).toMatchObject({ name: "set_interval", deliveries: 0, acked_ms: null });

    const first = await stub.ingest(call([reading(0, T0)], T0));
    expect(first.commands).toEqual([{ id: queued.id, name: "set_interval", args: { seconds: 30 } }]);

    // The next report arrives before the redelivery timer: nothing is re-sent.
    const quiet = await stub.ingest(call([reading(1, T0)], T0 + 10_000));
    expect(quiet.commands).toEqual([]);

    // No ack by the redelivery deadline: sent again (the first response may have been lost).
    const again = await stub.ingest(call([reading(2, T0)], T0 + COMMAND_REDELIVER_MS));
    expect(again.commands).toHaveLength(1);

    const acked = await stub.ingest(call([reading(3, T0)], T0 + 70_000, { acks: [queued.id, "unknown-id"] }));
    expect(acked.commands).toEqual([]);
    const snap = await stub.snapshot(T0 + 70_000);
    expect(snap.commands[0]).toMatchObject({ deliveries: 2, acked_ms: T0 + 70_000 });
  });

  it("holds commands back when the downlink flag is off", async () => {
    const { ns } = make();
    const stub = ns.idFromName("d1");
    await stub.enqueueCommand("ping", {}, T0);
    const off = { ...cfg, flags: { ...cfg.flags, downlink: false } };
    expect((await stub.ingest(call([reading(0, T0)], T0, { config: off }))).commands).toEqual([]);
    expect((await stub.ingest(call([reading(1, T0)], T0))).commands).toHaveLength(1);
  });

  it("wipe clears state and the alarm", async () => {
    const { runtime, ns } = make();
    const stub = ns.idFromName("d1");
    await stub.ingest(call([reading(0, T0)], T0));
    await stub.wipe();
    expect(runtime.alarmAt("d1")).toBeNull();
    expect((await stub.snapshot(T0)).exists).toBe(false);
  });

  it("counts authenticated-but-invalid requests on the device", async () => {
    const { ns } = make();
    const stub = ns.idFromName("d1");
    await stub.noteRejected("schema", T0);
    await stub.ingest(call([reading(0, T0)], T0, { input: { ...call([reading(0, T0)], T0).input, rejected_count: 2 } }));
    expect((await stub.snapshot(T0)).summary.counters.rejected).toBe(3);
  });
});
