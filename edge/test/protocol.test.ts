import { readFileSync } from "node:fs";
import { Ajv2020 } from "ajv/dist/2020";
import { describe, expect, it } from "vitest";
import {
  KID_RE,
  authHeader,
  deriveDeviceSecret,
  parseAuthHeader,
  tokensEqual,
  verify,
} from "../shared/src/auth";
import { parseConfig, DEFAULT_CONFIG, offlineAfterMs } from "../shared/src/config";
import { MAX_READINGS_PER_ENVELOPE, parseEnvelope } from "../shared/src/protocol";

const root = new URL("../../schema/", import.meta.url);
const schema = JSON.parse(readFileSync(new URL("telemetry.v1.schema.json", root), "utf8"));
const { vectors } = JSON.parse(readFileSync(new URL("vectors/envelopes.json", root), "utf8")) as {
  vectors: { name: string; category: string; body: unknown; accepted?: number; rejected?: number }[];
};
const authVectors = JSON.parse(readFileSync(new URL("vectors/auth.json", root), "utf8")) as {
  master_key: string;
  device_id: string;
  kid: string;
  body: string;
  cases: { key_gen: number; device_secret: string; authorization: string }[];
};

describe("telemetry schema vectors", () => {
  const validate = new Ajv2020({ allErrors: true }).compile(schema);

  it.each(vectors)("$category: $name", (vec) => {
    const schemaValid = validate(vec.body) as boolean;
    const parsed = parseEnvelope(JSON.stringify(vec.body));

    if (vec.category === "valid") {
      expect(schemaValid, JSON.stringify(validate.errors)).toBe(true);
      expect(parsed.ok).toBe(true);
      if (parsed.ok) expect(parsed.rejected).toEqual([]);
    } else if (vec.category === "invalid_envelope") {
      expect(schemaValid).toBe(false);
      expect(parsed.ok).toBe(false);
    } else {
      // The schema describes a fully valid envelope, so it says no; the
      // validator keeps the good readings and names the bad ones.
      expect(schemaValid).toBe(false);
      expect(parsed.ok).toBe(true);
      if (parsed.ok) {
        expect(parsed.envelope.readings).toHaveLength(vec.accepted as number);
        expect(parsed.rejected).toHaveLength(vec.rejected as number);
      }
    }
  });

  it("covers every category", () => {
    const categories = new Set(vectors.map((v) => v.category));
    expect([...categories].sort()).toEqual(["invalid_envelope", "invalid_reading", "valid"]);
  });
});

describe("parseEnvelope", () => {
  it("rejects bodies that are not JSON objects", () => {
    for (const body of ["", "{", "not json", "[]", "42", "null", '"x"']) {
      expect(parseEnvelope(body).ok, body).toBe(false);
    }
    expect(parseEnvelope("{")).toMatchObject({ ok: false, error: "malformed_json" });
    expect(parseEnvelope("[]")).toMatchObject({ ok: false, error: "schema" });
  });

  it("accepts the flat single-reading form and normalises it", () => {
    const parsed = parseEnvelope(
      JSON.stringify({ v: 1, device_id: "d1", sent_ts: 5, seq: 9, ts: 4, temp_c: 20.5, on_mains: true }),
    );
    expect(parsed).toEqual({
      ok: true,
      envelope: { v: 1, device_id: "d1", epoch: 0, sent_ts: 5, readings: [{ seq: 9, ts: 4, temp_c: 20.5, on_mains: true }] },
      rejected: [],
    });
  });

  it("accepts optional humidity_pct, pressure_hpa and omits on_mains", () => {
    const parsed = parseEnvelope(
      JSON.stringify({
        v: 1,
        device_id: "d1",
        readings: [{ seq: 0, ts: 1, temp_c: 20.5, humidity_pct: 55.5, pressure_hpa: 1013 }],
      }),
    );
    expect(parsed.ok && parsed.envelope.readings[0]).toEqual({
      seq: 0,
      ts: 1,
      temp_c: 20.5,
      humidity_pct: 55.5,
      pressure_hpa: 1013,
    });
    expect(parsed.ok && parsed.rejected).toEqual([]);
  });

  it("answers the bare 'hello' POST with a reason, not a crash", () => {
    const parsed = parseEnvelope('{"device_id":"d1","seq":1}');
    expect(parsed).toMatchObject({ ok: false, error: "schema" });
    if (!parsed.ok) expect(parsed.details).toContain("v must be 1");
  });

  it("defaults epoch to 0 and caps the batch size", () => {
    const r = { seq: 0, ts: 1, temp_c: 20, on_mains: true };
    const ok = parseEnvelope(JSON.stringify({ v: 1, device_id: "d1", readings: [r] }));
    expect(ok.ok && ok.envelope.epoch).toBe(0);
    const tooMany = Array.from({ length: MAX_READINGS_PER_ENVELOPE + 1 }, (_, i) => ({ ...r, seq: i }));
    expect(parseEnvelope(JSON.stringify({ v: 1, device_id: "d1", readings: tooMany })).ok).toBe(false);
  });

  it("reports the seq of a rejected reading when it has one", () => {
    const parsed = parseEnvelope(
      JSON.stringify({
        v: 1,
        device_id: "d1",
        readings: [
          { seq: 5, ts: 1, temp_c: 500, on_mains: true },
          { seq: "x", ts: 1, temp_c: 20, on_mains: true },
        ],
      }),
    );
    expect(parsed.ok && parsed.rejected).toEqual([
      { index: 0, seq: 5, reason: "temp_c out of range [-90, 200]" },
      { index: 1, seq: null, reason: "seq must be a non-negative integer" },
    ]);
  });
});

describe("device auth", () => {
  it("matches the shared cross-language vectors", () => {
    for (const c of authVectors.cases) {
      const secret = deriveDeviceSecret(authVectors.master_key, authVectors.device_id, c.key_gen);
      expect(secret).toBe(c.device_secret);
      expect(authHeader(secret, authVectors.device_id, authVectors.kid, authVectors.body)).toBe(c.authorization);
    }
  });

  it("verifies a good signature and nothing else", () => {
    const secret = deriveDeviceSecret("m".repeat(40), "d1", 1);
    const body = '{"v":1}';
    const parsed = parseAuthHeader(authHeader(secret, "d1", "k1", body));
    expect(parsed).not.toBeNull();
    if (!parsed) return;
    expect(verify(secret, parsed, body)).toBe(true);
    expect(verify(secret, parsed, `${body} `)).toBe(false); // body tampered
    expect(verify(deriveDeviceSecret("m".repeat(40), "d1", 2), parsed, body)).toBe(false); // rotated
    expect(verify(deriveDeviceSecret("m".repeat(40), "d2", 1), parsed, body)).toBe(false); // other device
    expect(verify(secret, { ...parsed, kid: "k2" }, body)).toBe(false); // kid is signed
    expect(verify(secret, { ...parsed, deviceId: "d2" }, body)).toBe(false); // device id is signed
  });

  it("rejects malformed Authorization headers", () => {
    const good = authHeader(deriveDeviceSecret("m".repeat(40), "d1", 1), "d1", "k1", "x");
    const sig = good.split(":")[2] as string;
    for (const h of [
      null,
      "",
      "Bearer abc",
      "TLM1",
      "TLM1 d1:k1",
      `TLM1 d1:k1:${sig}:extra`,
      `TLM1 bad id:k1:${sig}`,
      `TLM1 d1:K1:${sig}`,
      `TLM1 d1:k1:${sig.slice(1)}`,
      `tlm1 d1:k1:${sig}`,
    ]) {
      expect(parseAuthHeader(h), String(h)).toBeNull();
    }
    expect(KID_RE.test("k1")).toBe(true);
  });

  it("compares tokens without leaking length", () => {
    expect(tokensEqual("abc", "abc")).toBe(true);
    expect(tokensEqual("abc", "abcd")).toBe(false);
    expect(tokensEqual("", "abc")).toBe(false);
  });
});

describe("runtime config", () => {
  it("uses defaults when KV has nothing", () => {
    expect(parseConfig(null)).toEqual({ config: DEFAULT_CONFIG, problems: [] });
  });

  it("survives garbage in KV by falling back field by field", () => {
    expect(parseConfig("{oops").config).toEqual(DEFAULT_CONFIG);
    expect(parseConfig("[]").problems).toHaveLength(1);
    const { config, problems } = parseConfig(
      JSON.stringify({ temp_high_c: 8, consecutive: "three", flags: { watchdog: "yes", alerts: false } }),
    );
    expect(config.temp_high_c).toBe(8);
    expect(config.consecutive).toBe(DEFAULT_CONFIG.consecutive);
    expect(config.flags).toEqual({ watchdog: true, downlink: true, alerts: false });
    // temp_clear_c default (33) is now above temp_high_c (8) and gets clamped.
    expect(config.temp_clear_c).toBe(8);
    expect(problems).toHaveLength(3);
  });

  it("derives the watchdog deadline from the reporting interval", () => {
    expect(offlineAfterMs({ ...DEFAULT_CONFIG, expected_interval_s: 60, offline_after_missed: 3 })).toBe(185_000);
  });
});
