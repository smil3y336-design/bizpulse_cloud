from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from bizpulse.db import DEFAULT_DB_PATH, get_conn, init_db, utc_now_iso


def _iso_date(d: str | date | None) -> str:
    if d is None:
        return date.today().isoformat()
    if isinstance(d, date):
        return d.isoformat()
    return date.fromisoformat(str(d)).isoformat()


def record_sale(
    business_id: int,
    items: list[dict[str, Any]],
    sale_date: str | date | None = None,
    notes: str | None = None,
    created_by: int | None = None,
    allow_oversell: bool = False,
    db_path: Path = DEFAULT_DB_PATH,
) -> int:
    """Atomically record a completed sale, snapshot prices/costs, and deduct stock."""
    if not items:
        raise ValueError("Sale must contain at least one item.")
    sale_day = _iso_date(sale_date)
    now = utc_now_iso()

    with get_conn(db_path) as conn:
        resolved_items: list[tuple[int, int, int, int]] = []
        total_revenue = 0
        total_cogs = 0

        for item in items:
            pid = int(item["product_id"])
            qty = int(item["qty"])
            if qty <= 0:
                raise ValueError("Item quantity must be positive.")

            prod = conn.execute(
                "SELECT stock_qty, unit_cost_cents, selling_price_cents, name FROM products WHERE id = ? AND business_id = ?",
                (pid, business_id),
            ).fetchone()
            if prod is None:
                raise ValueError(f"Product {pid} not found.")

            current_stock = int(prod["stock_qty"])
            if qty > current_stock and not allow_oversell:
                raise ValueError(f"Insufficient stock for {prod['name']} (have {current_stock}, need {qty}).")

            unit_price = int(item.get("unit_price_cents", prod["selling_price_cents"]))
            unit_cost = int(prod["unit_cost_cents"])
            resolved_items.append((pid, qty, unit_price, unit_cost))
            total_revenue += qty * unit_price
            total_cogs += qty * unit_cost

        cur = conn.execute(
            """
            INSERT INTO sales (
                business_id, sale_date, status, total_revenue_cents, total_cogs_cents,
                notes, created_by, created_at, updated_at
            )
            VALUES (?, ?, 'completed', ?, ?, ?, ?, ?, ?)
            """,
            (business_id, sale_day, total_revenue, total_cogs, notes, created_by, now, now),
        )
        sale_id = int(cur.lastrowid)

        for pid, qty, unit_price, unit_cost in resolved_items:
            conn.execute(
                """
                INSERT INTO sale_items (sale_id, product_id, qty, unit_price_cents, unit_cost_cents)
                VALUES (?, ?, ?, ?, ?)
                """,
                (sale_id, pid, qty, unit_price, unit_cost),
            )
            conn.execute(
                "UPDATE products SET stock_qty = stock_qty - ?, updated_at = ? WHERE id = ? AND business_id = ?",
                (qty, now, pid, business_id),
            )
            conn.execute(
                """
                INSERT INTO stock_movements (
                    business_id, product_id, movement_date, qty_delta, reason,
                    reference_type, reference_id, created_by, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 'sale', 'sale', ?, ?, ?, ?)
                """,
                (business_id, pid, sale_day, -qty, sale_id, created_by, now, now),
            )
    return sale_id


def void_or_refund_sale(
    sale_id: int,
    business_id: int,
    status: str = "voided",
    movement_date: str | date | None = None,
    updated_by: int | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> None:
    if status not in ("voided", "refunded"):
        raise ValueError("Status must be 'voided' or 'refunded'.")
    move_day = _iso_date(movement_date)
    now = utc_now_iso()

    with get_conn(db_path) as conn:
        sale = conn.execute(
            "SELECT status FROM sales WHERE id = ? AND business_id = ?",
            (sale_id, business_id),
        ).fetchone()
        if sale is None:
            raise ValueError(f"Sale {sale_id} not found.")
        if sale["status"] != "completed":
            raise ValueError(f"Sale {sale_id} is already {sale['status']}.")

        items = conn.execute(
            "SELECT product_id, qty FROM sale_items WHERE sale_id = ?",
            (sale_id,),
        ).fetchall()

        conn.execute(
            "UPDATE sales SET status = ?, updated_at = ? WHERE id = ? AND business_id = ?",
            (status, now, sale_id, business_id),
        )
        for it in items:
            pid = int(it["product_id"])
            qty = int(it["qty"])
            conn.execute(
                "UPDATE products SET stock_qty = stock_qty + ?, updated_at = ? WHERE id = ? AND business_id = ?",
                (qty, now, pid, business_id),
            )
            conn.execute(
                """
                INSERT INTO stock_movements (
                    business_id, product_id, movement_date, qty_delta, reason,
                    reference_type, reference_id, created_by, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 'sale', ?, ?, ?, ?)
                """,
                (business_id, pid, move_day, qty, status, sale_id, updated_by, now, now),
            )


def get_sales_summary(
    business_id: int,
    start_date: str,
    end_date: str,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, int]:
    with get_conn(db_path) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS sale_count,
                   COALESCE(SUM(total_revenue_cents), 0) AS revenue_cents,
                   COALESCE(SUM(total_cogs_cents), 0) AS cogs_cents
            FROM sales
            WHERE business_id = ? AND status = 'completed' AND sale_date BETWEEN ? AND ?
            """,
            (business_id, start_date, end_date),
        ).fetchone()
    rev = int(row["revenue_cents"])
    cogs = int(row["cogs_cents"])
    return {
        "sale_count": int(row["sale_count"]),
        "revenue_cents": rev,
        "cogs_cents": cogs,
        "gross_profit_cents": rev - cogs,
    }


if __name__ == "__main__":
    from bizpulse.auth import create_business_and_owner
    from bizpulse.db import DATA_DIR
    from bizpulse.inventory import add_product

    test_db = DATA_DIR / "test_sales.db"
    if test_db.exists():
        test_db.unlink()
    init_db(test_db)
    biz_id, owner_id = create_business_and_owner("Matsapha Shop", "Retail", "s@b.sz", "Owner", "Pass123!", test_db)
    pid = add_product(biz_id, "SKU-2", "Cooking Oil 2L", "Groceries", "50.00", "70.00", stock_qty=5, created_by=owner_id, db_path=test_db)

    try:
        record_sale(biz_id, [{"product_id": pid, "qty": 99}], created_by=owner_id, db_path=test_db)
        raise AssertionError("Expected oversell block")
    except ValueError:
        pass

    sale_id = record_sale(biz_id, [{"product_id": pid, "qty": 2}], sale_date="2026-12-20", created_by=owner_id, db_path=test_db)
    summary = get_sales_summary(biz_id, "2026-12-01", "2026-12-31", db_path=test_db)
    assert summary["revenue_cents"] == 14_000 and summary["cogs_cents"] == 10_000

    void_or_refund_sale(sale_id, biz_id, status="refunded", updated_by=owner_id, db_path=test_db)
    after = get_sales_summary(biz_id, "2026-12-01", "2026-12-31", db_path=test_db)
    assert after["revenue_cents"] == 0
    print("sales.py OK -> sale_id:", sale_id)
