"""Offline training-only parameter screening. No engine writes or online fetches.

The historical autotuner fitted and re-used the same data and could automatically
write outcomes into the engine. Research results are now reports only; deployment
is deliberately outside this module.
"""
from __future__ import annotations

from .backtest import optimize

GRID = {"stop_loss": [.03, .05, .08], "trailing_gap": [.03, .05],
        "per_position_pct": [.10, .15]}


def run(pool: list[str] | None = None, bar: str = "1d", force: bool = False,
        dry: bool = True, on_progress=None, apply: bool = False, *,
        history: dict | None = None, as_of_ms: int | None = None,
        train_end_ms: int | None = None) -> dict:
    if force or apply or not dry:
        return {"ok": False, "reason": "automatic adoption disabled; offline reports only",
                "adopted": False, "automatic_deployment": False}
    if history is None:
        return {"ok": False, "reason": "frozen offline history required",
                "adopted": False, "automatic_deployment": False}
    result = optimize(pool or list(history), bar=bar, history=history, as_of_ms=as_of_ms,
                      train_end_ms=train_end_ms, grid=GRID)
    result["adopted"] = False
    result["automatic_deployment"] = False
    if on_progress and result["ok"]:
        n = result["n_combos"]
        on_progress(n, n)
    return result


def apply_to_engine(result: dict, account: str = "crypto") -> dict:
    """Legacy call name retained; engine writes are deliberately disabled."""
    return {"ok": False, "reason": "automatic application disabled", "automatic_deployment": False}


def main() -> int:
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description="VPS frozen offline train/holdout research")
    parser.add_argument("--history", required=True, type=Path)
    parser.add_argument("--as-of-ms", required=True, type=int)
    parser.add_argument("--train-end-ms", required=True, type=int)
    parser.add_argument("--bar", default="1d")
    parser.add_argument("--json", type=Path)
    parser.add_argument("--dry", action="store_true", help="retained for compatibility; always read-only")
    args = parser.parse_args()
    try:
        history = json.loads(args.history.read_text(encoding="utf-8"))
        result = run(bar=args.bar, history=history, as_of_ms=args.as_of_ms,
                     train_end_ms=args.train_end_ms)
        output = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
        if args.json:
            args.json.write_text(output + "\n", encoding="utf-8")
        else:
            print(output)
        return 0 if result["ok"] else 1
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.exit(1, f"invalid research input: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
