from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from bizpulse.db import DEFAULT_DB_PATH, cents_to_szl, get_conn, init_db


def _to_date(d: str | date) -> date:
    return d if isinstance(d, date) else date.fromisoformat(str(d))


def resolve_window(
    anchor_date: str | date,
    mode: str = "rolling_14",
    origin_date: str | date = "2026-01-05",
) -> tuple[str, str]:
    anchor = _to_date(anchor_date)
    if mode == "rolling_14":
        return (anchor - timedelta(days=13)).isoformat(), anchor.isoformat()
    if mode == "fixed_14":
        origin = _to_date(origin_date)
        idx = (anchor - origin).days // 14
        start = origin + timedelta(days=14 * idx)
        return start.isoformat(), (start + timedelta(days=13)).isoformat()
    if mode == "rolling_28":
        return (anchor - timedelta(days=27)).isoformat(), anchor.isoformat()
    if mode == "rolling_30":
        return (anchor - timedelta(days=29)).isoformat(), anchor.isoformat()
    raise ValueError(f"Unsupported window mode: {mode}")


def load_daily_ledger(
    business_id: int,
    start_date: str | date,
    end_date: str | date,
    db_path: Path = DEFAULT_DB_PATH,
) -> pd.DataFrame:
    start_s = _to_date(start_date).isoformat()
    end_s = _to_date(end_date).isoformat()
    idx = pd.date_range(start_s, end_s, freq="D")

    with get_conn(db_path) as conn:
        sales_rows = conn.execute(
            """
            SELECT sale_date,
                   COALESCE(SUM(total_revenue_cents), 0) AS revenue_cents,
                   COALESCE(SUM(total_cogs_cents), 0) AS cogs_cents
            FROM sales
            WHERE business_id = ? AND status = 'completed' AND sale_date BETWEEN ? AND ?
            GROUP BY sale_date
            """,
            (business_id, start_s, end_s),
        ).fetchall()
        exp_rows = conn.execute(
            """
            SELECT expense_date,
                   COALESCE(SUM(amount_cents), 0) AS expenses_cents
            FROM expenses
            WHERE business_id = ? AND expense_date BETWEEN ? AND ?
            GROUP BY expense_date
            """,
            (business_id, start_s, end_s),
        ).fetchall()

    sales_df = pd.DataFrame([dict(r) for r in sales_rows])
    exp_df = pd.DataFrame([dict(r) for r in exp_rows])

    df = pd.DataFrame({"date": idx.strftime("%Y-%m-%d")})
    if not sales_df.empty:
        sales_df = sales_df.rename(columns={"sale_date": "date"})
        df = df.merge(sales_df, on="date", how="left")
    else:
        df["revenue_cents"] = 0
        df["cogs_cents"] = 0

    if not exp_df.empty:
        exp_df = exp_df.rename(columns={"expense_date": "date"})
        df = df.merge(exp_df, on="date", how="left")
    else:
        df["expenses_cents"] = 0

    for col in ("revenue_cents", "cogs_cents", "expenses_cents"):
        df[col] = df[col].fillna(0).astype(int)
    df["gross_profit_cents"] = df["revenue_cents"] - df["cogs_cents"]
    df["net_profit_cents"] = df["gross_profit_cents"] - df["expenses_cents"]
    return df


def compute_financial_kpis(
    business_id: int,
    start_date: str | date,
    end_date: str | date,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    df = load_daily_ledger(business_id, start_date, end_date, db_path=db_path)
    rev = int(df["revenue_cents"].sum())
    cogs = int(df["cogs_cents"].sum())
    gp = rev - cogs
    exp = int(df["expenses_cents"].sum())
    nop = gp - exp
    margin = round((gp / rev) * 100, 1) if rev > 0 else 0.0

    start_s = _to_date(start_date).isoformat()
    end_s = _to_date(end_date).isoformat()
    with get_conn(db_path) as conn:
        pending_row = conn.execute(
            """
            SELECT COALESCE(SUM(amount_cents), 0) AS pending_cents
            FROM expenses
            WHERE business_id = ? AND payment_status IN ('pending', 'overdue')
              AND COALESCE(due_date, expense_date) <= ?
            """,
            (business_id, (date.fromisoformat(end_s) + timedelta(days=14)).isoformat()),
        ).fetchone()
        rec_row = conn.execute(
            """
            SELECT COALESCE(SUM(amount_cents), 0) AS rec_cents
            FROM recurring_expenses
            WHERE business_id = ? AND is_active = 1 AND next_due_date <= ?
            """,
            (business_id, (date.fromisoformat(end_s) + timedelta(days=14)).isoformat()),
        ).fetchone()

    pending_out = int(pending_row["pending_cents"]) if pending_row else 0
    recurring_out = int(rec_row["rec_cents"]) if rec_row else 0
    est_cash = rev - exp - pending_out - recurring_out

    return {
        "start_date": start_s,
        "end_date": end_s,
        "revenue_cents": rev,
        "cogs_cents": cogs,
        "gross_profit_cents": gp,
        "gross_margin_pct": margin,
        "expenses_cents": exp,
        "net_operating_profit_cents": nop,
        "pending_outflows_cents": pending_out,
        "expected_recurring_cents": recurring_out,
        "estimated_cash_cents": est_cash,
    }


def run_eda(
    business_id: int,
    start_date: str | date,
    end_date: str | date,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    df = load_daily_ledger(business_id, start_date, end_date, db_path=db_path)
    rev = df["revenue_cents"].to_numpy(dtype=float)
    exp = df["expenses_cents"].to_numpy(dtype=float)

    if len(df) < 7 or float(np.count_nonzero(rev)) < 3:
        return {
            "insufficient_data": True,
            "message": "Not enough sales history yet for reliable EDA. Add more sales and expense records.",
            "daily": df,
        }

    q1, med, q3 = np.percentile(rev, [25, 50, 75])
    iqr = q3 - q1
    outliers = df[(rev < q1 - 1.5 * iqr) | (rev > q3 + 1.5 * iqr)][["date", "revenue_cents"]].to_dict("records")
    std_val = float(np.std(rev, ddof=1)) if len(rev) > 1 else 0.0

    corr = None
    if float(np.std(rev)) > 0 and float(np.std(exp)) > 0:
        corr = round(float(np.corrcoef(rev, exp)[0, 1]), 2)

    dt = pd.to_datetime(df["date"])
    dow_df = (
        df.assign(day_name=dt.dt.day_name())
        .groupby("day_name", as_index=False)["revenue_cents"]
        .mean()
    )

    std_text = f"Your daily sales typically fluctuate by around {cents_to_szl(int(round(std_val)))} from their average."
    if corr is None:
        corr_text = "Not enough variation in both sales and expenses yet to measure correlation."
    elif corr >= 0.5:
        corr_text = f"Sales and expenses tend to rise together in this dataset (r = {corr}; correlation does not prove causation)."
    elif corr <= -0.5:
        corr_text = f"Sales and expenses tend to move in opposite directions in this dataset (r = {corr}; correlation does not prove causation)."
    else:
        corr_text = f"Sales and expenses show little linear relationship in this dataset (r = {corr}; correlation does not prove causation)."

    return {
        "insufficient_data": False,
        "summary": {
            "mean_cents": int(round(float(np.mean(rev)))),
            "median_cents": int(round(float(med))),
            "min_cents": int(np.min(rev)),
            "max_cents": int(np.max(rev)),
            "q1_cents": int(round(float(q1))),
            "q3_cents": int(round(float(q3))),
            "iqr_cents": int(round(float(iqr))),
            "std_cents": int(round(std_val)),
            "correlation": corr,
        },
        "outliers": outliers,
        "day_of_week": dow_df.to_dict("records"),
        "interpretations": {
            "variability": std_text,
            "correlation": corr_text,
        },
        "daily": df,
    }


if __name__ == "__main__":
    from bizpulse.auth import create_business_and_owner
    from bizpulse.db import DATA_DIR
    from bizpulse.expenses import record_expense
    from bizpulse.inventory import add_product
    from bizpulse.sales import record_sale

    test_db = DATA_DIR / "test_analytics.db"
    if test_db.exists():
        test_db.unlink()
    init_db(test_db)
    biz_id, owner_id = create_business_and_owner("Ezulwini Mart", "Retail", "a@a.sz", "Owner", "Pass123!", test_db)
    pid = add_product(biz_id, "SKU-1", "Rice 2kg", "Groceries", "30.00", "45.00", stock_qty=200, created_by=owner_id, db_path=test_db)
    base = date(2026, 12, 1)
    for i in range(14):
        d = (base + timedelta(days=i)).isoformat()
        record_sale(biz_id, [{"product_id": pid, "qty": 4 + (i % 3)}], sale_date=d, created_by=owner_id, db_path=test_db)
        record_expense(biz_id, "transport", 50 + (i % 2) * 20, expense_date=d, created_by=owner_id, db_path=test_db)

    kpis = compute_financial_kpis(biz_id, "2026-12-01", "2026-12-14", db_path=test_db)
    assert kpis["revenue_cents"] > kpis["cogs_cents"]
    eda = run_eda(biz_id, "2026-12-01", "2026-12-14", db_path=test_db)
    assert eda["insufficient_data"] is False
    print("analytics.py OK -> revenue:", cents_to_szl(kpis["revenue_cents"]))
