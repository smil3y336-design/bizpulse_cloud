from __future__ import annotations

import csv
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Iterable

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
BACKUPS_DIR = BASE_DIR / "backups"
DEFAULT_DB_PATH = DATA_DIR / "business.db"

PALETTE: dict[str, str] = {
    "sales": "#1D4ED8",
    "expenses": "#D97706",
    "profit": "#15803D",
    "forecast": "#7C3AED",
    "neutral": "#475569",
    "inventory": "#0F766E",
    "alert": "#DC2626",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def szl_to_cents(amount: float | int | str) -> int:
    val = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int(val * 100)


def cents_to_szl(cents: int, symbol: str = "E") -> str:
    sign = "-" if cents < 0 else ""
    abs_cents = abs(int(cents))
    whole, frac = divmod(abs_cents, 100)
    return f"{sign}{symbol}{whole:,}.{frac:02d}"


def ensure_dirs(db_path: Path = DEFAULT_DB_PATH) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)


@contextmanager
def get_conn(db_path: Path = DEFAULT_DB_PATH):
    ensure_dirs(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS businesses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'General',
    currency_code TEXT NOT NULL DEFAULT 'SZL',
    currency_symbol TEXT NOT NULL DEFAULT 'E',
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    email TEXT NOT NULL UNIQUE,
    full_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('owner', 'staff')),
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    sku TEXT NOT NULL,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'General',
    unit_cost_cents INTEGER NOT NULL DEFAULT 0,
    selling_price_cents INTEGER NOT NULL DEFAULT 0,
    stock_qty INTEGER NOT NULL DEFAULT 0,
    reorder_level INTEGER NOT NULL DEFAULT 0,
    lead_time_days INTEGER NOT NULL DEFAULT 3,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (business_id, sku)
);

CREATE TABLE IF NOT EXISTS stock_movements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    movement_date TEXT NOT NULL,
    qty_delta INTEGER NOT NULL,
    reason TEXT NOT NULL,
    reference_type TEXT,
    reference_id INTEGER,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    sale_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'completed' CHECK (status IN ('completed', 'voided', 'refunded')),
    total_revenue_cents INTEGER NOT NULL DEFAULT 0,
    total_cogs_cents INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sale_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    product_id INTEGER NOT NULL REFERENCES products(id),
    qty INTEGER NOT NULL CHECK (qty > 0),
    unit_price_cents INTEGER NOT NULL,
    unit_cost_cents INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    expense_date TEXT NOT NULL,
    category TEXT NOT NULL,
    description TEXT,
    amount_cents INTEGER NOT NULL,
    due_date TEXT,
    payment_status TEXT NOT NULL DEFAULT 'paid' CHECK (payment_status IN ('paid', 'pending', 'overdue')),
    is_recurring INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recurring_expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    description TEXT,
    amount_cents INTEGER NOT NULL,
    interval_days INTEGER NOT NULL DEFAULT 14,
    next_due_date TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS forecast_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
    run_date TEXT NOT NULL,
    horizon_days INTEGER NOT NULL DEFAULT 14,
    history_days INTEGER NOT NULL,
    method TEXT NOT NULL,
    predicted_revenue_cents INTEGER NOT NULL,
    predicted_expenses_cents INTEGER NOT NULL,
    predicted_profit_cents INTEGER NOT NULL,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sales_biz_date ON sales(business_id, sale_date);
CREATE INDEX IF NOT EXISTS idx_expenses_biz_date ON expenses(business_id, expense_date);
CREATE INDEX IF NOT EXISTS idx_stock_mov_biz_date ON stock_movements(business_id, movement_date);
"""


def init_db(db_path: Path = DEFAULT_DB_PATH) -> None:
    with get_conn(db_path) as conn:
        conn.executescript(SCHEMA_SQL)


def backup_db(db_path: Path = DEFAULT_DB_PATH, backup_dir: Path = BACKUPS_DIR) -> Path:
    ensure_dirs(db_path)
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    dest = backup_dir / f"business_{stamp}.db"
    with get_conn(db_path) as src_conn:
        dest_conn = sqlite3.connect(dest)
        try:
            src_conn.backup(dest_conn)
        finally:
            dest_conn.close()
    return dest


def restore_db(backup_file: Path, db_path: Path = DEFAULT_DB_PATH) -> None:
    if not backup_file.exists():
        raise FileNotFoundError(f"Backup not found: {backup_file}")
    ensure_dirs(db_path)
    shutil.copy2(backup_file, db_path)


ALLOWED_EXPORT_TABLES = {
    "businesses",
    "products",
    "stock_movements",
    "sales",
    "sale_items",
    "expenses",
    "recurring_expenses",
    "forecast_runs",
}


def export_table_csv(table_name: str, out_csv: Path, db_path: Path = DEFAULT_DB_PATH) -> Path:
    if table_name not in ALLOWED_EXPORT_TABLES:
        raise ValueError(f"Table export not allowed: {table_name}")
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with get_conn(db_path) as conn:
        cur = conn.execute(f"SELECT * FROM {table_name}")
        rows: Iterable[sqlite3.Row] = cur.fetchall()
        headers = [col[0] for col in cur.description or []]
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for row in rows:
            writer.writerow([row[h] for h in headers])
    return out_csv


if __name__ == "__main__":
    test_db = DATA_DIR / "test_business.db"
    if test_db.exists():
        test_db.unlink()
    init_db(test_db)
    assert szl_to_cents("12500") == 1_250_000
    assert cents_to_szl(1_250_000) == "E12,500.00"
    bak = backup_db(test_db)
    assert bak.exists()
    print("db.py OK ->", bak)
