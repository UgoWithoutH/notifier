import json
from datetime import date, timedelta

from playwright.sync_api import sync_playwright

from diversification import income_marketplace_diversification as m
from shared.browser_stealth import apply_stealth, get_context_options, get_launch_options

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True, **get_launch_options())
    ss = str(m.STORAGE_STATE_FILE) if m.STORAGE_STATE_FILE.exists() else None
    context = browser.new_context(storage_state=ss, **get_context_options(browser))
    apply_stealth(context)
    page = context.new_page()
    token = m.login(page)
    overview = m.fetch_investor_details(page, token)
    print("OVERVIEW", json.dumps(overview, default=str))
    tx = m.fetch_all_statement_transactions(page, token, date(2020, 1, 1), date.today())
    print("TOTAL_ROWS", len(tx))
    names = {}
    for t in tx:
        names.setdefault((t["account_type"], t["account_type_name"]), []).append(t)
    for k, v in names.items():
        print("TYPE", k, "count", len(v), "sum", round(sum(x["amount"] for x in v), 2))
    for t in sorted(tx, key=lambda x: x["date"]):
        if t["account_type"] in (m.BONUS_TYPE, m.DEPOSIT_TYPE) or t["account_type"] not in m.CASH_IN_TYPES | m.CASH_OUT_TYPES:
            print("ROW", t)
    browser.close()
