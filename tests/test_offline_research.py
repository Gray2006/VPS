from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from quantlab.crypto.attribution import audit_fills
from quantlab.crypto.backtest import optimize, run_backtest
from quantlab.crypto.research import WARMUP, _ranks, replay, screen

ROOT = Path(__file__).resolve().parents[1]
WIDTH = 3_600_000
T0 = 1_700_000_000_000


def hist(n=170, identical=False):
    data = {}
    for symbol, rate in [("BTCUSDT", .001), ("A", .003), ("B", -.001)]:
        rows = []
        last = 100.
        for i in range(n):
            op = last * (1.007 if i % 2 else .997)
            c = op * (1 + (.001 if identical else rate))
            rows.append({"t": T0 + WIDTH * i, "o": op, "h": max(op, c) * 1.02,
                         "l": min(op, c) * .98, "c": c, "v": 1000.})
            last = c
        data[symbol] = rows
    return data


def run(history, **kwargs):
    args = {"as_of_ms": T0 + WIDTH * len(history["A"]), "initial": 1000.,
            "allow_short": False, "weights": {"mom60": 1.},
            "params": {"take_profit": .03}}
    return replay(history, **(args | kwargs))


def test_causal_trace_accounting_and_prefix_invariance():
    h = hist()
    result = run(h)
    assert result["trades"]
    assert result == run(dict(reversed(list(h.items()))))
    assert result["trades"][0]["execution_ts_ms"] == T0 + WIDTH * (WARMUP + 1)
    for fill in result["trades"]:
        i = (fill["execution_ts_ms"] - T0) // WIDTH
        assert fill["signal_ts_ms"] + 1 == fill["execution_ts_ms"]
        assert fill["reference_price"] == h[fill["symbol"]][i]["o"]
    ledger = result["ledger"]
    assert ledger["fee_per_fill_notional"] == pytest.approx(.001)
    assert ledger["net"] == pytest.approx(result["final_equity"] - 1000.)
    assert result["summary"]["fee_ratio"] == pytest.approx(ledger["fees"] / 1000.)
    assert abs(ledger["reconciliation_error"]) < 1e-8
    cut = 100
    prefix = run({s: rows[:cut] for s, rows in h.items()})
    assert prefix["equity"] == result["equity"][:len(prefix["equity"])]
    assert prefix["trades"] == [t for t in result["trades"] if t["execution_ts_ms"] < T0 + cut * WIDTH]


def test_equal_factors_not_artificial_edge():
    assert _ranks({"a": 0, "b": 0, "c": 1}) == {"a": .25, "b": .25, "c": 1.}
    assert run(hist(identical=True))["trades"] == []


@pytest.mark.parametrize("change", ["unfinished", "gap", "duplicate", "mismatch", "ohlc", "nan"])
def test_invalid_snapshot_rejected(change):
    h = hist()
    if change == "unfinished":
        with pytest.raises(ValueError, match="unfinished"):
            run(h, as_of_ms=T0 + 169 * WIDTH)
        return
    if change == "gap":
        h["A"].pop(80)
    if change == "duplicate":
        h["A"][80] = h["A"][79].copy()
    if change == "mismatch":
        h["A"].pop()
    if change == "ohlc":
        h["A"][80]["l"] = h["A"][80]["h"] * 2
    if change == "nan":
        h["A"][80]["c"] = float("nan")
    with pytest.raises(ValueError):
        run(h)


@pytest.mark.parametrize("kwargs", [{"leverage": 2}, {"scalp": True}, {"params": {"dca_max": 1}},
                                     {"allow_short": True}, {"weights": {"fake": 1}}])
def test_unsupported_fails_closed(kwargs):
    with pytest.raises(ValueError):
        run(hist(), **kwargs)


def test_funding_explicit_and_accounted():
    h = hist()
    for b in h["BTCUSDT"]:
        i = (b["t"] - T0) // WIDTH
        px = 100 * .995 ** i
        b.update(o=px, c=px, h=px * 1.02, l=px * .98)
    r = run(h, allow_short=True, funding_rate_per_bar=.0002, strict_regime=False)
    assert r["trades"]
    assert r["ledger"]["funding_paid"] != 0
    assert r["ledger"]["net"] == pytest.approx(r["final_equity"] - 1000)


def test_holdout_mutation_cannot_change_training_selection():
    h = hist()
    cut = 120
    opts = {"bar": "1h", "as_of_ms": T0 + len(h["A"]) * WIDTH, "train_end_ms": T0 + cut * WIDTH,
                "grid": {"take_profit": [.03, .07]}, "initial": 1000., "weights": {"mom60": 1.}, "allow_short": False}
    a = screen(h, **opts)
    assert a["best"] is not None and a["holdout"] is not None
    h["A"][cut]["c"] *= .99
    h["A"][cut]["l"] = min(h["A"][cut]["l"], h["A"][cut]["c"])
    b = screen(h, **opts)
    assert a["training_candidates"] == b["training_candidates"]
    assert a["train_sha256"] == b["train_sha256"]
    assert a["best"] == b["best"]
    assert a["holdout_sha256"] != b["holdout_sha256"]
    assert a["holdout"]["base"]["assumptions"]["fee_rate"] * 2 == a["holdout"]["stress"]["assumptions"]["fee_rate"]
    first = a["holdout"]["base"]["equity"][0]
    assert first["equity"] == 1000.
    assert first["ts"] == (T0 + cut * WIDTH - 1) / 1000


def test_wrapper_frozen_source_and_no_unrequested_network():
    h = hist()
    assert not run_backtest(list(h), history=h)["ok"]
    assert not run_backtest(["A", "B"], history=h, as_of_ms=T0+170*WIDTH)["ok"]
    assert run_backtest(list(h), history=h, as_of_ms=T0+170*WIDTH)["ok"]
    assert not optimize(list(h))["ok"]


def test_cli_and_demo(tmp_path):
    h = hist()
    file = tmp_path / "history.json"
    file.write_text(json.dumps(h))
    result = subprocess.run([sys.executable, "-m", "quantlab.crypto.backtest", "--history", str(file),
                             "--as-of-ms", str(T0+170*WIDTH)], cwd=ROOT, env={"PYTHONPATH": str(ROOT / "src")},
                            capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)["schema"] == "vps.offline-replay/1"
    demo = subprocess.run([sys.executable, str(ROOT/"examples/sim_backtest.py")], capture_output=True, encoding="utf-8", check=True)
    assert "next_open" in demo.stdout and "合成数据" in demo.stdout


def sample_fills():
    spec = {s: {"type": "linear", "settle_ccy": "USDT", "ctval_unit": "base", "ctVal": .1}
            for s in ("XAU-USDT-SWAP", "A")}
    rows = [{"instId": s, "tradeId": str(i), "ordId": str(i), "clOrdId": "S123", "ts": T0 + i * WIDTH,
             "fillPx": 100, "fillSz": 10, "fillPnl": gross, "fee": fee, "feeCcy": "USDT", "pnlCcy": "USDT"}
            for i, (s, gross, fee) in enumerate([("XAU-USDT-SWAP", 0, -.05), ("XAU-USDT-SWAP", 1, -.05),
                                               ("A", -1, -.05), ("A", 0, .02)])]
    return rows, spec, {"1": {"module": "trend", "source": "local-decision-export"}}


def test_audit_unknown_not_heuristic_fee_denominator_and_reconciliation():
    rows, spec, prov = sample_fills()
    r = audit_fills(rows, spec, prov, initial_equity=100)
    assert r["by_module"]["unknown"]["n"] == 3
    assert r["by_module"]["trend"]["n"] == 1
    assert "macro" not in r["by_module"] and "auto_short" not in r["by_module"]
    assert r["total"]["notional"] == 400
    assert r["total"]["net"] == pytest.approx(-.13)
    assert r["total"]["fee_per_fill_notional"] == pytest.approx(.13/400)
    assert r["turnover_over_initial_equity"] == 4.
    assert r["concentration"]["positive_net_share"]["XAU-USDT-SWAP"] == 1.
    assert r["cost_stress"]["double_observed_fee_expenses_net"] == pytest.approx(-.28)
    assert r["reconciliation"]["module_net_error"] == pytest.approx(0)


@pytest.mark.parametrize("change", ["currency", "contract", "duplicate", "pnl"])
def test_audit_refuses_unsafe_assumptions(change):
    rows, spec, prov = sample_fills()
    if change == "currency":
        rows[0]["feeCcy"] = "BTC"
    if change == "contract":
        del spec["XAU-USDT-SWAP"]
    if change == "duplicate":
        rows.append(rows[0].copy())
    if change == "pnl":
        del rows[0]["fillPnl"]
    with pytest.raises((ValueError, KeyError)):
        audit_fills(rows, spec, prov)


def test_audit_cli(tmp_path):
    rows, spec, prov = sample_fills()
    args = []
    for key, data in [("fills", rows), ("contracts", spec), ("provenance", prov)]:
        path = tmp_path / f"{key}.json"
        path.write_text(json.dumps(data))
        args += [f"--{key}-file", str(path)]
    result = subprocess.run([sys.executable, str(ROOT/"scripts/audit.py"), *args],
                            capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)["schema"] == "vps.fill-attribution/1"


def test_autotune_is_report_only(tmp_path):
    from quantlab.crypto import autotune

    assert not autotune.run()["ok"]
    assert not autotune.run(force=True)["ok"]
    assert not autotune.run(apply=True)["ok"]
    assert not autotune.apply_to_engine({"ok": True, "adopted": True})["ok"]
    h = hist()
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(h))
    result = subprocess.run([sys.executable, "-m", "quantlab.crypto.autotune", "--history", str(path),
                             "--as-of-ms", str(T0+170*WIDTH), "--train-end-ms", str(T0+120*WIDTH), "--bar", "1h"],
                            cwd=ROOT, env={"PYTHONPATH": str(ROOT / "src")},
                            capture_output=True, text=True, check=True)
    data = json.loads(result.stdout)
    assert data["selection_scope"] == "training_only"
    assert not data["adopted"] and not data["automatic_deployment"]
