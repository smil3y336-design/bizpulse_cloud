from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

from bizpulse.analytics import compute_financial_kpis
from bizpulse.db import DEFAULT_DB_PATH, cents_to_szl, get_conn, init_db
from bizpulse.expenses import detect_expense_spikes
from bizpulse.inventory import get_product_profitability, low_stock_alerts


def generate_recommendations(
    business_id: int,
    start_date: str | date,
    end_date: str | date,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict[str, str]]:
    recs: list[dict[str, str]] = []
    start_s = start_date.isoformat() if isinstance(start_date, date) else str(start_date)
    end_s = end_date.isoformat() if isinstance(end_date, date) else str(end_date)

    # 1. Low stock & reorder timing
    for alert in low_stock_alerts(business_id, as_of_date=end_s, db_path=db_path):
        days_txt = f"{alert['days_of_stock_left']} days left" if alert["days_of_stock_left"] is not None else "no recent sales"
        recs.append({
            "severity": "high" if alert["stock_qty"] <= alert["reorder_level"] else "medium",
            "category": "Low stock",
            "action": "Consider restocking",
            "reason": (
                f"{alert['name']} ({alert['sku']}) has {alert['stock_qty']} units ({days_txt}), "
                f"lead-time demand ~{alert['lead_time_demand']} units; recommended order: {alert['recommended_order_qty']} units."
            ),
        })

    # 2. Financial & margin rules
    kpis = compute_financial_kpis(business_id, start_s, end_s, db_path=db_path)
    rev = kpis["revenue_cents"]
    gp = kpis["gross_profit_cents"]
    nop = kpis["net_operating_profit_cents"]
    margin = kpis["gross_margin_pct"]

    if rev > 0 and margin < 20.0:
        recs.append({
            "severity": "medium",
            "category": "Declining margins",
            "action": "Review selling prices or supplier costs",
            "reason": f"Gross margin is {margin}% ({cents_to_szl(gp)} on {cents_to_szl(rev)} revenue) for {start_s} to {end_s}.",
        })

    if rev > 0 and nop <= 0:
        recs.append({
            "severity": "high",
            "category": "High revenue, low profit",
            "action": "Review product profitability",
            "reason": f"Revenue reached {cents_to_szl(rev)}, but net operating profit is {cents_to_szl(nop)} after expenses.",
        })

    if kpis["estimated_cash_cents"] < 0:
        recs.append({
            "severity": "high",
            "category": "Potential cash shortage",
            "action": "Review upcoming obligations",
            "reason": f"Estimated cash after pending/recurring bills is {cents_to_szl(kpis['estimated_cash_cents'])}.",
        })

    # 3. Declining sales vs previous 14-day period
    prev_end = (date.fromisoformat(start_s) - timedelta(days=1)).isoformat()
    prev_start = (date.fromisoformat(start_s) - timedelta(days=14)).isoformat()
    prev_kpis = compute_financial_kpis(business_id, prev_start, prev_end, db_path=db_path)
    if prev_kpis["revenue_cents"] > 0:
        pct = ((rev - prev_kpis["revenue_cents"]) / prev_kpis["revenue_cents"]) * 100
        if pct <= -15.0:
            recs.append({
                "severity": "medium",
                "category": "Declining sales",
                "action": "Investigate demand changes",
                "reason": f"Revenue fell {abs(pct):.1f}% vs. previous period ({cents_to_szl(prev_kpis['revenue_cents'])} -> {cents_to_szl(rev)}).",
            })

    # 4. Expense spikes
    for sp in detect_expense_spikes(business_id, db_path=db_path):
        recs.append({
            "severity": "medium",
            "category": "Expense spike",
            "action": "Investigate the expense category",
            "reason": (
                f"{sp['category']} hit {cents_to_szl(sp['amount_cents'])} on {sp['expense_date']} "
                f"({sp['ratio']}x median baseline {cents_to_szl(sp['baseline_median_cents'])})."
            ),
        })

    # 5. Upcoming recurring bills
    horizon = (date.fromisoformat(end_s) + timedelta(days=14)).isoformat()
    with get_conn(db_path) as conn:
        bills = conn.execute(
            """
            SELECT category, amount_cents, next_due_date
            FROM recurring_expenses
            WHERE business_id = ? AND is_active = 1 AND next_due_date <= ?
            ORDER BY next_due_date ASC
            """,
            (business_id, horizon),
        ).fetchall()
    for b in bills:
        recs.append({
            "severity": "low",
            "category": "Upcoming bills",
            "action": "Prepare funds",
            "reason": f"Recurring {b['category']} of {cents_to_szl(int(b['amount_cents']))} is due on {b['next_due_date']}.",
        })

    # 6. Declining / weak product margins
    for p in get_product_profitability(business_id, db_path=db_path):
        if p["units_sold"] > 0 and p["margin_pct"] < 10.0:
            recs.append({
                "severity": "low",
                "category": "Low SKU margin",
                "action": "Check supplier unit cost",
                "reason": f"{p['name']} ({p['sku']}) margin is {p['margin_pct']}% across {p['units_sold']} units sold.",
            })

    return recs


if __name__ == "__main__":
    from bizpulse.auth import create_business_and_owner
    from bizpulse.db import DATA_DIR
    from bizpulse.inventory import add_product

    test_db = DATA_DIR / "test_recs.db"
    if test_db.exists():
        test_db.unlink()
    init_db(test_db)
    biz_id, owner_id = create_business_and_owner("Lobamba Shop", "Retail", "r@b.sz", "Owner", "Pass123!", test_db)
    add_product(biz_id, "SKU-9", "Bread", "Bakery", "12.00", "16.00", stock_qty=1, reorder_level=10, lead_time_days=2, created_by=owner_id, db_path=test_db)
    recs = generate_recommendations(biz_id, "2026-12-15", "2026-12-28", db_path=test_db)
    assert any(r["category"] == "Low stock" for r in recs)
    print("recommendations.py OK -> count:", len(recs))
