/**
 * SIM state from the Telnyx Wireless API, reduced to what an operator needs
 * to answer "is it the device or is it the connectivity?".
 *
 * Field names follow GET /v2/sim_cards/{id}. `data_limit` can be set on the
 * SIM or inherited from its SIM card group, so the group is consulted when
 * the SIM carries no limit of its own.
 */

export type LiveDataSession = "connected" | "disconnected" | "unknown";

export interface SimSnapshot {
  sim_card_id: string;
  /** enabled | disabled | standby | data_limit_exceeded | enabling | ... */
  status: string;
  status_reason: string | null;
  live_data_session: LiveDataSession;
  consumed_mb: number | null;
  limit_mb: number | null;
  /** Where limit_mb came from. */
  limit_source: "sim" | "group" | null;
  used_pct: number | null;
  sim_type: string | null;
  iccid_tail: string | null;
  ipv4: string | null;
  /** MCC+MNC of the network the SIM is attached to right now. */
  plmn: string | null;
  sim_card_group_id: string | null;
  fetched_ms: number;
}

/** The slice of the Telnyx client this code calls (env.TELNYX satisfies it). */
export interface SimApi {
  getSim(simCardId: string): Promise<unknown>;
  getGroup(groupId: string): Promise<unknown>;
  enable(simCardId: string): Promise<unknown>;
  disable(simCardId: string): Promise<unknown>;
  setStandby(simCardId: string): Promise<unknown>;
}

type Obj = Record<string, unknown>;
const isObj = (x: unknown): x is Obj => typeof x === "object" && x !== null && !Array.isArray(x);
const str = (x: unknown): string | null => (typeof x === "string" && x !== "" ? x : null);

/** Convert {amount: "2048.1", unit: "MB" | "GB"} to megabytes. */
export function toMb(x: unknown): number | null {
  if (!isObj(x)) return null;
  const amount = typeof x.amount === "number" ? x.amount : Number.parseFloat(String(x.amount));
  if (!Number.isFinite(amount)) return null;
  const unit = typeof x.unit === "string" ? x.unit.toUpperCase() : "MB";
  if (unit === "GB") return amount * 1024;
  if (unit === "KB") return amount / 1024;
  return amount;
}

/** Accepts either the API envelope ({data: {...}}) or the bare resource. */
function unwrap(raw: unknown): Obj {
  if (isObj(raw) && isObj(raw.data)) return raw.data;
  return isObj(raw) ? raw : {};
}

export function toSimSnapshot(rawSim: unknown, rawGroup: unknown, nowMs: number): SimSnapshot {
  const sim = unwrap(rawSim);
  const group = rawGroup === null || rawGroup === undefined ? null : unwrap(rawGroup);
  const status = isObj(sim.status) ? sim.status : {};

  const consumed = toMb(sim.current_billing_period_consumed_data);
  let limit = toMb(sim.data_limit);
  let limitSource: SimSnapshot["limit_source"] = limit === null ? null : "sim";
  if (limit === null && group) {
    limit = toMb(group.data_limit);
    if (limit !== null) limitSource = "group";
  }
  const session = str(sim.live_data_session);
  const iccid = str(sim.iccid);
  const mcc = str(sim.current_mcc);
  const mnc = str(sim.current_mnc);

  return {
    sim_card_id: str(sim.id) ?? "",
    status: str(status.value) ?? "unknown",
    status_reason: str(status.reason),
    live_data_session:
      session === "connected" || session === "disconnected" ? session : "unknown",
    consumed_mb: consumed,
    limit_mb: limit,
    limit_source: limitSource,
    used_pct:
      consumed !== null && limit !== null && limit > 0
        ? Math.round((consumed / limit) * 1000) / 10
        : null,
    sim_type: str(sim.type),
    iccid_tail: iccid ? iccid.slice(-6) : null,
    ipv4: str(sim.ipv4),
    plmn: mcc && mnc ? `${mcc}-${mnc}` : null,
    sim_card_group_id: str(sim.sim_card_group_id),
    fetched_ms: nowMs,
  };
}

export async function fetchSimSnapshot(
  api: SimApi,
  simCardId: string,
  nowMs: number,
): Promise<SimSnapshot> {
  const rawSim = await api.getSim(simCardId);
  const sim = unwrap(rawSim);
  let rawGroup: unknown = null;
  const groupId = str(sim.sim_card_group_id);
  if (toMb(sim.data_limit) === null && groupId) {
    // The limit is advisory for diagnosis; never fail the SIM read over it.
    rawGroup = await api.getGroup(groupId).catch(() => null);
  }
  const snapshot = toSimSnapshot(rawSim, rawGroup, nowMs);
  if (!snapshot.sim_card_id) snapshot.sim_card_id = simCardId;
  return snapshot;
}
