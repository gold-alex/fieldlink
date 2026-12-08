/**
 * Prometheus text exposition for the fleet.
 *
 * The numbers come from each device's actor (counters and window) and from
 * the Wireless API (SIM state), gathered by fleet-api on scrape. That is a
 * fan-out of one actor call per device, which is fine for tens of devices
 * and wrong for ten thousand; README "What happens at 10,000 devices" covers
 * what replaces it.
 */
import { type CanaryResult, type Verdict } from "./diagnose";
import { type DeviceSummary } from "./device-state";
import { type SimSnapshot } from "./sim";

export interface MetricsRow {
  summary: DeviceSummary;
  sim: SimSnapshot | null;
  verdict: Verdict;
}

interface Family {
  name: string;
  type: "gauge" | "counter";
  help: string;
  samples: [labels: Record<string, string>, value: number][];
}

const esc = (v: string) => v.replace(/\\/g, "\\\\").replace(/"/g, '\\"').replace(/\n/g, "\\n");

function render(families: Family[]): string {
  const out: string[] = [];
  for (const f of families) {
    if (f.samples.length === 0) continue;
    out.push(`# HELP ${f.name} ${f.help}`, `# TYPE ${f.name} ${f.type}`);
    for (const [labels, value] of f.samples) {
      const l = Object.entries(labels)
        .map(([k, v]) => `${k}="${esc(v)}"`)
        .join(",");
      out.push(`${f.name}${l ? `{${l}}` : ""} ${value}`);
    }
  }
  return `${out.join("\n")}\n`;
}

export function renderMetrics(rows: MetricsRow[], canary: CanaryResult | null): string {
  const fam = (name: string, type: Family["type"], help: string): Family => ({
    name: `fieldlink_${name}`,
    type,
    help,
    samples: [],
  });

  const online = fam("device_online", "gauge", "1 if the device's watchdog considers it online.");
  const staleness = fam("device_staleness_seconds", "gauge", "Seconds since the last authenticated request from the device.");
  const readingsMin = fam("device_readings_last_minute", "gauge", "Readings accepted in the last complete minute.");
  const lag = fam("device_ingest_lag_ms", "gauge", "Server receive time minus device timestamp over the rolling window, by quantile.");
  const dupRate = fam("device_duplicate_rate", "gauge", "duplicate / (accepted + duplicate), lifetime.");
  const delivery = fam("device_delivery_rate", "gauge", "accepted / (accepted + lost + gaps open), lifetime.");
  const gaps = fam("device_gaps_open", "gauge", "Skipped seqs still expected to arrive.");
  const skew = fam("device_clock_skew_ms", "gauge", "Server receive time minus the device's send timestamp.");
  const alert = fam("device_alert_active", "gauge", "1 while the named alert is raised.");
  const temp = fam("device_temp_celsius", "gauge", "Latest temperature reading.");
  const humidity = fam("device_humidity_percent", "gauge", "Latest relative humidity reading.");
  const pressure = fam("device_pressure_hpa", "gauge", "Latest barometric pressure reading.");
  const readings = fam("device_readings_total", "counter", "Readings by outcome.");
  const envelopes = fam("device_envelopes_total", "counter", "Authenticated ingest requests.");
  const verdict = fam("device_verdict", "gauge", "1 for the device's current diagnosis.");
  const simEnabled = fam("sim_enabled", "gauge", "1 if the device's SIM status is 'enabled'.");
  const simSession = fam("sim_data_session_connected", "gauge", "1 if the SIM has a live data session.");
  const simUsed = fam("sim_consumed_megabytes", "gauge", "Data consumed by the SIM in the current billing period.");
  const simLimit = fam("sim_data_limit_megabytes", "gauge", "Data limit applying to the SIM.");
  const canaryOk = fam("ingest_canary_ok", "gauge", "1 if the last end-to-end ingest probe succeeded.");
  const canaryMs = fam("ingest_canary_latency_ms", "gauge", "Round-trip time of the last ingest probe.");

  for (const { summary: s, sim, verdict: v } of rows) {
    const d = { device_id: s.device_id };
    online.samples.push([d, s.online ? 1 : 0]);
    if (s.staleness_s !== null) staleness.samples.push([d, s.staleness_s]);
    readingsMin.samples.push([d, s.rate.readings_last_min]);
    if (s.window.lag_p50_ms !== null) lag.samples.push([{ ...d, quantile: "0.5" }, s.window.lag_p50_ms]);
    if (s.window.lag_p95_ms !== null) lag.samples.push([{ ...d, quantile: "0.95" }, s.window.lag_p95_ms]);
    if (s.window.lag_max_ms !== null) lag.samples.push([{ ...d, quantile: "1" }, s.window.lag_max_ms]);
    if (s.duplicate_rate !== null) dupRate.samples.push([d, s.duplicate_rate]);
    if (s.delivery_rate !== null) delivery.samples.push([d, s.delivery_rate]);
    gaps.samples.push([d, s.gaps_open]);
    if (s.clock.skew_ms !== null) skew.samples.push([d, s.clock.skew_ms]);
    for (const [name, a] of Object.entries(s.alerts)) {
      alert.samples.push([{ ...d, alert: name }, a.active ? 1 : 0]);
    }
    if (s.latest) temp.samples.push([d, s.latest.temp_c]);
    if (s.latest?.humidity_pct !== undefined) humidity.samples.push([d, s.latest.humidity_pct]);
    if (s.latest?.pressure_hpa !== undefined) pressure.samples.push([d, s.latest.pressure_hpa]);
    const c = s.counters;
    readings.samples.push(
      // Disjoint, so the outcomes can be summed: "late" is taken out of "accepted".
      [{ ...d, outcome: "accepted" }, c.accepted - c.late],
      [{ ...d, outcome: "late" }, c.late],
      [{ ...d, outcome: "duplicate" }, c.duplicate],
      [{ ...d, outcome: "stale_epoch" }, c.stale_epoch],
      [{ ...d, outcome: "rejected" }, c.rejected],
      [{ ...d, outcome: "lost" }, c.lost],
    );
    envelopes.samples.push([d, c.envelopes]);
    verdict.samples.push([{ ...d, verdict: v }, 1]);
    if (sim) {
      const sd = { ...d, sim_card_id: sim.sim_card_id };
      simEnabled.samples.push([{ ...sd, status: sim.status }, sim.status === "enabled" ? 1 : 0]);
      simSession.samples.push([sd, sim.live_data_session === "connected" ? 1 : 0]);
      if (sim.consumed_mb !== null) simUsed.samples.push([sd, sim.consumed_mb]);
      if (sim.limit_mb !== null) simLimit.samples.push([sd, sim.limit_mb]);
    }
  }
  // A probe that could not be sent is no sample at all: absent, not 0.
  if (canary && canary.ran !== false) {
    canaryOk.samples.push([{}, canary.ok ? 1 : 0]);
    if (canary.latency_ms !== null) canaryMs.samples.push([{}, canary.latency_ms]);
  }

  return render([
    online, staleness, readingsMin, lag, dupRate, delivery, gaps, skew, alert, temp,
    humidity, pressure, readings, envelopes, verdict, simEnabled, simSession, simUsed, simLimit,
    canaryOk, canaryMs,
  ]);
}
