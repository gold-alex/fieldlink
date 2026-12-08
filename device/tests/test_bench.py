"""The arithmetic of the benchmark report, checked on hand-made raw data."""

import json

import pytest

from fieldlink import bench


def test_percentile_is_nearest_rank():
    values = [float(v) for v in range(1, 101)]
    assert bench.percentile(values, 50) == 50
    assert bench.percentile(values, 95) == 95
    assert bench.percentile(values, 99) == 99
    assert bench.percentile([3.0, 9.0], 50) == 3.0
    assert bench.percentile([7.0], 99) == 7.0
    assert bench.percentile([], 50) is None


def write_run(tmp_path, requests, sims=(), **meta):
    run = tmp_path / "run"
    run.mkdir()
    base = {
        "run_id": "t",
        "kind": "run",
        "path": "cellular-router",
        "started": "a",
        "finished": "b",
        "operator_notes": {"rat": "LTE"},
    }
    (run / "meta.json").write_text(json.dumps({**base, **meta}))
    (run / "requests.jsonl").write_text("".join(json.dumps(r) + "\n" for r in requests))
    (run / "sim.jsonl").write_text("".join(json.dumps(s) + "\n" for s in sims))
    return run


def request(cell, mode, batch, i, up, down, ms, ok=True, **extra):
    return {
        "cell": cell,
        "mode": mode,
        "batch": batch,
        "i": i,
        "ok": ok,
        "status": 200 if ok else 503,
        "body_bytes": 100 * batch,
        "wire_up": up,
        "wire_down": down,
        "t_total_ms": ms,
        "t_tls_ms": 40.0 if mode != "keepalive" else None,
        "new_connection": mode != "keepalive",
        "session_reused": mode == "resume",
        "retried": False,
        **extra,
    }


def test_summary_from_raw_rows(tmp_path):
    rows = [request("fresh-b1", "fresh", 1, i, 2000, 6000, 100.0 + i) for i in range(100)]
    rows.append(request("fresh-b1", "fresh", 1, 100, 0, 0, 0, ok=False))
    rows.append(
        {
            "cell": "fresh-b1",
            "mode": "fresh",
            "batch": 1,
            "i": None,
            "kind": "cell_totals",
            "lifetime_up": 200_000,
            "lifetime_down": 600_000,
            "connections_opened": 101,
            "failures": 1,
        }
    )
    rows += [request("keepalive-b10", "keepalive", 10, i, 1500, 500, 50.0) for i in range(10)]
    sims = [
        {"t": "t0", "label": "start", "consumed_mb": 10.0},
        {"t": "t1", "label": "before:fresh-b1", "consumed_mb": 10.0},
        {"t": "t2", "label": "after:fresh-b1", "consumed_mb": 10.6},
        {"t": "t3", "label": "settle", "consumed_mb": 11.0},
    ]
    summary = bench.summarize_run(write_run(tmp_path, rows, sims))

    fresh, keep = summary["cells"]
    assert (fresh["requests"], fresh["ok"], fresh["failed"]) == (101, 100, 1)
    assert fresh["bytes_total_mean"] == 8000 and fresh["bytes_per_reading_mean"] == 8000
    assert fresh["payload_share"] == 0.0125
    assert fresh["latency_ms"] == {
        "n": 100,
        "min": 100.0,
        "p50": 149.0,
        "p95": 194.0,
        "p99": 198.0,
        "max": 199.0,
    }
    assert fresh["sim_delta_mb_immediate"] == 0.6

    assert keep["bytes_per_reading_mean"] == 200.0
    assert keep["latency_ms"]["p99"] is None  # ten samples do not have a 99th percentile worth the name

    assert summary["device_bytes_total"] == 800_000
    assert summary["sim"]["delta_mb"] == 1.0
    assert summary["sim_to_device_ratio"] == 1.25


def test_cost_projection_arithmetic():
    cells = [
        {"cell": "keepalive-b1", "mode": "keepalive", "batch": 1, "bytes_total_mean": 1000.0},
        {"cell": "keepalive-b10", "mode": "keepalive", "batch": 10, "bytes_total_mean": 3000.0},
    ]
    rows = bench.cost_table(cells, usd_per_mb=0.01, overhead_ratio=1.2)
    assert {r["cell"] for r in rows} == {"keepalive-b1"}  # only one-reading-per-report cells are projected
    minute = next(r for r in rows if r["interval_s"] == 60)
    # 43,200 reports x 1000 B x 1.2 = 51.84 MB
    assert minute["reports_per_month"] == 43_200
    assert minute["mb_per_month"] == 51.84
    assert minute["usd_per_month"] == 0.5184
    assert all(r["usd_per_month"] is None for r in bench.cost_table(cells, None, 1.0))


def test_probe_summary_counts_survivals(tmp_path):
    rows = []
    for trial, survived in enumerate([True, True, False]):
        rows.append(
            request(
                "idle-60s",
                "keepalive",
                1,
                trial,
                2000,
                6000,
                150.0,
                gap_s=60.0,
                phase="open",
                new_connection=True,
            )
        )
        rows.append(
            request(
                "idle-60s",
                "keepalive",
                1,
                trial,
                400,
                200,
                60.0,
                gap_s=60.0,
                phase="after_idle",
                new_connection=not survived,
                retried=not survived,
            )
        )
    cell = bench.summarize_run(write_run(tmp_path, rows, kind="probe"))["cells"][0]
    assert (cell["gap_s"], cell["trials"], cell["survived"]) == (60.0, 3, 2)


def test_report_marks_missing_ground_truth_and_non_cellular_runs(tmp_path):
    rows = [request("fresh-b1", "fresh", 1, i, 2000, 6000, 100.0) for i in range(5)]
    run = write_run(tmp_path, rows, path="NOT-CELLULAR (harness exercise only; not a result)")
    summary = bench.summarize_run(run)
    text = bench.render_markdown(summary, bench.cost_table(summary["cells"], None, 1.0), None, None, 1.0)
    assert "NOT-CELLULAR" in text
    assert "no ground truth" in text
    assert "no dollar figures" in text
    assert "n/a (n < 100)" in text


def test_a_rate_without_a_source_is_refused(tmp_path):
    import argparse

    args = argparse.Namespace(
        run_dirs=[str(tmp_path)], usd_per_mb=0.01, rate_source=None, overhead_ratio=None
    )
    with pytest.raises(ValueError, match="rate-source"):
        bench.cmd_report(args)
