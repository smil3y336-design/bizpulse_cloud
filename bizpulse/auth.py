from __future__ import annotations

import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from bizpulse.db import DEFAULT_DB_PATH, get_conn, init_db, utc_now_iso

try:
    from argon2 import PasswordHasher
    from argon2.exceptions import VerifyMismatchError
    _ARGON2_HASHER: PasswordHasher | None = PasswordHasher()
except Exception:
    _ARGON2_HASHER = None

try:
    import bcrypt
except Exception:
    bcrypt = None  # type: ignore[assignment]

MAX_FAILED_ATTEMPTS = 5
LOCKOUT_MINUTES = 15


def hash_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < 4:
        raise ValueError("Password/PIN must be at least 4 characters.")
    if _ARGON2_HASHER is not None:
        return "argon2$" + _ARGON2_HASHER.hash(password)
    if bcrypt is not None:
        digest = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt())
        return "bcrypt$" + digest.decode("utf-8")
    salt = os.urandom(16).hex()
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000).hex()
    return f"pbkdf2${salt}${derived}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not password or not stored_hash:
        return False
    if stored_hash.startswith("argon2$") and _ARGON2_HASHER is not None:
        try:
            return _ARGON2_HASHER.verify(stored_hash.removeprefix("argon2$"), password)
        except VerifyMismatchError:
            return False
    if stored_hash.startswith("bcrypt$") and bcrypt is not None:
        try:
            return bcrypt.checkpw(password.encode("utf-8"), stored_hash.removeprefix("bcrypt$").encode("utf-8"))
        except Exception:
            return False
    if stored_hash.startswith("pbkdf2$"):
        _, salt, expected = stored_hash.split("$", 2)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000).hex()
        return hmac.compare_digest(actual, expected)
    return False


def create_business_and_owner(
    business_name: str,
    category: str,
    owner_email: str,
    owner_name: str,
    password: str,
    db_path: Path = DEFAULT_DB_PATH,
) -> tuple[int, int]:
    now = utc_now_iso()
    email_norm = owner_email.strip().lower()
    pw_hash = hash_password(password)
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO businesses (name, category, currency_code, currency_symbol, created_at, updated_at)
            VALUES (?, ?, 'SZL', 'E', ?, ?)
            """,
            (business_name.strip(), category.strip() or "General", now, now),
        )
        biz_id = int(cur.lastrowid)
        u_cur = conn.execute(
            """
            INSERT INTO users (business_id, email, full_name, password_hash, role, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'owner', ?, ?)
            """,
            (biz_id, email_norm, owner_name.strip(), pw_hash, now, now),
        )
        user_id = int(u_cur.lastrowid)
        conn.execute("UPDATE businesses SET created_by = ? WHERE id = ?", (user_id, biz_id))
        conn.execute("UPDATE users SET created_by = ? WHERE id = ?", (user_id, user_id))
    return biz_id, user_id


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def verify_login(email: str, password: str, db_path: Path = DEFAULT_DB_PATH) -> dict[str, Any]:
    email_norm = email.strip().lower()
    now_dt = datetime.now(timezone.utc)
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

    with get_conn(db_path) as conn:
        row = conn.execute(
            """
            SELECT u.id, u.business_id, u.email, u.full_name, u.password_hash, u.role,
                   u.failed_attempts, u.locked_until, u.is_active, b.name AS business_name, b.currency_symbol
            FROM users u
            JOIN businesses b ON b.id = u.business_id
            WHERE u.email = ?
            """,
            (email_norm,),
        ).fetchone()

        if row is None or not row["is_active"]:
            raise PermissionError("Invalid email or inactive account.")

        locked_dt = _parse_iso(row["locked_until"])
        if locked_dt is not None and now_dt < locked_dt:
            raise PermissionError(f"Account temporarily locked until {row['locked_until']} UTC.")

        if not verify_password(password, row["password_hash"]):
            attempts = int(row["failed_attempts"]) + 1
            locked_until = None
            if attempts >= MAX_FAILED_ATTEMPTS:
                locked_until = (now_dt + timedelta(minutes=LOCKOUT_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
                attempts = 0
            conn.execute(
                "UPDATE users SET failed_attempts = ?, locked_until = ?, updated_at = ? WHERE id = ?",
                (attempts, locked_until, now_str, row["id"]),
            )
            raise PermissionError("Invalid email or password.")

        conn.execute(
            "UPDATE users SET failed_attempts = 0, locked_until = NULL, updated_at = ? WHERE id = ?",
            (now_str, row["id"]),
        )
        return {
            "user_id": int(row["id"]),
            "business_id": int(row["business_id"]),
            "email": row["email"],
            "name": row["full_name"],
            "role": row["role"],
            "business_name": row["business_name"],
            "currency_symbol": row["currency_symbol"],
        }


def require_role(user: dict[str, Any] | None, allowed_roles: tuple[str, ...] | list[str]) -> None:
    if not user or user.get("role") not in set(allowed_roles):
        raise PermissionError("You do not have permission for this action.")


def init_auth_state(session_state: dict[str, Any]) -> None:
    session_state.setdefault("authenticated", False)
    session_state.setdefault("user", None)


def login_user(session_state: dict[str, Any], user_record: dict[str, Any]) -> None:
    session_state["authenticated"] = True
    session_state["user"] = user_record


def logout_user(session_state: dict[str, Any]) -> None:
    session_state["authenticated"] = False
    session_state["user"] = None


if __name__ == "__main__":
    from bizpulse.db import DATA_DIR

    test_db = DATA_DIR / "test_auth.db"
    if test_db.exists():
        test_db.unlink()
    init_db(test_db)
    biz_id, owner_id = create_business_and_owner(
        "Matsapha Corner Shop", "Retail", "owner@shop.sz", "Thabo", "Secret123!", db_path=test_db
    )
    session: dict[str, Any] = {}
    init_auth_state(session)
    user = verify_login("owner@shop.sz", "Secret123!", db_path=test_db)
    login_user(session, user)
    assert session["authenticated"] is True
    assert session["user"]["name"] == "Thabo"
    require_role(session["user"], ("owner",))
    print("auth.py OK -> biz_id:", biz_id, "owner_id:", owner_id)
