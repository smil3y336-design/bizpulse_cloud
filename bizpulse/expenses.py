from __future__ import annotations

import statistics
from datetime import date
from pathlib import Path
from typing import Any

from bizpulse.db import DEFAULT_DB_PATH, get_conn, init_db, szl_to_cents, utc_now_iso


def _iso_date(d: str | date | None) -> str:
    if d is None:
        return date.today().isoformat()
    if isinstance(d, date):
        return d.isoformat()
    return date.fromisoformat(str(d)).isoformat()


def record_expense(
    business_id: int,
    category: str,
    amount_szl: float | int | str,
    expense_date: str | date | None = None,
    description: str | None = None,
    due_date: str | date | None = None,
    payment_status: str = "paid",
    is_recurring: bool = False,
    created_by: int | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> int:
    if payment_status not in ("paid", "pending", "overdue"):
        raise ValueError("Invalid payment_status.")
    amount_cents = szl_to_cents(amount_szl)
    if amount_cents < 0:
        raise ValueError("Expense amount cannot be negative.")
    now = utc_now_iso()
    exp_day = _iso_date(expense_date)
    due_day = _iso_date(due_date) if due_date is not None else None

    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO expenses (
                business_id, expense_date, category, description, amount_cents,
                due_date, payment_status, is_recurring, created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                business_id, exp_day, category.strip(), description, amount_cents,
                due_day, payment_status, 1 if is_recurring else 0, created_by, now, now,
            ),
        )
        return int(cur.lastrowid)


def add_recurring_expense(
    business_id: int,
    category: str,
    amount_szl: float | int | str,
    next_due_date: str | date,
    interval_days: int = 14,
    description: str | None = None,
    created_by: int | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> int:
    if interval_days <= 0:
        raise ValueError("interval_days must be positive.")
    amount_cents = szl_to_cents(amount_szl)
    now = utc_now_iso()
    due_day = _iso_date(next_due_date)
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO recurring_expenses (
                business_id, category, description, amount_cents, interval_days,
                next_due_date, is_active, created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (business_id, category.strip(), description, amount_cents, int(interval_days), due_day, created_by, now, now),
        )
        return int(cur.lastrowid)


def detect_expense_spikes(
    business_id: int,
    multiplier: float = 1.5,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, category, expense_date, amount_cents
            FROM expenses
            WHERE business_id = ?
            ORDER BY expense_date ASC, id ASC
            """,
            (business_id,),
        ).fetchall()

    by_cat: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_cat.setdefault(r["category"], []).append(dict(r))

    spikes: list[dict[str, Any]] = []
    for cat, entries in by_cat.items():
        if len(entries) < 3:
            continue
        amounts = [int(e["amount_cents"]) for e in entries]
        baseline = statistics.median(amounts[:-1])
        latest = amounts[-1]
        if baseline > 0 and latest >= baseline * multiplier:
            spikes.append({
                "category": cat,
                "expense_id": int(entries[-1]["id"]),
                "expense_date": entries[-1]["expense_date"],
                "amount_cents": latest,
                "baseline_median_cents": int(baseline),
                "ratio": round(latest / baseline, 2),
            })
    return spikes


if __name__ == "__main__":
    from bizpulse.auth import create_business_and_owner
    from bizpulse.db import DATA_DIR

    test_db = DATA_DIR / "test_expenses.db"
    if test_db.exists():
        test_db.unlink()
    init_db(test_db)
    biz_id, owner_id = create_business_and_owner("Mbabane Hub", "Services", "e@b.sz", "Owner", "Pass123!", test_db)
    record_expense(biz_id, "transport", "200.00", "2026-12-01", created_by=owner_id, db_path=test_db)
    record_expense(biz_id, "transport", "220.00", "2026-12-14", created_by=owner_id, db_path=test_db)
    record_expense(biz_id, "transport", "650.00", "2026-12-28", created_by=owner_id, db_path=test_db)
    spikes = detect_expense_spikes(biz_id, db_path=test_db)
    assert len(spikes) == 1 and spikes[0]["category"] == "transport"
    print("expenses.py OK -> spikes:", len(spikes))
