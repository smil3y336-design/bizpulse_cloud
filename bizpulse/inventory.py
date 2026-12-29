from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

from bizpulse.db import DEFAULT_DB_PATH, get_conn, init_db, szl_to_cents, utc_now_iso


def _iso_date(d: str | date | None) -> str:
    if d is None:
        return date.today().isoformat()
    if isinstance(d, date):
        return d.isoformat()
    return date.fromisoformat(str(d)).isoformat()


def add_product(
    business_id: int,
    sku: str,
    name: str,
    category: str,
    unit_cost_szl: float | int | str,
    selling_price_szl: float | int | str,
    stock_qty: int = 0,
    reorder_level: int = 0,
    lead_time_days: int = 3,
    created_by: int | None = None,
    movement_date: str | date | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> int:
    if stock_qty < 0 or reorder_level < 0 or lead_time_days < 0:
        raise ValueError("Stock quantity, reorder level, and lead time must be non-negative.")
    cost_cents = szl_to_cents(unit_cost_szl)
    price_cents = szl_to_cents(selling_price_szl)
    now = utc_now_iso()
    move_day = _iso_date(movement_date)
    sku_clean = sku.strip().upper()

    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO products (
                business_id, sku, name, category, unit_cost_cents, selling_price_cents,
                stock_qty, reorder_level, lead_time_days, is_active, created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (
                business_id, sku_clean, name.strip(), category.strip() or "General",
                cost_cents, price_cents, int(stock_qty), int(reorder_level), int(lead_time_days),
                created_by, now, now,
            ),
        )
        product_id = int(cur.lastrowid)
        if stock_qty > 0:
            conn.execute(
                """
                INSERT INTO stock_movements (
                    business_id, product_id, movement_date, qty_delta, reason,
                    reference_type, reference_id, created_by, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 'initial_stock', 'product', ?, ?, ?, ?)
                """,
                (business_id, product_id, move_day, int(stock_qty), product_id, created_by, now, now),
            )
    return product_id


def update_product(
    product_id: int,
    business_id: int,
    unit_cost_szl: float | int | str | None = None,
    selling_price_szl: float | int | str | None = None,
    reorder_level: int | None = None,
    lead_time_days: int | None = None,
    is_active: int | None = None,
    updated_by: int | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> None:
    now = utc_now_iso()
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM products WHERE id = ? AND business_id = ?",
            (product_id, business_id),
        ).fetchone()
        if row is None:
            raise ValueError(f"Product {product_id} not found for business {business_id}.")

        cost_cents = szl_to_cents(unit_cost_szl) if unit_cost_szl is not None else row["unit_cost_cents"]
        price_cents = szl_to_cents(selling_price_szl) if selling_price_szl is not None else row["selling_price_cents"]
        reorder_val = int(reorder_level) if reorder_level is not None else row["reorder_level"]
        lead_val = int(lead_time_days) if lead_time_days is not None else row["lead_time_days"]
        active_val = int(is_active) if is_active is not None else row["is_active"]

        if reorder_val < 0 or lead_val < 0:
            raise ValueError("Reorder level and lead time must be non-negative.")

        conn.execute(
            """
            UPDATE products
            SET unit_cost_cents = ?, selling_price_cents = ?, reorder_level = ?,
                lead_time_days = ?, is_active = ?, created_by = COALESCE(?, created_by), updated_at = ?
            WHERE id = ? AND business_id = ?
            """,
            (cost_cents, price_cents, reorder_val, lead_val, active_val, updated_by, now, product_id, business_id),
        )


def adjust_stock(
    product_id: int,
    business_id: int,
    qty_delta: int,
    reason: str = "restock",
    movement_date: str | date | None = None,
    created_by: int | None = None,
    allow_negative: bool = False,
    db_path: Path = DEFAULT_DB_PATH,
) -> int:
    if qty_delta == 0:
        raise ValueError("qty_delta cannot be zero.")
    now = utc_now_iso()
    move_day = _iso_date(movement_date)

    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT stock_qty FROM products WHERE id = ? AND business_id = ?",
            (product_id, business_id),
        ).fetchone()
        if row is None:
            raise ValueError(f"Product {product_id} not found.")
        new_qty = int(row["stock_qty"]) + int(qty_delta)
        if new_qty < 0 and not allow_negative:
            raise ValueError(f"Insufficient stock: current={row['stock_qty']}, delta={qty_delta}.")

        conn.execute(
            "UPDATE products SET stock_qty = ?, updated_at = ? WHERE id = ? AND business_id = ?",
            (new_qty, now, product_id, business_id),
        )
        conn.execute(
            """
            INSERT INTO stock_movements (
                business_id, product_id, movement_date, qty_delta, reason,
                reference_type, reference_id, created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 'adjustment', ?, ?, ?, ?)
            """,
            (business_id, product_id, move_day, int(qty_delta), reason.strip(), product_id, created_by, now, now),
        )
        return new_qty


def estimate_daily_demand(
    product_id: int,
    business_id: int,
    lookback_days: int = 28,
    as_of_date: str | date | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> float:
    end_day = date.fromisoformat(_iso_date(as_of_date))
    start_day = (end_day - timedelta(days=max(lookback_days - 1, 0))).isoformat()
    with get_conn(db_path) as conn:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(si.qty), 0) AS total_qty
            FROM sale_items si
            JOIN sales s ON s.id = si.sale_id
            WHERE s.business_id = ? AND si.product_id = ?
              AND s.status = 'completed'
              AND s.sale_date BETWEEN ? AND ?
            """,
            (business_id, product_id, start_day, end_day.isoformat()),
        ).fetchone()
    total_qty = int(row["total_qty"]) if row else 0
    return round(total_qty / max(lookback_days, 1), 4)


def safety_stock(daily_demand: float, lead_time_days: int, buffer_days: float = 2.0) -> int:
    if daily_demand <= 0 or lead_time_days <= 0:
        return 0
    return max(1, int(round(daily_demand * min(buffer_days, max(1.0, lead_time_days * 0.5)))))


def reorder_point(daily_demand: float, lead_time_days: int, buffer_days: float = 2.0) -> int:
    expected_during_lead = daily_demand * max(lead_time_days, 0)
    return int(round(expected_during_lead + safety_stock(daily_demand, lead_time_days, buffer_days)))


def low_stock_alerts(
    business_id: int,
    lookback_days: int = 28,
    as_of_date: str | date | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, sku, name, stock_qty, reorder_level, lead_time_days
            FROM products
            WHERE business_id = ? AND is_active = 1
            """,
            (business_id,),
        ).fetchall()

    alerts: list[dict[str, Any]] = []
    for r in rows:
        pid = int(r["id"])
        demand = estimate_daily_demand(pid, business_id, lookback_days=lookback_days, as_of_date=as_of_date, db_path=db_path)
        rop = max(int(r["reorder_level"]), reorder_point(demand, int(r["lead_time_days"])))
        qty = int(r["stock_qty"])
        if qty <= rop:
            days_left = round(qty / demand, 1) if demand > 0 else None
            lead_demand = round(demand * int(r["lead_time_days"]), 1)
            recommended_order = max(rop - qty + int(round(demand * 14)), int(r["reorder_level"]))
            alerts.append({
                "product_id": pid,
                "sku": r["sku"],
                "name": r["name"],
                "stock_qty": qty,
                "reorder_level": int(r["reorder_level"]),
                "dynamic_rop": rop,
                "lead_time_days": int(r["lead_time_days"]),
                "daily_demand": demand,
                "lead_time_demand": lead_demand,
                "days_of_stock_left": days_left,
                "recommended_order_qty": recommended_order,
            })
    alerts.sort(key=lambda x: (x["days_of_stock_left"] is None, x["days_of_stock_left"] or 9999, x["stock_qty"]))
    return alerts


def get_product_profitability(business_id: int, db_path: Path = DEFAULT_DB_PATH) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT p.id, p.sku, p.name,
                   COALESCE(SUM(CASE WHEN s.status = 'completed' THEN si.qty ELSE 0 END), 0) AS units_sold,
                   COALESCE(SUM(CASE WHEN s.status = 'completed' THEN si.qty * si.unit_price_cents ELSE 0 END), 0) AS revenue_cents,
                   COALESCE(SUM(CASE WHEN s.status = 'completed' THEN si.qty * si.unit_cost_cents ELSE 0 END), 0) AS cogs_cents
            FROM products p
            LEFT JOIN sale_items si ON si.product_id = p.id
            LEFT JOIN sales s ON s.id = si.sale_id AND s.business_id = ?
            WHERE p.business_id = ?
            GROUP BY p.id, p.sku, p.name
            ORDER BY revenue_cents DESC
            """,
            (business_id, business_id),
        ).fetchall()
    out = []
    for r in rows:
        rev = int(r["revenue_cents"])
        cogs = int(r["cogs_cents"])
        gp = rev - cogs
        margin = round((gp / rev) * 100, 1) if rev > 0 else 0.0
        out.append({
            "product_id": int(r["id"]),
            "sku": r["sku"],
            "name": r["name"],
            "units_sold": int(r["units_sold"]),
            "revenue_cents": rev,
            "cogs_cents": cogs,
            "gross_profit_cents": gp,
            "margin_pct": margin,
        })
    return out


def flag_slow_moving_products(
    business_id: int,
    window_days: int = 28,
    max_units_threshold: int = 2,
    as_of_date: str | date | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    end_day = date.fromisoformat(_iso_date(as_of_date))
    start_day = (end_day - timedelta(days=max(window_days - 1, 0))).isoformat()
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT p.id, p.sku, p.name, p.stock_qty,
                   COALESCE(SUM(CASE WHEN s.status = 'completed' AND s.sale_date BETWEEN ? AND ? THEN si.qty ELSE 0 END), 0) AS units_sold
            FROM products p
            LEFT JOIN sale_items si ON si.product_id = p.id
            LEFT JOIN sales s ON s.id = si.sale_id AND s.business_id = ?
            WHERE p.business_id = ? AND p.is_active = 1 AND p.stock_qty > 0
            GROUP BY p.id, p.sku, p.name, p.stock_qty
            """,
            (start_day, end_day.isoformat(), business_id, business_id),
        ).fetchall()
    return [
        {
            "product_id": int(r["id"]),
            "sku": r["sku"],
            "name": r["name"],
            "stock_qty": int(r["stock_qty"]),
            "units_sold": int(r["units_sold"]),
        }
        for r in rows
        if int(r["units_sold"]) <= max_units_threshold
    ]


if __name__ == "__main__":
    from bizpulse.auth import create_business_and_owner
    from bizpulse.db import DATA_DIR

    test_db = DATA_DIR / "test_inventory.db"
    if test_db.exists():
        test_db.unlink()
    init_db(test_db)
    biz_id, owner_id = create_business_and_owner("Kwaluseni Mart", "Retail", "a@b.sz", "Owner", "Pass123!", test_db)
    pid = add_product(biz_id, "SKU-1", "Maize Meal 5kg", "Groceries", "65.00", "85.00", stock_qty=10, reorder_level=12, lead_time_days=5, created_by=owner_id, db_path=test_db)
    alerts = low_stock_alerts(biz_id, db_path=test_db)
    assert len(alerts) == 1 and alerts[0]["product_id"] == pid
    new_qty = adjust_stock(pid, biz_id, 20, reason="restock", created_by=owner_id, db_path=test_db)
    assert new_qty == 30
    print("inventory.py OK -> alerts:", len(alerts), "new_qty:", new_qty)
