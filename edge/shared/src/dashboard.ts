/**
 * The live dashboard served at GET / by fleet-api: one self-contained page,
 * no build step, no external assets (it has to load over a phone hotspot).
 *
 * The page itself is public; it holds no data. Everything it shows comes from
 * GET /v1/fleet with the admin token, which the operator pastes once (kept in
 * sessionStorage) or passes as a URL fragment: https://fleet-api-.../#token=...
 *
 * Embedded as a String.raw template so the bundler needs no HTML loader. The
 * script inside therefore uses no backticks and no dollar-brace sequences.
 */
export const DASHBOARD_HTML = String.raw`<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FieldLink fleet</title>
<style>
  :root {
    color-scheme: light;
    --page: #f6f6f6; --surface-1: #ffffff; --surface-2: #f1f1f1; --border: #e2e2e2;
    --text-primary: #191919; --text-secondary: #666666;
    --series-1: #257de0; --grid: #e6e6e6;
    --good: #0aac23; --warning: #fbb315; --serious: #f18a59; --critical: #dc3c3d;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      color-scheme: dark;
      --page: #101010; --surface-1: #191919; --surface-2: #232323; --border: #333333;
      --text-primary: #efefef; --text-secondary: #9c9c9c;
      --series-1: #338ced; --grid: #2c2c2c;
    }
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--page); color: var(--text-primary);
    font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
  header { display: flex; flex-wrap: wrap; gap: 12px 20px; align-items: center;
    padding: 14px 20px; border-bottom: 1px solid var(--border); background: var(--surface-1); }
  h1 { font-size: 16px; margin: 0; font-weight: 650; }
  h2 { font-size: 15px; margin: 0; font-weight: 650; }
  h3 { font-size: 12px; margin: 0 0 6px; font-weight: 600; color: var(--text-secondary);
    text-transform: uppercase; letter-spacing: .04em; }
  .muted { color: var(--text-secondary); }
  .spacer { flex: 1; }
  main { padding: 16px 20px 40px; display: grid; gap: 16px; max-width: 1180px; margin: 0 auto; }
  .card { background: var(--surface-1); border: 1px solid var(--border); border-radius: 10px; padding: 16px; }
  .card-head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; margin-bottom: 12px; }
  .status { display: inline-flex; align-items: center; gap: 6px; padding: 2px 9px 2px 7px;
    border-radius: 999px; border: 1px solid var(--border); background: var(--surface-2);
    font-size: 12.5px; font-weight: 600; white-space: nowrap; }
  .dot { width: 9px; height: 9px; border-radius: 50%; flex: none; }
  .good .dot { background: var(--good); } .warning .dot { background: var(--warning); }
  .serious .dot { background: var(--serious); } .critical .dot { background: var(--critical); }
  .neutral .dot { background: var(--text-secondary); }
  .tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(128px, 1fr)); gap: 8px; }
  .tile { background: var(--surface-2); border-radius: 8px; padding: 9px 11px; min-width: 0; }
  .tile .k { font-size: 11.5px; color: var(--text-secondary); }
  .tile .v { font-size: 20px; font-weight: 650; font-variant-numeric: tabular-nums; white-space: nowrap; }
  .tile .s { font-size: 11.5px; color: var(--text-secondary); line-height: 1.35; }
  .cols { display: grid; grid-template-columns: minmax(0, 3fr) minmax(0, 2fr); gap: 16px; margin-top: 14px; }
  @media (max-width: 820px) { .cols { grid-template-columns: 1fr; } }
  .chart { position: relative; }
  .chart svg { display: block; width: 100%; height: 170px; }
  .tip { position: absolute; pointer-events: none; background: var(--surface-1); border: 1px solid var(--border);
    border-radius: 6px; padding: 6px 8px; font-size: 12px; box-shadow: 0 2px 8px rgba(0,0,0,.18);
    white-space: nowrap; display: none; z-index: 2; }
  .meter { height: 8px; border-radius: 4px; background: var(--surface-2); overflow: hidden; margin: 6px 0 4px; }
  .meter i { display: block; height: 100%; border-radius: 4px; background: var(--series-1); }
  ul.plain { list-style: none; margin: 0; padding: 0; }
  ul.plain li { padding: 3px 0; display: flex; gap: 8px; align-items: baseline; }
  .mark { flex: none; width: 1.1em; text-align: center; font-weight: 700; }
  .ok { color: var(--good); } .bad { color: var(--critical); }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
  table { border-collapse: collapse; width: 100%; font-size: 12.5px; font-variant-numeric: tabular-nums; }
  th, td { text-align: right; padding: 3px 8px; border-bottom: 1px solid var(--border); }
  th:first-child, td:first-child { text-align: left; }
  th { color: var(--text-secondary); font-weight: 600; }
  details summary { cursor: pointer; color: var(--text-secondary); font-size: 12.5px; margin-top: 8px; }
  input, button { font: inherit; color: inherit; background: var(--surface-2); border: 1px solid var(--border);
    border-radius: 6px; padding: 5px 9px; }
  button { cursor: pointer; }
  .empty { text-align: center; padding: 48px 16px; color: var(--text-secondary); }
  .section { margin-top: 12px; }
</style>
</head>
<body>
<header>
  <h1>FieldLink fleet</h1>
  <span id="canary" class="status neutral"><span class="dot"></span><span>ingest: checking</span></span>
  <span id="updated" class="muted"></span>
  <span class="spacer"></span>
  <form id="auth"><input id="token" type="password" placeholder="admin token" autocomplete="off" size="22">
    <button>Connect</button></form>
</header>
<main id="main"><div class="empty">Paste the fleet admin token to load devices.</div></main>
<script>
(function () {
  'use strict';
  var $ = function (id) { return document.getElementById(id); };
  var fromHash = /[#&]token=([^&]+)/.exec(location.hash);
  if (fromHash) { sessionStorage.setItem('fleet_token', decodeURIComponent(fromHash[1])); history.replaceState(null, '', location.pathname); }
  var token = sessionStorage.getItem('fleet_token') || '';
  var timer = null;
  var openTables = {};

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function num(x, d) { return x === null || x === undefined ? '–' : Number(x).toFixed(d === undefined ? 0 : d); }
  function age(s) {
    if (s === null || s === undefined) return 'never';
    if (s < 90) return Math.round(s) + ' s';
    if (s < 5400) return Math.round(s / 60) + ' min';
    return (s / 3600).toFixed(1) + ' h';
  }
  function ms(x) {
    if (x === null || x === undefined) return '–';
    if (x < 1000) return Math.round(x) + ' ms';
    if (x < 90000) return (x / 1000).toFixed(1) + ' s';
    return Math.round(x / 60000) + ' min';
  }
  function clock(t) { return new Date(t).toLocaleTimeString([], { hour12: false }); }
  function pct(x) { return x === null || x === undefined ? '–' : (x * 100).toFixed(1) + '%'; }
  function status(cls, label) {
    return '<span class="status ' + cls + '"><span class="dot"></span><span>' + esc(label) + '</span></span>';
  }
  function tile(k, v, s) {
    return '<div class="tile"><div class="k">' + esc(k) + '</div><div class="v">' + v + '</div>' +
      (s ? '<div class="s" title="' + esc(s) + '">' + esc(s) + '</div>' : '') + '</div>';
  }

  var VERDICTS = {
    healthy: ['good', 'Healthy'],
    never_seen: ['neutral', 'Never seen'],
    ingest_down: ['critical', 'Ingest down'],
    device_refused: ['serious', 'Device refused'],
    sim_not_enabled: ['serious', 'SIM not enabled'],
    sim_data_exhausted: ['critical', 'SIM out of data'],
    no_data_session: ['serious', 'No data session'],
    device_silent: ['critical', 'Device silent']
  };

  // Single-series line: temperature over the rolling window, in seq order.
  function chart(win, cfg, id) {
    if (!win.length) return '<div class="muted" style="padding:40px 0;text-align:center">No readings in the window yet.</div>';
    var W = 640, H = 170, L = 38, R = 10, T = 12, B = 22;
    var temps = win.map(function (e) { return e.temp_c; });
    var lo = Math.min.apply(null, temps.concat([cfg.temp_high_c])) - 1;
    var hi = Math.max.apply(null, temps.concat([cfg.temp_high_c])) + 1;
    var x = function (i) { return win.length === 1 ? (L + W - R) / 2 : L + (W - L - R) * i / (win.length - 1); };
    var y = function (v) { return T + (H - T - B) * (1 - (v - lo) / (hi - lo)); };
    var d = win.map(function (e, i) { return (i ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(e.temp_c).toFixed(1); }).join(' ');
    var ty = y(cfg.temp_high_c);
    var last = win[win.length - 1];
    var s = '<svg viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none" data-chart="' + esc(id) + '" role="img" ' +
      'aria-label="Temperature for the last ' + win.length + ' readings">';
    [lo + 1, (lo + hi) / 2, hi - 1].forEach(function (v) {
      s += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(v) + '" y2="' + y(v) + '" stroke="var(--grid)" stroke-width="1"/>' +
        '<text x="' + (L - 6) + '" y="' + (y(v) + 4) + '" text-anchor="end" font-size="11" fill="var(--text-secondary)">' + v.toFixed(0) + '°</text>';
    });
    s += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + ty + '" y2="' + ty + '" stroke="var(--text-secondary)" stroke-width="1" stroke-dasharray="4 4"/>' +
      '<text x="' + (W - R) + '" y="' + (ty - 5) + '" text-anchor="end" font-size="11" fill="var(--text-secondary)">alert above ' + cfg.temp_high_c + ' °C</text>';
    s += '<path d="' + d + '" fill="none" stroke="var(--series-1)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>';
    s += '<circle cx="' + x(win.length - 1) + '" cy="' + y(last.temp_c) + '" r="4" fill="var(--series-1)" stroke="var(--surface-1)" stroke-width="2"/>';
    s += '<text x="' + L + '" y="' + (H - 5) + '" font-size="11" fill="var(--text-secondary)">seq ' + win[0].seq + '</text>' +
      '<text x="' + (W - R) + '" y="' + (H - 5) + '" text-anchor="end" font-size="11" fill="var(--text-secondary)">seq ' + last.seq + '</text>';
    s += '<line class="xh" y1="' + T + '" y2="' + (H - B) + '" stroke="var(--text-secondary)" stroke-width="1" visibility="hidden"/>';
    return s + '</svg><div class="tip"></div>';
  }

  function bindCharts(byId) {
    Array.prototype.forEach.call(document.querySelectorAll('svg[data-chart]'), function (svg) {
      var win = byId[svg.getAttribute('data-chart')];
      var tip = svg.parentNode.querySelector('.tip');
      var xh = svg.querySelector('.xh');
      var L = 38, R = 10, W = 640;
      svg.addEventListener('mousemove', function (ev) {
        var box = svg.getBoundingClientRect();
        var vx = (ev.clientX - box.left) / box.width * W;
        var i = win.length === 1 ? 0 : Math.round((vx - L) / (W - L - R) * (win.length - 1));
        i = Math.max(0, Math.min(win.length - 1, i));
        var e = win[i];
        var px = win.length === 1 ? (L + W - R) / 2 : L + (W - L - R) * i / (win.length - 1);
        xh.setAttribute('x1', px); xh.setAttribute('x2', px); xh.setAttribute('visibility', 'visible');
        var extra = [];
        if (e.on_mains !== undefined) extra.push(e.on_mains ? 'mains' : 'battery');
        if (e.humidity_pct !== undefined) extra.push(num(e.humidity_pct, 1) + '% RH');
        if (e.pressure_hpa !== undefined) extra.push(num(e.pressure_hpa, 1) + ' hPa');
        tip.innerHTML = '<b>' + e.temp_c.toFixed(2) + ' °C</b> · seq ' + e.seq + '<br>' +
          [clock(e.ts)].concat(extra, ['lag ' + ms(e.lag_ms)]).join(' · ');
        tip.style.display = 'block';
        var left = px / W * box.width + 12;
        if (left + tip.offsetWidth > box.width) left = px / W * box.width - tip.offsetWidth - 12;
        tip.style.left = left + 'px'; tip.style.top = '8px';
      });
      svg.addEventListener('mouseleave', function () { tip.style.display = 'none'; xh.setAttribute('visibility', 'hidden'); });
    });
  }

  function simPanel(d) {
    var sim = d.sim;
    if (!sim) return '<h3>SIM</h3><div class="muted">' + esc(d.sim_error || 'No SIM data.') + '</div>';
    var ok = sim.status === 'enabled';
    var h = '<h3>SIM · connectivity health</h3><div style="display:flex;flex-wrap:wrap;gap:6px">' +
      status(ok ? 'good' : 'serious', 'SIM ' + sim.status) +
      status(sim.live_data_session === 'connected' ? 'good' : sim.live_data_session === 'disconnected' ? 'serious' : 'neutral',
        'data session ' + sim.live_data_session) + '</div>';
    if (sim.consumed_mb !== null) {
      var has = sim.limit_mb !== null;
      h += '<div class="section">' + sim.consumed_mb.toFixed(2) + ' MB used' +
        (has ? ' of ' + sim.limit_mb.toFixed(0) + ' MB limit (' + sim.used_pct + '%)' : ' · no data limit set') + '</div>';
      if (has) h += '<div class="meter"><i style="width:' + Math.min(100, sim.used_pct) + '%"></i></div>';
    }
    h += '<div class="muted mono">' + esc([sim.sim_type, sim.iccid_tail ? 'ICCID …' + sim.iccid_tail : null,
      sim.plmn ? 'PLMN ' + sim.plmn : null].filter(Boolean).join(' · ')) + '</div>';
    return h;
  }

  function eventLine(e) {
    var d = e.detail || {};
    var text = e.type.replace(/_/g, ' ');
    if (d.alert) text += ': ' + String(d.alert).replace(/_/g, ' ');
    if (e.type === 'gap_detected') text += ' (seq ' + d.from + '–' + d.to + ')';
    if (e.type === 'device_offline' && d.silent_s !== null) text += ' after ' + age(d.silent_s) + ' of silence';
    if (e.type === 'device_online' && d.offline_s !== null && d.offline_s !== undefined) text += ' after ' + age(d.offline_s) + ' offline';
    var bad = e.type === 'alert_raised' || e.type === 'device_offline' || e.type === 'clock_suspect';
    return '<li><span class="mono muted">' + clock(e.at_ms) + '</span><span>' + (bad ? '▲ ' : '') + esc(text) + '</span></li>';
  }

  function card(d, cfg) {
    var s = d.summary, v = VERDICTS[d.diagnosis.verdict] || ['neutral', d.diagnosis.verdict];
    var r = s.latest, id = d.device.device_id;
    var h = '<section class="card"><div class="card-head"><h2>' + esc(id) + '</h2>' +
      (d.device.label ? '<span class="muted">' + esc(d.device.label) + '</span>' : '') +
      status(v[0], v[1]) + (d.device.enabled ? '' : status('serious', 'disabled in registry')) +
      s.alerts_active.map(function (a) { return status('critical', 'alert: ' + a.replace(/_/g, ' ')); }).join('') +
      '</div>';
    // Sensor tiles exist only when the latest reading carries the field: a
    // device without that sensor would otherwise keep a permanent dash.
    var tiles =
      tile('Temperature', r ? r.temp_c.toFixed(1) + ' °C' : '–', s.window.count ? num(s.window.temp_min_c, 1) + ' to ' + num(s.window.temp_max_c, 1) + ' in window' : '');
    if (r && (r.on_mains !== undefined || r.current_ma !== undefined)) {
      tiles += tile('Power', r.on_mains !== undefined ? (r.on_mains ? 'Mains' : 'Battery') : '–', r.current_ma !== undefined ? num(r.current_ma) + ' mA' : '');
    }
    if (r && (r.battery_pct !== undefined || r.voltage_mv !== undefined)) {
      tiles += tile('Battery', r.battery_pct !== undefined ? num(r.battery_pct) + '%' : '–', r.voltage_mv !== undefined ? (r.voltage_mv / 1000).toFixed(2) + ' V' : '');
    }
    if (r && r.humidity_pct !== undefined) tiles += tile('Humidity', num(r.humidity_pct, 1) + '%', '');
    if (r && r.pressure_hpa !== undefined) tiles += tile('Pressure', num(r.pressure_hpa, 1) + ' hPa', '');
    h += '<div class="tiles">' + tiles +
      tile('Last seen', age(s.staleness_s) + (s.staleness_s === null ? '' : ' ago'), 'seq ' + s.max_seq) +
      tile('Readings / min', String(s.rate.readings_last_min), 'last full minute · avg ' + num(s.rate.readings_per_min_avg, 1)) +
      tile('Ingest lag p50', ms(s.window.lag_p50_ms), 'p95 ' + ms(s.window.lag_p95_ms) + ' · max ' + ms(s.window.lag_max_ms)) +
      tile('Duplicates', pct(s.duplicate_rate), s.counters.duplicate + ' of ' + (s.counters.accepted + s.counters.duplicate)) +
      tile('Delivered', pct(s.delivery_rate), s.gaps_open + ' gaps · ' + s.counters.lost + ' lost · ' + s.counters.late + ' late') +
      '</div>';
    // Table columns follow the same rule against the whole window: any reading
    // carrying the field keeps its column (the rest of its rows show '–').
    var showPower = d.window.some(function (e) { return e.on_mains !== undefined; });
    var showHumidity = d.window.some(function (e) { return e.humidity_pct !== undefined; });
    var showPressure = d.window.some(function (e) { return e.pressure_hpa !== undefined; });
    h += '<div class="cols"><div><h3>Temperature · last ' + d.window.length + ' readings</h3><div class="chart">' + chart(d.window, cfg, id) + '</div>' +
      '<details data-table="' + esc(id) + '"' + (openTables[id] ? ' open' : '') + '><summary>Readings table</summary><table><thead><tr><th>seq</th><th>time</th><th>°C</th>' +
      (showPower ? '<th>power</th>' : '') + (showHumidity ? '<th>humidity</th>' : '') + (showPressure ? '<th>pressure</th>' : '') +
      '<th>lag</th></tr></thead><tbody>' +
      d.window.slice().reverse().map(function (e) {
        return '<tr><td>' + e.seq + '</td><td>' + clock(e.ts) + '</td><td>' + e.temp_c.toFixed(2) + '</td>' +
          (showPower ? '<td>' + (e.on_mains === undefined ? '–' : (e.on_mains ? 'mains' : 'battery')) + '</td>' : '') +
          (showHumidity ? '<td>' + (e.humidity_pct === undefined ? '–' : num(e.humidity_pct, 1) + '%') + '</td>' : '') +
          (showPressure ? '<td>' + (e.pressure_hpa === undefined ? '–' : num(e.pressure_hpa, 1) + ' hPa') + '</td>' : '') +
          '<td>' + ms(e.lag_ms) + '</td></tr>';
      }).join('') + '</tbody></table></details></div>';
    h += '<div>' + simPanel(d) + '<div class="section"><h3>Diagnosis · ' + esc(d.diagnosis.layer === 'none' ? 'no fault' : d.diagnosis.layer + ' layer') + '</h3><div>' + esc(d.diagnosis.summary) + '</div>' +
      '<ul class="plain section">' + d.diagnosis.evidence.map(function (e) {
        return '<li><span class="mark ' + (e.ok ? 'ok' : 'bad') + '">' + (e.ok ? '✓' : '✗') + '</span><span><span class="mono">' + esc(e.check) + '</span> ' + esc(e.detail) + '</span></li>';
      }).join('') + d.diagnosis.warnings.map(function (w) {
        return '<li><span class="mark">!</span><span>' + esc(w) + '</span></li>';
      }).join('') + '</ul></div>' +
      '<div class="section"><h3>Recent events</h3><ul class="plain">' +
      (d.events.length ? d.events.slice().reverse().map(eventLine).join('') : '<li class="muted">None yet.</li>') + '</ul></div>' +
      '<div class="section muted mono">key ' + esc(s.kid || '–') + '/gen ' + esc(s.key_gen === null ? '–' : s.key_gen) +
      ' · seq epoch ' + esc(s.epoch) +
      (s.clock.skew_ms === null ? '' : ' · clock skew ' + ms(Math.abs(s.clock.skew_ms)) + (s.clock.suspect ? ' (corrected)' : '')) + '</div></div></div></section>';
    return h;
  }

  function render(data) {
    var c = data.canary, el = $('canary');
    var notRun = !c || c.ran === false;
    el.className = 'status ' + (notRun ? 'neutral' : (c.ok ? 'good' : 'critical'));
    el.lastChild.textContent = notRun ? 'ingest: not probed' : (c.ok ? 'ingest OK · ' + c.latency_ms + ' ms' : 'ingest FAILING');
    el.title = c ? c.detail : '';
    $('updated').textContent = 'updated ' + clock(data.at_ms);
    Array.prototype.forEach.call(document.querySelectorAll('details[data-table]'), function (d) {
      openTables[d.getAttribute('data-table')] = d.open;
    });
    if (document.querySelector('.tip[style*="block"]')) return; // do not redraw under the cursor
    var byId = {};
    data.devices.forEach(function (d) { byId[d.device.device_id] = d.window; });
    $('main').innerHTML = data.devices.length
      ? data.devices.map(function (d) { return card(d, data.config); }).join('')
      : '<div class="empty">No devices registered yet. Provision one: POST /v1/devices/&lt;id&gt;/provision</div>';
    bindCharts(byId);
  }

  function tick() {
    fetch('/v1/fleet', { headers: { authorization: 'Bearer ' + token } }).then(function (res) {
      if (res.status === 401) { stop(); $('main').innerHTML = '<div class="empty">That token was not accepted.</div>'; return null; }
      return res.json();
    }).then(function (data) { if (data && data.ok) render(data); }).catch(function (err) {
      $('updated').textContent = 'fleet-api unreachable: ' + err.message;
    });
  }
  function stop() { if (timer) clearInterval(timer); timer = null; }
  function start() { stop(); if (!token) return; $('auth').style.display = 'none'; tick(); timer = setInterval(tick, 2000); }

  $('auth').addEventListener('submit', function (ev) {
    ev.preventDefault();
    token = $('token').value.trim();
    sessionStorage.setItem('fleet_token', token);
    start();
  });
  start();
})();
</script>
</body>
</html>
`;
