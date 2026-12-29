from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from bizpulse.analytics import compute_financial_kpis
from bizpulse.db import DEFAULT_DB_PATH, init_db


def simulate_what_if(
    business_id: int,
    start_date: str | date,
    end_date: str | date,
    price_change_pct: float = 0.0,
    sales_volume_change_pct: float = 0.0,
    supplier_cost_change_pct: float = 0.0,
    transport_cost_change_pct: float = 0.0,
    opex_change_pct: float = 0.0,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """Non-destructive scenario comparison against historical period KPIs."""
    init_db(db_path)
    base = compute_financial_kpis(business_id, start_date, end_date, db_path=db_path)

    vol_mult = max(0.0, 1.0 + sales_volume_change_pct / 100.0)
    price_mult = max(0.0, 1.0 + price_change_pct / 100.0)
    cost_mult = max(0.0, 1.0 + supplier_cost_change_pct / 100.0)
    transport_mult = max(0.0, 1.0 + transport_cost_change_pct / 100.0)
    opex_mult = max(0.0, 1.0 + opex_change_pct / 100.0)

    sim_rev = int(round(base["revenue_cents"] * vol_mult * price_mult))
    sim_cogs = int(round(base["cogs_cents"] * vol_mult * cost_mult))
    sim_gp = sim_rev - sim_cogs

    base_exp = base["expenses_cents"]
    extra_transport = int(round(base_exp * 0.15 * (transport_mult - 1.0)))
    sim_exp = max(0, int(round(base_exp * opex_mult)) + extra_transport)
    sim_nop = sim_gp - sim_exp

    return {
        "baseline": base,
        "simulated": {
            "revenue_cents": sim_rev,
            "cogs_cents": sim_cogs,
            "gross_profit_cents": sim_gp,
            "expenses_cents": sim_exp,
            "net_operating_profit_cents": sim_nop,
            "delta_profit_cents": sim_nop - base["net_operating_profit_cents"],
        },
    }


if __name__ == "__main__":
    from bizpulse.auth import create_business_and_owner
    from bizpulse.db import DATA_DIR
    from bizpulse.inventory import add_product
    from bizpulse.sales import record_sale

    test_db = DATA_DIR / "test_scenarios.db"
    if test_db.exists():
        test_db.unlink()
    init_db(test_db)
    biz_id, owner_id = create_business_and_owner("Sim Shop", "Retail", "sim@b.sz", "Owner", "Pass123!", test_db)
    pid = add_product(biz_id, "SKU-1", "Tea", "Beverages", "20.00", "30.00", stock_qty=100, created_by=owner_id, db_path=test_db)
    record_sale(biz_id, [{"product_id": pid, "qty": 10}], sale_date="2026-12-20", created_by=owner_id, db_path=test_db)
    res = simulate_what_if(biz_id, "2026-12-15", "2026-12-28", price_change_pct=5.0, db_path=test_db)
    assert res["simulated"]["revenue_cents"] > res["baseline"]["revenue_cents"]
    print("scenarios.py OK -> delta_profit_cents:", res["simulated"]["delta_profit_cents"])
