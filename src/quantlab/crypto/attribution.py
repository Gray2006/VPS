"""Offline fill attribution: explicit linear USDT contract specs and order provenance."""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timezone

from .research import digest, number


def audit_fills(fills, contract_specs, provenance=None, *, initial_equity=None):
    """Imported signed fee is negative expense; gross is exchange-reported fillPnl.

    Provenance maps exact ordId to a declared source module (not authenticated).
    Unknown is not relabeled by instrument, order prefix, or size. Fees and PnL
    must share USDT units, and ctVal must represent *base units* per contract.
    """
    provenance = provenance or {}
    if initial_equity is not None:
        initial_equity = number(initial_equity, "initial_equity", 1e-12)
    if not isinstance(fills, list) or not fills or len(fills) > 250000:
        raise ValueError("need 1..250000 exported fills")
    rows, seen = [], set()
    for f in fills:
        inst = f["instId"]
        spec = contract_specs.get(inst)
        if not spec or spec.get("type") != "linear" or spec.get("settle_ccy") != "USDT" or spec.get("ctval_unit") != "base":
            raise ValueError(f"{inst}: explicit linear USDT/base contract specification required")
        if f.get("feeCcy") != "USDT" or f.get("pnlCcy") != "USDT":
            raise ValueError(f"{inst}: fee and pnl currency must be explicitly USDT")
        ident = (inst, str(f["tradeId"] or ""))
        if not ident[1] or ident in seen:
            raise ValueError("missing or duplicate fill identifier")
        seen.add(ident)
        raw_ts = f["ts"]
        if not (type(raw_ts) is int or (type(raw_ts) is str and raw_ts.isascii() and raw_ts.isdigit())):
            raise ValueError("timestamp must be exact integer UTC milliseconds")
        ts = int(raw_ts)
        if ts <= 0 or ts > 253402300799999:
            raise ValueError("invalid timestamp")
        px = number(f["fillPx"], "fill price", 1e-12)
        sz = number(f["fillSz"], "fill qty", 1e-12)
        ctval = number(spec["ctVal"], "contract value", 1e-12)
        gross = number(f["fillPnl"], "gross PnL", -1e15, 1e15)
        fee = number(f["fee"], "signed fee", -1e15, 1e15)
        order_id = str(f.get("ordId") or "")
        source = provenance.get(order_id) if order_id else None
        if source is not None and (not isinstance(source, dict) or not source.get("module") or not source.get("source")):
            raise ValueError("provenance requires module and source")
        module = source["module"] if source else "unknown"
        if not isinstance(module, str) or not module:
            raise ValueError("invalid module")
        rows.append({"identity": ident, "ts": ts, "instrument": inst, "module": module,
                     "attribution": "declared_order_mapping" if source else "unknown",
                     "order_id": order_id, "declared_source": source["source"] if source else None,
                     "gross": gross, "fee_signed": fee, "notional": px * sz * ctval})
    rows.sort(key=lambda r: (r["ts"], r["identity"]))

    def total(items):
        gross = math.fsum(r["gross"] for r in items)
        fee = math.fsum(r["fee_signed"] for r in items)
        notion = math.fsum(r["notional"] for r in items)
        return {"n": len(items), "gross": gross, "fee": fee, "net": gross + fee,
                "notional": notion, "gross_per_fill_notional": gross / notion if notion else None,
                "fee_per_fill_notional": -fee / notion if notion else None,
                "net_per_fill_notional": (gross + fee) / notion if notion else None}

    def group(key):
        acc = defaultdict(list)
        for row in rows:
            acc[key(row)].append(row)
        return {k: total(v) for k, v in sorted(acc.items())}

    def week(r):
        year, wk, _ = datetime.fromtimestamp(r["ts"] / 1000, tz=timezone.utc).isocalendar()
        return f"{year}-W{wk:02d}"

    overall = total(rows)
    by_inst = group(lambda r: r["instrument"])
    by_module = group(lambda r: r["module"])
    pos_net = sum(max(v["net"], 0) for v in by_inst.values())
    unknown = by_module.get("unknown", {"n": 0, "notional": 0})
    return {"schema": "vps.fill-attribution/1", "input_sha256": digest({
                "fills": fills, "specs": contract_specs, "provenance": provenance, "initial_equity": initial_equity}),
            "n_fills": len(rows), "initial_equity": initial_equity, "total": overall, "by_inst": by_inst, "by_module": by_module,
            "by_week": group(week), "unknown_fill_share": unknown["n"] / len(rows),
            "unknown_notional_share": unknown["notional"] / overall["notional"],
            "turnover_over_initial_equity": overall["notional"] / initial_equity if initial_equity else None,
            "concentration": {"positive_net_share": {k: max(v["net"], 0) / pos_net if pos_net else None
                                                     for k,v in by_inst.items()},
                              "leave_one_instrument_out_net": {k: overall["net"] - v["net"] for k,v in by_inst.items()},
                              "interpretation": "accounting subtraction, not strategy rerun"},
            "cost_stress": {"double_observed_fee_expenses_net": overall["net"] + math.fsum(
                                min(r["fee_signed"], 0) for r in rows),
                            "interpretation": "fee expense sensitivity only, not a replay"},
            "reconciliation": {"module_net_error": overall["net"] - math.fsum(v["net"] for v in by_module.values()),
                               "instrument_net_error": overall["net"] - math.fsum(v["net"] for v in by_inst.values())},
            "limitations": ["fill-level realized amounts only; funding, balance adjustments and open PnL absent",
                            "contract specs and order mappings supplied by caller, not authenticated",
                            "no manual-order inference; unknown remains unknown",
                            "not an account return; all-fill denominator compares against per-fill costs, not round trip"],
            "rows": rows}
