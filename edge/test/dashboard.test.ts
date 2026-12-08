/**
 * Renders the dashboard shell with a minimal fake DOM: the page's own script
 * runs against a fleet payload and the assertions are on the HTML it builds.
 * This is what keeps the inline script honest — the backend only serves the
 * string, it never executes it.
 */
import { describe, expect, it } from "vitest";
import { DASHBOARD_HTML } from "../shared/src/dashboard";
import { T0 } from "./helpers";

type Json = Record<string, any>;

const SCRIPT = (() => {
  const m = /<script>([\s\S]*?)<\/script>/.exec(DASHBOARD_HTML);
  if (!m) throw new Error("no inline script found in DASHBOARD_HTML");
  return m[1] as string;
})();

interface FakeSvg {
  handlers: Record<string, (ev: Json) => void>;
  tip: Json;
}

function loadPage(fleet: Json) {
  const elements: Record<string, Json> = {};
  const element = (id: string): Json =>
    (elements[id] ??= {
      id,
      textContent: "",
      innerHTML: "",
      className: "",
      title: "",
      value: "",
      style: {},
      lastChild: { textContent: "" },
      addEventListener: () => {},
    });
  const svgs: Record<string, FakeSvg> = {};
  const mkSvg = (id: string): FakeSvg & Json => {
    const tip: Json = { innerHTML: "", style: {}, offsetWidth: 0 };
    return {
      handlers: {},
      tip,
      getAttribute: (k: string) => (k === "data-chart" ? id : null),
      addEventListener(this: FakeSvg, type: string, fn: (ev: Json) => void) {
        this.handlers[type] = fn;
      },
      querySelector: (sel: string) =>
        sel === ".xh" ? { setAttribute: () => {} } : null,
      parentNode: { querySelector: (sel: string) => (sel === ".tip" ? tip : null) },
      getBoundingClientRect: () => ({ left: 0, top: 0, width: 640, height: 170 }),
    };
  };
  for (const d of fleet.devices as Json[]) svgs[d.device.device_id as string] = mkSvg(d.device.device_id as string);

  const document = {
    getElementById: (id: string) => element(id),
    querySelectorAll: (sel: string) => (sel === "svg[data-chart]" ? Object.values(svgs) : []),
    querySelector: () => null,
  };
  const sessionStorage = { getItem: () => "tok", setItem: () => {} };
  const run = new Function(
    "document",
    "location",
    "history",
    "sessionStorage",
    "fetch",
    "setInterval",
    "clearInterval",
    SCRIPT,
  );
  run(
    document,
    { hash: "", pathname: "/" },
    { replaceState: () => {} },
    sessionStorage,
    async () => ({ status: 200, json: async () => fleet }),
    () => 1,
    () => {},
  );
  return {
    svgs,
    /** The device's rendered card HTML (the page writes it to <main>). */
    html: () => {
      const main = elements.main;
      if (!main) throw new Error("no #main element");
      return main.innerHTML as string;
    },
  };
}

const flush = async () => {
  // Two macrotasks: fetch -> json -> render, then anything chained after it.
  await new Promise((r) => setTimeout(r, 0));
  await new Promise((r) => setTimeout(r, 0));
};

const entry = (over: Json = {}): Json => ({ seq: 0, ts: T0, temp_c: 22.5, lag_ms: 12, ...over });

function fleetWith(id: string, latest: Json): Json {
  return {
    ok: true,
    at_ms: T0,
    canary: { ok: true, ran: true, detail: "ok", latency_ms: 5 },
    config: { temp_high_c: 35 },
    devices: [
      {
        device: { device_id: id, enabled: true },
        summary: {
          latest,
          staleness_s: 1,
          max_seq: latest.seq,
          alerts_active: [],
          rate: { readings_last_min: 0, readings_per_min_avg: null },
          window: { count: 1, temp_min_c: null, temp_max_c: null, lag_p50_ms: 12, lag_p95_ms: 12, lag_max_ms: 12 },
          duplicate_rate: null,
          delivery_rate: null,
          gaps_open: 0,
          counters: { duplicate: 0, accepted: 1, lost: 0, late: 0 },
          clock: { skew_ms: null, suspect: false },
          kid: "k1",
          key_gen: 1,
          epoch: 0,
        },
        window: [latest],
        events: [],
        sim: null,
        sim_error: null,
        diagnosis: { verdict: "healthy", layer: "none", summary: "ok", evidence: [], warnings: [] },
      },
    ],
  };
}

describe("dashboard", () => {
  it("has an inline script that parses as JavaScript alone in a String.raw template", () => {
    expect(new Function(SCRIPT)).toBeInstanceOf(Function);
    expect(DASHBOARD_HTML).not.toContain("${");
  });

  it("shows sensor tiles and columns for fields the device sends, and hides the rest", async () => {
    const bme = loadPage(fleetWith("esp", entry({ humidity_pct: 45.5, pressure_hpa: 1013.2 })));
    await flush();
    const html = bme.html();
    expect(html).toContain('<div class="k">Temperature</div>');
    expect(html).toContain('<div class="k">Humidity</div>');
    expect(html).toContain('<div class="v">45.5%</div>');
    expect(html).toContain('<div class="k">Pressure</div>');
    expect(html).toContain('<div class="v">1013.2 hPa</div>');
    expect(html).toContain('<div class="k">Last seen</div>');
    // A BME280-only device has no permanent-dash Power or Battery tiles.
    expect(html).not.toContain('<div class="k">Power</div>');
    expect(html).not.toContain('<div class="k">Battery</div>');
    expect(html).toContain("<th>humidity</th>");
    expect(html).toContain("<th>pressure</th>");
    expect(html).not.toContain("<th>power</th>");

    const legacy = loadPage(fleetWith("bench", entry({ on_mains: true, battery_pct: 93, current_ma: 900, voltage_mv: 12400 })));
    await flush();
    const html2 = legacy.html();
    expect(html2).toContain('<div class="k">Power</div>');
    expect(html2).toContain('<div class="k">Battery</div>');
    expect(html2).toContain("<th>power</th>");
    expect(html2).not.toContain('<div class="k">Humidity</div>');
    expect(html2).not.toContain('<div class="k">Pressure</div>');
    expect(html2).not.toContain("<th>humidity</th>");
    expect(html2).not.toContain("<th>pressure</th>");
  });

  it("keeps a dash in a mixed window but drops the tile when the latest reading lacks the field", async () => {
    // Latest reading is BME280-only; an older one still had battery fields.
    const latest = entry({ seq: 1, humidity_pct: 45.5 });
    const fleet = fleetWith("mix", latest);
    (fleet.devices[0] as Json).window = [latest, entry({ on_mains: false, battery_pct: 81 })];
    const page = loadPage(fleet);
    await flush();
    const html = page.html();
    expect(html).toContain('<div class="k">Humidity</div>');
    expect(html).not.toContain('<div class="k">Power</div>');
    expect(html).not.toContain('<div class="k">Battery</div>');
    expect(html).toContain("<th>power</th>"); // some row in the window carries it
    expect(html).toContain("<th>humidity</th>");
    expect(html).not.toContain("<th>pressure</th>");
  });

  it("lists humidity and pressure in the chart tooltip and says nothing about power without on_mains", async () => {
    const tooltip = (page: ReturnType<typeof loadPage>, id: string) => {
      const svg = page.svgs[id];
      if (!svg) throw new Error(`no chart was bound for ${id}`);
      svg.handlers.mousemove?.({ clientX: 320 });
      return svg.tip.innerHTML as string;
    };

    const page = loadPage(fleetWith("esp", entry({ humidity_pct: 45.5, pressure_hpa: 1013.2 })));
    await flush();
    const tip = tooltip(page, "esp");
    expect(tip).toContain("45.5% RH");
    expect(tip).toContain("1013.2 hPa");
    expect(tip).not.toContain("mains");
    expect(tip).not.toContain("battery");
    expect(tip).toContain("lag");

    const legacy = loadPage(fleetWith("bench", entry({ on_mains: false })));
    await flush();
    const tip2 = tooltip(legacy, "bench");
    expect(tip2).toContain("battery");
    expect(tip2).not.toContain("RH");
  });
});
