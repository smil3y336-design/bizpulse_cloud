from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from bizpulse.analytics import compute_financial_kpis, load_daily_ledger, resolve_window, run_eda 
from bizpulse.auth import (
    create_business_and_owner,
    init_auth_state,
    login_user,
    logout_user,
    require_role,
    verify_login,
)
from bizpulse.db import (
    BACKUPS_DIR,
    DEFAULT_DB_PATH,
    PALETTE,
    backup_db,
    cents_to_szl,
    export_table_csv,
    get_conn,
    init_db,
    restore_db,
    szl_to_cents,
)
from bizpulse.expenses import add_recurring_expense, detect_expense_spikes, record_expense
from bizpulse.forecast import evaluate_forecast_errors, forecast_next_fortnight, save_forecast_run
from bizpulse.inventory import (
    add_product,
    adjust_stock,
    flag_slow_moving_products,
    get_product_profitability,
    low_stock_alerts,
)
from bizpulse.recommendations import generate_recommendations
from bizpulse.sales import record_sale, void_or_refund_sale
from bizpulse.scenarios import simulate_what_if

NAV_ITEMS = [
    "Home — Fortnight Pulse",
    "Sales Management",
    "Expense Management",
    "Products & Inventory",
    "Business Insights (EDA)",
    "Financial Analysis",
    "Forecasting & Predictive Analytics",
    "Recommendations",
    "What-if Simulator",
    "Business Calendar",
    "Settings & Data Management",
]


def _render_login_gate() -> None:
    st.title("BIZPULSE")
    st.caption("Small Business Financial Intelligence & Decision-Support System (SZL)")
    tab_login, tab_register = st.tabs(["Login", "Register Business & Owner"])

    with tab_login:
        with st.form("login_form"):
            email = st.text_input("Email")
            password = st.text_input("Password / PIN", type="password")
            submitted = st.form_submit_button("Sign In")
        if submitted:
            try:
                user = verify_login(email, password)
                login_user(st.session_state, user)
                st.rerun()
            except Exception as exc:
                st.error(str(exc))

    with tab_register:
        with st.form("register_form"):
            biz_name = st.text_input("Business Name")
            category = st.text_input("Business Category", value="Retail")
            owner_name = st.text_input("Your Name")
            owner_email = st.text_input("Owner Email")
            owner_pass = st.text_input("Password / PIN (min 4 chars)", type="password")
            reg_sub = st.form_submit_button("Create Business")
        if reg_sub:
            try:
                create_business_and_owner(biz_name, category, owner_email, owner_name, owner_pass)
                user = verify_login(owner_email, owner_pass)
                login_user(st.session_state, user)
                st.rerun()
            except Exception as exc:
                st.error(str(exc))


def _load_products(biz_id: int) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM products WHERE business_id = ? AND is_active = 1 ORDER BY name ASC",
            (biz_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def main() -> None:
    st.set_page_config(page_title="BizPulse", layout="wide")
    init_db()
    init_auth_state(st.session_state)

    if not st.session_state.get("authenticated"):
        _render_login_gate()
        return

    user = st.session_state["user"]
    biz_id = int(user["business_id"])
    sym = user.get("currency_symbol", "E")

    with st.sidebar:
        st.markdown("## BIZPULSE")
        st.caption(f"{user['business_name']} · {user['role'].upper()}")
        page = st.radio("Navigation", NAV_ITEMS, label_visibility="collapsed")
        st.divider()
        anchor_date = st.date_input("Anchor / Calendar Date", value=date.today())
        mode = st.selectbox(
            "Period Mode",
            ["rolling_14", "fixed_14", "rolling_28", "rolling_30"],
            format_func=lambda m: {
                "rolling_14": "Rolling 14-day (Fortnight)",
                "fixed_14": "Fixed 2-week",
                "rolling_28": "28-day view",
                "rolling_30": "30-day view",
            }[m],
        )
        start_s, end_s = resolve_window(anchor_date, mode=mode)
        st.caption(f"Window: {start_s} -> {end_s}")
        if st.button("Logout"):
            logout_user(st.session_state)
            st.rerun()

    kpis = compute_financial_kpis(biz_id, start_s, end_s)
    fc = forecast_next_fortnight(biz_id, end_s, history_days=56)
    alerts = low_stock_alerts(biz_id, as_of_date=end_s)

    if page == "Home — Fortnight Pulse":
        st.header(f"Hello, {user['name']}.")
        if alerts:
            names = ", ".join(f"{a['name']} ({a['stock_qty']} left)" for a in alerts[:5])
            st.warning(f"Low-stock alert ({len(alerts)} SKU(s)): {names}")

        c1, c2, c3, c4, c5, c6 = st.columns(6)
        c1.metric("TOTAL SALES", cents_to_szl(kpis["revenue_cents"], sym))
        c2.metric("COGS", cents_to_szl(kpis["cogs_cents"], sym))
        c3.metric("GROSS PROFIT", cents_to_szl(kpis["gross_profit_cents"], sym))
        c4.metric("OPERATING EXPENSES", cents_to_szl(kpis["expenses_cents"], sym))
        c5.metric("NET OPERATING PROFIT", cents_to_szl(kpis["net_operating_profit_cents"], sym))
        c6.metric("NEXT 14-DAY FORECAST", cents_to_szl(fc["predicted_profit_cents"], sym))

        ledger = load_daily_ledger(biz_id, start_s, end_s)
        fig = go.Figure()
        fig.add_trace(go.Bar(x=ledger["date"], y=ledger["revenue_cents"] / 100, name="Sales", marker_color=PALETTE["sales"]))
        fig.add_trace(go.Bar(x=ledger["date"], y=ledger["expenses_cents"] / 100, name="Expenses", marker_color=PALETTE["expenses"]))
        fig.add_trace(go.Scatter(x=ledger["date"], y=ledger["net_profit_cents"] / 100, name="Net Profit", line=dict(color=PALETTE["profit"], width=3)))
        fig.update_layout(barmode="group", height=360, title="Daily Sales, Expenses & Net Profit (SZL)")
        st.plotly_chart(fig, use_container_width=True)

    elif page == "Sales Management":
        st.header("Sales Management")
        products = _load_products(biz_id)
        if not products:
            st.info("Add active products under Products & Inventory first.")
        else:
            prod_map = {f"{p['sku']} — {p['name']} (Stock: {p['stock_qty']})": p for p in products}
            with st.form("sale_form"):
                sale_date = st.date_input("Sale Date", value=date.today())
                selected_label = st.selectbox("Product", list(prod_map.keys()))
                qty = st.number_input("Quantity", min_value=1, value=1, step=1)
                allow_oversell = st.checkbox("Allow oversell warning override", value=False)
                notes = st.text_input("Notes (optional)")
                ok = st.form_submit_button("Record Sale")
            if ok:
                try:
                    prod = prod_map[selected_label]
                    sid = record_sale(
                        biz_id,
                        [{"product_id": prod["id"], "qty": int(qty)}],
                        sale_date=sale_date,
                        notes=notes or None,
                        created_by=user["user_id"],
                        allow_oversell=allow_oversell,
                    )
                    st.success(f"Sale #{sid} recorded.")
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))

        with get_conn() as conn:
            sales_rows = conn.execute(
                "SELECT id, sale_date, status, total_revenue_cents, total_cogs_cents, notes FROM sales WHERE business_id = ? ORDER BY sale_date DESC, id DESC LIMIT 100",
                (biz_id,),
            ).fetchall()
        if sales_rows:
            df_s = pd.DataFrame([dict(r) for r in sales_rows])
            df_s["revenue"] = df_s["total_revenue_cents"].apply(lambda c: cents_to_szl(c, sym))
            df_s["cogs"] = df_s["total_cogs_cents"].apply(lambda c: cents_to_szl(c, sym))
            st.dataframe(df_s[["id", "sale_date", "status", "revenue", "cogs", "notes"]], use_container_width=True)

            void_id = st.number_input("Sale ID to Void/Refund", min_value=1, step=1)
            void_status = st.selectbox("Action", ["voided", "refunded"])
            if st.button("Apply Void/Refund"):
                try:
                    require_role(user, ("owner",))
                    void_or_refund_sale(int(void_id), biz_id, status=void_status, updated_by=user["user_id"])
                    st.success(f"Sale #{int(void_id)} marked {void_status}.")
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))

    elif page == "Expense Management":
        st.header("Expense Management")
        with st.form("expense_form"):
            exp_date = st.date_input("Expense Date", value=date.today())
            cat = st.selectbox("Category", ["rent", "electricity", "transport", "wages", "supplies", "other"])
            amt = st.number_input("Amount (SZL)", min_value=0.0, value=0.0, step=10.0)
            status = st.selectbox("Payment Status", ["paid", "pending", "overdue"])
            due_date = st.date_input("Due Date", value=date.today())
            desc = st.text_input("Description")
            rec = st.checkbox("Also save as recurring 14-day bill")
            ok = st.form_submit_button("Save Expense")
        if ok:
            try:
                eid = record_expense(biz_id, cat, amt, expense_date=exp_date, description=desc or None, due_date=due_date, payment_status=status, is_recurring=rec, created_by=user["user_id"])
                if rec:
                    add_recurring_expense(biz_id, cat, amt, next_due_date=due_date, interval_days=14, description=desc or None, created_by=user["user_id"])
                st.success(f"Expense #{eid} saved.")
                st.rerun()
            except Exception as exc:
                st.error(str(exc))

        spikes = detect_expense_spikes(biz_id)
        if spikes:
            st.warning("Expense spikes detected: " + ", ".join(f"{s['category']} ({s['ratio']}x)" for s in spikes))

    elif page == "Products & Inventory":
        st.header("Products & Inventory")
        with st.form("add_prod_form"):
            c1, c2, c3 = st.columns(3)
            sku = c1.text_input("SKU")
            name = c2.text_input("Product Name")
            cat = c3.text_input("Category", value="General")
            c4, c5, c6, c7 = st.columns(4)
            cost = c4.number_input("Unit Cost (SZL)", min_value=0.0, step=1.0)
            price = c5.number_input("Selling Price (SZL)", min_value=0.0, step=1.0)
            qty = c6.number_input("Opening Stock", min_value=0, step=1)
            rop = c7.number_input("Reorder Level", min_value=0, step=1)
            lead = st.number_input("Supplier Lead Time (days)", min_value=0, value=3, step=1)
            if st.form_submit_button("Add Product"):
                try:
                    add_product(biz_id, sku, name, cat, cost, price, stock_qty=int(qty), reorder_level=int(rop), lead_time_days=int(lead), created_by=user["user_id"])
                    st.success("Product added.")
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))

        products = _load_products(biz_id)
        if products:
            st.dataframe(pd.DataFrame(products)[["id", "sku", "name", "category", "stock_qty", "reorder_level", "lead_time_days"]], use_container_width=True)
            st.subheader("Slow-Moving SKUs (28d)")
            slow = flag_slow_moving_products(biz_id, as_of_date=end_s)
            st.write(slow if slow else "No slow-moving products flagged.")

    elif page == "Business Insights (EDA)":
        st.header("Business Insights — Exploratory Data Analysis")
        eda = run_eda(biz_id, start_s, end_s)
        if eda["insufficient_data"]:
            st.info(eda["message"])
        else:
            st.write(eda["interpretations"]["variability"])
            st.write(eda["interpretations"]["correlation"])
            df_d = eda["daily"].copy()
            df_d["revenue_szl"] = df_d["revenue_cents"] / 100.0
            fig = px.histogram(df_d, x="revenue_szl", nbins=10, title="Daily Sales Distribution (SZL)", color_discrete_sequence=[PALETTE["sales"]])
            st.plotly_chart(fig, use_container_width=True)
            if eda["outliers"]:
                st.warning(f"IQR outliers detected: {eda['outliers']}")

    elif page == "Financial Analysis":
        st.header("Financial Analysis & Cash Flow Pulse")
        st.json({k: (cents_to_szl(v, sym) if k.endswith("_cents") else v) for k, v in kpis.items()})
        st.subheader("Product Profitability")
        prof = get_product_profitability(biz_id)
        if prof:
            st.dataframe(pd.DataFrame(prof), use_container_width=True)

    elif page == "Forecasting & Predictive Analytics":
        st.header("Forecasting & Predictive Analytics")
        st.info(f"{fc['reliability_label']} — {fc['caveat']}")
        c1, c2, c3 = st.columns(3)
        c1.metric("Expected 14d Revenue", cents_to_szl(fc["predicted_revenue_cents"], sym))
        c2.metric("Expected 14d Expenses", cents_to_szl(fc["predicted_expenses_cents"], sym))
        c3.metric("Expected 14d Profit", cents_to_szl(fc["predicted_profit_cents"], sym))
        if st.button("Save Forecast Run for Backtesting"):
            run_id = save_forecast_run(biz_id, fc, created_by=user["user_id"])
            st.success(f"Saved forecast run #{run_id}.")
        errs = evaluate_forecast_errors(biz_id)
        if errs:
            st.dataframe(pd.DataFrame(errs), use_container_width=True)

    elif page == "Recommendations":
        st.header("Automated Business Recommendations")
        recs = generate_recommendations(biz_id, start_s, end_s)
        if not recs:
            st.success("No urgent recommendations for this period.")
        for r in recs:
            st.write(f"**[{r['severity'].upper()}] {r['category']} — {r['action']}:** {r['reason']}")

    elif page == "What-if Simulator":
        st.header("What-if Simulator")
        c1, c2, c3 = st.columns(3)
        p_chg = c1.slider("Selling Price %", -30.0, 50.0, 0.0, 1.0)
        v_chg = c2.slider("Sales Volume %", -50.0, 100.0, 0.0, 1.0)
        s_chg = c3.slider("Supplier Cost %", -20.0, 60.0, 0.0, 1.0)
        t_chg = c1.slider("Transport Cost %", -20.0, 80.0, 0.0, 1.0)
        o_chg = c2.slider("Operating Expenses %", -40.0, 50.0, 0.0, 1.0)
        res = simulate_what_if(biz_id, start_s, end_s, p_chg, v_chg, s_chg, t_chg, o_chg)
        b, s = res["baseline"], res["simulated"]
        st.write(f"Baseline Profit: **{cents_to_szl(b['net_operating_profit_cents'], sym)}** -> Simulated Profit: **{cents_to_szl(s['net_operating_profit_cents'], sym)}** (Delta: {cents_to_szl(s['delta_profit_cents'], sym)})")

    elif page == "Business Calendar":
        st.header("Business Calendar — Fortnight Planner")
        prev_start = (date.fromisoformat(start_s) - timedelta(days=14)).isoformat()
        prev_end = (date.fromisoformat(start_s) - timedelta(days=1)).isoformat()
        prev_k = compute_financial_kpis(biz_id, prev_start, prev_end)
        st.write(f"Previous 14d ({prev_start} -> {prev_end}): Sales {cents_to_szl(prev_k['revenue_cents'], sym)} | Profit {cents_to_szl(prev_k['net_operating_profit_cents'], sym)}")
        st.write(f"Active 14d ({start_s} -> {end_s}): Sales {cents_to_szl(kpis['revenue_cents'], sym)} | Profit {cents_to_szl(kpis['net_operating_profit_cents'], sym)}")
        st.write(f"Forecast Next 14d ({fc['forecast_start']} -> {fc['forecast_end']}): Revenue {cents_to_szl(fc['predicted_revenue_cents'], sym)} | Profit {cents_to_szl(fc['predicted_profit_cents'], sym)}")

    elif page == "Settings & Data Management":
        st.header("Settings & Data Management")
        if st.button("One-Click SQLite Backup"):
            try:
                require_role(user, ("owner",))
                bak = backup_db()
                st.success(f"Backup created: {bak.name}")
            except Exception as exc:
                st.error(str(exc))
        tbl = st.selectbox("Export Table to CSV", ["products", "sales", "sale_items", "expenses", "stock_movements", "forecast_runs"])
        if st.button("Export CSV"):
            out = export_table_csv(tbl, BACKUPS_DIR / f"{tbl}.csv")
            st.success(f"Exported to {out}")


if __name__ == "__main__":
    main()
