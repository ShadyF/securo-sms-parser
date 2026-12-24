"""PROTOTYPE (#24): seed synthetic SMS rules into the scratch database. Delete with the branch."""

from app.db import db_session
from app.models import Rule
from app.rules.admin import create_rule

RULES = [
    ("BANKA", r"Purchase of (?P<currency>[A-Z]{3}) (?P<amount>[\d.,]+) at (?P<payee>.+?) on", "outflow", "sec-acc-1", ""),
    ("BANKA", r"Card ending \d+ charged (?P<currency>[A-Z]{3}) (?P<amount>[\d.,]+) at (?P<payee>.+)", "outflow", "sec-acc-2", ""),
    ("BANKA", r"Salary of (?P<currency>[A-Z]{3}) (?P<amount>[\d.,]+) credited from (?P<payee>.+)", "inflow", "sec-acc-1", ""),
    ("BANKA", r"Transfer of (?P<currency>[A-Z]{3}) (?P<amount>[\d.,]+) to (?P<description>savings)", "outflow", "sec-acc-1", "sec-acc-4"),
    ("WALLETB", r"You paid (?P<amount>[\d.,]+) (?P<currency>[A-Z]{3}) to (?P<payee>.+)", "outflow", "sec-acc-3", ""),
    ("WALLETB", r"You received (?P<amount>[\d.,]+) (?P<currency>[A-Z]{3}) from (?P<payee>.+)", "inflow", "sec-acc-3", ""),
]

with db_session() as session:
    if session.query(Rule).count() == 0:
        for sender, regex, kind, acc, to in RULES:
            create_rule(session, sender=sender, regex=regex, account_id=acc, rule_type=kind, to_account_id=to)
    print("rules:", session.query(Rule).count())
