from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from bizpulse.analytics import load_daily_ledger
from bizpulse.db import DEFAULT_DB_PATH, get_conn, init_db, utc_now_iso

try:
    from statsmodels.tsa.holtwinters import ExponentialSmoothing
    _HAS_STATSMODELS = True
except Exception:
    _HAS_STATSMODELS = False


def select_forecast_tier(history_days: int) -> dict[str, str]:
    if history_days < 28:
        return {
            "tier": "baseline",
            "label": "Rough Estimate",
            "caveat": "Under 28 days of history: using a simple rolling average baseline.",
        }
    if history_days < 56:
        return {
            "tier": "trend",
            "label": "Trend Estimate",
            "caveat": "28-55 days of history: using a damped linear trend estimate.",
        }
    if history_days < 90:
        return {
            "tier": "weekly_check",
            "label": "Weekly Pattern Check",
            "caveat": "56-89 days of history: evaluating day-of-week patterns with trend smoothing.",
        }
    if history_days < 180:
        return {
            "tier": "weekly_seasonal",
            "label": "Weekly Seasonal",
            "caveat": "90+ days of history: modeling 7-day weekly seasonality where supported.",
        }
    return {
        "tier": "multi_cycle_seasonal",
        "label": "Seasonal Estimate",
        "caveat": "6-12+ months of history: modeling broader seasonal cycles with fallback guardrails.",
    }


def _project_series(values: np.ndarray, tier: str, horizon_days: int = 14) -> float:
    if len(values) == 0:
        return 0.0
    if tier == "baseline" or len(values) < 14:
        return float(np.mean(values[-14:]) * horizon_days)
    if tier in ("weekly_seasonal", "multi_cycle_seasonal") and _HAS_STATSMODELS and len(values) >= 28:
        try:
            model = ExponentialSmoothing(
                values.astype(float),
                trend="add",
                seasonal="add",
                seasonal_periods=7,
                initialization_method="estimated",
            ).fit(optimized=True)
            pred = model.forecast(horizon_days)
            return float(np.clip(pred, 0, None).sum())
        except Exception:
            pass
    if tier in ("trend", "weekly_check"):
        recent = values[-min(len(values), 56):].astype(float)
        x = np.arange(len(recent), dtype=float)
        slope, intercept = np.polyfit(x, recent, 1)
        slope = float(np.clip(slope, -abs(np.mean(recent)) * 0.05, abs(np.mean(recent)) * 0.05))
        fut_x = np.arange(len(recent), len(recent) + horizon_days, dtype=float)
        pred = intercept + slope * fut_x
        return float(np.clip(pred, 0, None).sum())
    return float(np.mean(values[-14:]) * horizon_days)


def forecast_next_fortnight(
    business_id: int,
    as_of_date: str | date,
    history_days: int = 56,
    horizon_days: int = 14,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    anchor = as_of_date if isinstance(as_of_date, date) else date.fromisoformat(str(as_of_date))
    start = anchor - timedelta(days=max(history_days - 1, 0))
    df = load_daily_ledger(business_id, start, anchor, db_path=db_path)

    with get_conn(db_path) as conn:
        active_days_row = conn.execute(
            """
            SELECT COUNT(DISTINCT d) AS days_count FROM (
                SELECT sale_date AS d FROM sales WHERE business_id = ? AND status = 'completed'
                UNION
                SELECT expense_date AS d FROM expenses WHERE business_id = ?
            )
            """,
            (business_id, business_id),
        ).fetchone()
    actual_span = int(active_days_row["days_count"]) if active_days_row else 0
    effective_days = max(len(df), actual_span)
    tier_info = select_forecast_tier(effective_days)

    rev_proj = int(round(_project_series(df["revenue_cents"].to_numpy(), tier_info["tier"], horizon_days)))
    exp_proj = int(round(_project_series(df["expenses_cents"].to_numpy(), tier_info["tier"], horizon_days)))
    profit_proj = rev_proj - exp_proj

    return {
        "as_of_date": anchor.isoformat(),
        "forecast_start": (anchor + timedelta(days=1)).isoformat(),
        "forecast_end": (anchor + timedelta(days=horizon_days)).isoformat(),
        "horizon_days": horizon_days,
        "history_days_used": len(df),
        "tier": tier_info["tier"],
        "reliability_label": tier_info["label"],
        "caveat": tier_info["caveat"],
        "predicted_revenue_cents": max(0, rev_proj),
        "predicted_expenses_cents": max(0, exp_proj),
        "predicted_profit_cents": profit_proj,
    }


def save_forecast_run(
    business_id: int,
    forecast: dict[str, Any],
    created_by: int | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> int:
    now = utc_now_iso()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO forecast_runs (
                business_id, run_date, horizon_days, history_days, method,
                predicted_revenue_cents, predicted_expenses_cents, predicted_profit_cents,
                created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                business_id,
                forecast["as_of_date"],
                int(forecast["horizon_days"]),
                int(forecast["history_days_used"]),
                forecast["tier"],
                int(forecast["predicted_revenue_cents"]),
                int(forecast["predicted_expenses_cents"]),
                int(forecast["predicted_profit_cents"]),
                created_by,
                now,
                now,
            ),
        )
        return int(cur.lastrowid)


def evaluate_forecast_errors(
    business_id: int,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        runs = conn.execute(
            """
            SELECT id, run_date, horizon_days, method, predicted_revenue_cents, predicted_expenses_cents
            FROM forecast_runs
            WHERE business_id = ?
            ORDER BY run_date ASC
            """,
            (business_id,),
        ).fetchall()

    results = []
    for r in runs:
        start = (date.fromisoformat(r["run_date"]) + timedelta(days=1)).isoformat()
        end = (date.fromisoformat(r["run_date"]) + timedelta(days=int(r["horizon_days"]))).isoformat()
        df = load_daily_ledger(business_id, start, end, db_path=db_path)
        actual_rev = int(df["revenue_cents"].sum())
        pred_rev = int(r["predicted_revenue_cents"])
        mae = abs(actual_rev - pred_rev)
        mape = round((mae / actual_rev) * 100, 1) if actual_rev > 0 else None
        results.append({
            "run_id": int(r["id"]),
            "run_date": r["run_date"],
            "method": r["method"],
            "predicted_revenue_cents": pred_rev,
            "actual_revenue_cents": actual_rev,
            "mae_cents": mae,
            "mape_pct": mape,
        })
    return results


if __name__ == "__main__":
    from bizpulse.auth import create_business_and_owner
    from bizpulse.db import DATA_DIR
    from bizpulse.inventory import add_product
    from bizpulse.sales import record_sale

    test_db = DATA_DIR / "test_forecast.db"
    if test_db.exists():
        test_db.unlink()
    init_db(test_db)
    biz_id, owner_id = create_business_and_owner("Manzini Shop", "Retail", "f@b.sz", "Owner", "Pass123!", test_db)
    pid = add_product(biz_id, "SKU-1", "Sugar 2kg", "Groceries", "35.00", "48.00", stock_qty=500, created_by=owner_id, db_path=test_db)
    start = date(2026, 11, 1)
    for i in range(35):
        record_sale(biz_id, [{"product_id": pid, "qty": 3 + (i % 4)}], sale_date=(start + timedelta(days=i)).isoformat(), created_by=owner_id, db_path=test_db)
    fc = forecast_next_fortnight(biz_id, "2026-12-05", history_days=35, db_path=test_db)
    run_id = save_forecast_run(biz_id, fc, created_by=owner_id, db_path=test_db)
    errs = evaluate_forecast_errors(biz_id, db_path=test_db)
    assert run_id > 0 and len(errs) == 1
    print("forecast.py OK -> tier:", fc["tier"], "pred_rev_cents:", fc["predicted_revenue_cents"])
