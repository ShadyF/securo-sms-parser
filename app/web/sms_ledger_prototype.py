"""PROTOTYPE — throwaway. Six variants of the SMS list with per-ledger status.

Question: how should the SMS list show where each SMS was written (Securo,
Sure), filter by that, bulk-write ticked SMS to a chosen ledger with a
preview, and write one SMS from its detail?

Six variants of the SMS page, switchable via `?variant=1..6`, on the existing
`/sms` route. Only active when SMS_LEDGER_PROTOTYPE=1; branch
`prototype/sms-ledger-v2`, never main.

All data here is synthetic and in memory: no database reads, no migrations,
no real writes. Ledger status is a pure function of the message id.
Assumption: Sure was added on 20 Nov 2026 and is now the active ledger, so
older SMS sit in Securo only and are the backfill candidates.
"""

import os
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Request
from fastapi.templating import Jinja2Templates

templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))

VARIANTS = {
    1: "Ledger table",
    2: "Coverage matrix",
    3: "Triage split",
    4: "Backfill job",
    5: "Day journal",
    6: "Board",
}
LEDGERS = {"securo": "Securo", "sure": "Sure"}
ACTIVE_LEDGER = "sure"
SURE_ADDED = datetime(2026, 11, 20)
STATES = ["written", "pending", "failed", "none"]
STATE_LABEL = {"written": "Written", "pending": "Pending", "failed": "Failed", "none": "Not written"}
STATE_TONE = {"written": "ok", "pending": "amb", "failed": "bad", "none": "mut"}


def enabled() -> bool:
    return os.environ.get("SMS_LEDGER_PROTOTYPE") == "1"


# Synthetic rules: (sender, position) -> rule. A missing ledger account makes
# that ledger refuse the write.
# Each ledger keeps its own account names, so the same rule can point at
# differently named accounts in Securo and Sure.
MONEY = r"(?P<currency>[A-Z]{3}) (?P<amount>[\d,]+\.\d{2})"
RULES = {
    ("HARBORBK", 1): {"id": 11, "type": "outflow", "securo": "Harbor Current", "sure": "Harbor Checking",
                      "regex": r"Card ending (?P<card>\d{4}) charged " + MONEY + r" at (?P<payee>[A-Z0-9 ]+?) on (?P<day>\d{2})/(?P<month>\d{2})\."},
    ("HARBORBK", 2): {"id": 12, "type": "inflow", "securo": "Harbor Current", "sure": "Harbor Checking",
                      "regex": r"Salary credit " + MONEY + r" to acct \*\*(?P<acct>\d{4})", "label": "Salary credit"},
    ("CEDARPAY", 1): {"id": 21, "type": "outflow", "securo": "Cedar Visa", "sure": "Cedar Visa ··88",
                      "regex": r"You paid " + MONEY + r" to (?P<payee>[A-Z0-9 ]+?)\. Ref (?P<ref>\d+)"},
    # Made after Sure arrived; nobody picked a Securo account for it.
    ("CEDARPAY", 2): {"id": 22, "type": "inflow", "securo": None, "sure": "Cedar Visa ··88",
                      "regex": r"Refund " + MONEY + r" from (?P<payee>[A-Z0-9 ]+?) credited"},
    ("ORBITCARD", 1): {"id": 31, "type": "outflow", "securo": "Orbit Wallet", "sure": "Orbit Wallet",
                       "regex": r"Purchase " + MONEY + r" at (?P<payee>[A-Z0-9 ]+?) approved"},
    # Older rule; never given a Sure account.
    ("ORBITCARD", 2): {"id": 32, "type": "inflow", "securo": "Orbit Wallet", "sure": None,
                       "regex": r"Cashback " + MONEY + r" added", "label": "Cashback"},
    # Transfer rule: this leg on the rule's account, the opposite leg on the destination.
    ("MERIDIAN", 1): {"id": 41, "type": "transfer", "transfer": True,
                      "securo": "Meridian Current", "sure": "Meridian Checking",
                      "to": {"securo": "Meridian Savings", "sure": "Meridian Savings"},
                      "regex": r"Transfer " + MONEY + r" from Current to Savings", "label": "Transfer to Savings"},
    # Not a rule: LLM parses of a sender with no rule yet. The accounts come
    # from the approved suggestion.
    ("LUMENBANK", None): {"id": None, "type": "outflow", "llm": True, "securo": "Lumen Debit", "sure": "Lumen Debit"},
}

# Per-ledger category names and where the pick came from (synthetic).
CATEGORIES = {
    "GREENLEAF MARKET": ("Groceries", "Food & Groceries", "Payee memory"),
    "CITY PARKING": ("Transport", "Car & Parking", "Payee memory"),
    "FUEL STOP 21": ("Fuel", "Car & Parking", "LLM pick"),
    "NORTHSIDE PHARMACY": ("Health", "Health", "Payee memory"),
    "BLUE KETTLE CAFE": ("Eating out", "Dining", "LLM pick"),
    "METRO TRANSIT": ("Transport", "Transit", "Payee memory"),
    "BOOKNOOK": (None, None, "None: no category fit"),
    "PIXEL ARCADE": ("Entertainment", "Fun", "LLM pick"),
    "Salary credit": ("Salary", "Income", "Payee memory"),
    "Cashback": (None, None, "None: no category fit"),
    "Transfer to Savings": ("Transfers", "Transfers", "Transfer rule"),
}
LLM_INFO = {
    12: {"provider": "OpenRouter", "suggestion": 7, "verdict": "Format variation"},
    30: {"provider": "OpenRouter", "suggestion": 4, "verdict": "Format variation"},
    44: {"provider": "Ollama", "suggestion": None, "verdict": "One-off format, no rule proposed"},
}

PAYEES = ["GREENLEAF MARKET", "CITY PARKING", "FUEL STOP 21", "NORTHSIDE PHARMACY",
          "BLUE KETTLE CAFE", "METRO TRANSIT", "BOOKNOOK", "PIXEL ARCADE"]


def _kind(i: int):
    """(sender, rule position or None, parse status) for list index i."""
    if i in (5, 19, 33, 47, 58):
        return ["ORBITCARD", "HARBORBK", "CEDARPAY", "ORBITCARD", "HARBORBK"][[5, 19, 33, 47, 58].index(i)], None, "unparsed"
    if i in (8, 26, 41, 54):
        return None, None, "duplicate"
    if i in LLM_INFO:
        return "LUMENBANK", None, "parsed"
    cycle = [("HARBORBK", 1), ("CEDARPAY", 1), ("ORBITCARD", 1), ("HARBORBK", 1), ("CEDARPAY", 2),
             ("ORBITCARD", 2), ("MERIDIAN", 1), ("HARBORBK", 2), ("CEDARPAY", 1), ("ORBITCARD", 1), ("HARBORBK", 1)]
    sender, pos = cycle[(i * 7) % len(cycle)]
    return sender, pos, "parsed"


def _body(sender: str, pos, i: int, amount: str, payee: str, received: datetime) -> str:
    if sender == "LUMENBANK":
        return f"Lumen: POS debit {amount} USD | merchant: {payee} | {received:%d-%m} | card x5530"
    if pos is None:
        return {
            "ORBITCARD": "ORBIT: Your December statement is ready. Minimum due USD 120.00 by 28/12.",
            "HARBORBK": "HarborBank: One-time code 4417 for online login. Never share this code.",
            "CEDARPAY": "Cedar Pay: Double points on every tap this weekend. Reply STOP to opt out.",
        }[sender]
    return {
        ("HARBORBK", 1): f"HarborBank: Card ending 4821 charged USD {amount} at {payee} on {received:%d/%m}. Avail bal USD 1,{200 + i:03d}.55",
        ("HARBORBK", 2): f"HarborBank: Salary credit USD {amount} to acct **7710. Avail bal USD 4,{100 + i:03d}.10",
        ("CEDARPAY", 1): f"Cedar Pay: You paid USD {amount} to {payee}. Ref 88{i:03d}.",
        ("CEDARPAY", 2): f"Cedar Pay: Refund USD {amount} from {payee} credited to your card.",
        ("ORBITCARD", 1): f"ORBIT: Purchase USD {amount} at {payee} approved. Card *0932.",
        ("ORBITCARD", 2): f"ORBIT: Cashback USD {amount} added to your wallet.",
        ("MERIDIAN", 1): f"Meridian: Transfer USD {amount} from Current to Savings completed.",
    }[(sender, pos)]


def _natural_states(i: int, received: datetime):
    """Realistic (securo, sure) states before coverage overrides."""
    h = (i * 37 + 11) % 23
    if received >= SURE_ADDED:
        # Sure is active: new SMS land there; a few were also sent to Securo by hand.
        sure = "pending" if i == 0 else ("failed" if h == 4 else "written")
        securo = "written" if h in (2, 9) else "none"
    else:
        securo = "failed" if h == 6 else "written"
        sure = "written" if h in (1, 3, 5, 13, 17) else ("failed" if h == 8 else "none")
    return securo, sure


def _build():
    base = datetime(2026, 12, 23, 18, 40)
    rows = []
    for i in range(64):
        # Three SMS share a day, days five apart: about 3.5 months in all.
        received = base - timedelta(days=(i // 3) * 5, hours=(i % 3) * 3, minutes=(i * 13) % 50)
        mid = 2400 - i
        sender, pos, parse = _kind(i)
        amount = "{:,.2f}".format(((i * 4111) % 9000) / 100 + 3)
        if (sender, pos) == ("HARBORBK", 2):
            amount = "3,200.00"
        if (sender, pos) == ("MERIDIAN", 1):
            amount = "500.00"
        if sender == "LUMENBANK":
            amount = "{:,.2f}".format(((i * 977) % 6000) / 100 + 5)
        payee = PAYEES[(i * 3) % len(PAYEES)]
        rows.append({"id": mid, "i": i, "sender": sender, "pos": pos, "parse": parse,
                     "received_at": received, "day": received.date(), "amount": amount, "payee": payee})

    # Duplicates copy an older parsed SMS body and sender.
    for row in rows:
        if row["parse"] == "duplicate":
            original = next(r for r in rows if r["i"] > row["i"] + 2 and r["parse"] == "parsed")
            row.update(sender=original["sender"], dup_of=original["id"], src=original)

    for row in rows:
        src = row.get("src", row)
        row["body"] = _body(src["sender"], src["pos"], src["i"], src["amount"], src["payee"], src["received_at"])
        row["rule"] = RULES.get((row["sender"], row["pos"])) if row["parse"] == "parsed" else None
        if row["rule"] and row["rule"].get("llm"):
            row["llm"] = LLM_INFO[row["i"]]
            row["parsed_by"] = "LLM (%s)" % row["llm"]["provider"]
        elif row["rule"]:
            row["parsed_by"] = "Rule #%d" % row["pos"]
        if row["parse"] == "parsed":
            securo, sure = _natural_states(row["i"], row["received_at"])
        else:
            securo, sure = "none", "none"
        row["state"] = {"securo": securo, "sure": sure}

    # Coverage: every (securo, sure) pair appears on a writable parsed SMS.
    # Only the common pair (written, none) donates rows, so no pair is lost.
    seen = {(r["state"]["securo"], r["state"]["sure"]) for r in rows if r["parse"] == "parsed"}
    spare = [r for r in rows if r["parse"] == "parsed" and r["rule"]["securo"] and r["rule"]["sure"]
             and (r["state"]["securo"], r["state"]["sure"]) == ("written", "none") and r["i"] % 2 == 1]
    for pair in [(a, b) for a in STATES for b in STATES]:
        if pair not in seen and spare:
            r = spare.pop(0)
            r["state"] = {"securo": pair[0], "sure": pair[1]}
            seen.add(pair)

    # A ledger the rule has no account for was never written.
    for row in rows:
        for led in LEDGERS:
            if row["rule"] and not row["rule"][led]:
                row["state"][led] = "none"
        row["ledgers"] = {led: _record(row, led) for led in LEDGERS}
    return rows


def _record(row, led):
    state = row["state"][led]
    rec = {"state": state, "label": STATE_LABEL[state], "tone": STATE_TONE[state],
           "ref": None, "when": None, "error": None, "attempts": 0}
    if state == "written":
        rec["ref"] = ("tx_%06x" % (row["id"] * 7919))[:9] if led == "securo" else "sure-%d" % (row["id"] * 3 + 10000)
        rec["when"] = row["received_at"] + timedelta(seconds=40) if (led == "securo") == (row["received_at"] < SURE_ADDED) else datetime(2026, 12, 2, 21, 15)
        rec["attempts"] = 1
    elif state == "failed":
        rec["error"] = "Securo MCP 401: token expired" if led == "securo" else "Sure API 502: Bad Gateway"
        rec["attempts"] = 5
        rec["when"] = row["received_at"] + timedelta(minutes=30)
    elif state == "pending":
        rec["attempts"] = 1
    return rec


MESSAGES = _build()
BY_ID = {m["id"]: m for m in MESSAGES}


def verdict(message, led: str):
    """(outcome, reason) for writing one SMS to one ledger: write | skip | refuse."""
    name = LEDGERS[led]
    if message["parse"] == "unparsed":
        return "refuse", "Unparsed SMS: nothing to write"
    if message["parse"] == "duplicate":
        return "refuse", "Duplicate of an earlier SMS"
    if not message["rule"][led]:
        if message["rule"].get("llm"):
            return "refuse", "The LLM parse has no %s account" % name
        return "refuse", "Rule #%d (%s) has no %s account" % (message["pos"], message["sender"], name)
    state = message["state"][led]
    if state == "written":
        return "skip", "Already in %s" % name
    if state == "pending":
        return "skip", "A %s write is already in progress" % name
    if state == "failed":
        return "write", "Retry: last %s write failed" % name
    return "write", "New in %s" % name


def preview(ids, led: str):
    """Grouped preview for a bulk write: outcome -> reason -> messages."""
    groups = {"write": {}, "skip": {}, "refuse": {}}
    for mid in ids:
        message = BY_ID.get(mid)
        if message is None:
            continue
        outcome, reason = verdict(message, led)
        groups[outcome].setdefault(reason, []).append(message)
    counts = {k: sum(len(v) for v in g.values()) for k, g in groups.items()}
    return {"ledger": led, "name": LEDGERS[led], "groups": groups, "counts": counts, "total": sum(counts.values())}


def _llm_marks(body: str, fields: list):
    """Highlight the LLM's extracted values where they occur in the body.

    The LLM returns values, not spans, so each value is found by text search;
    the slot numbers reuse the regex legend palette.
    """
    from markupsafe import Markup, escape

    spans = []
    legend = []
    for slot, (name, value) in enumerate(fields, start=1):
        start = body.find(value)
        legend.append((name, value, "rg%d" % slot))
        if start >= 0:
            spans.append((start, start + len(value), slot))
    out, last = [], 0
    for start, end, slot in sorted(spans):
        out.append(escape(body[last:start]))
        out.append(Markup('<mark class="m%d">%s</mark>') % (slot, body[start:end]))
        last = end
    out.append(escape(body[last:]))
    return Markup("".join(str(part) for part in out)), legend


def explain(message):
    """How one SMS was parsed: who parsed it, what was extracted, and the
    transaction each ledger gets. Shared fields are listed once; account and
    category are per ledger because each ledger has its own lists."""
    # Lazy import: sms_browser imports this module at load time.
    from app.web.sms_browser import highlight_body, highlight_regex, regex_legend

    m = message
    out = {"kind": m["parse"], "legend": [], "body_html": m["body"], "shared": [], "per_ledger": []}
    if m["parse"] == "duplicate":
        out.update(kind="duplicate", original=m["dup_of"])
        return out
    if m["parse"] == "unparsed":
        return out

    rule = m["rule"]
    payee = None
    date = m["received_at"].strftime("%d %b %Y")
    date_note = "Receive date"
    if rule.get("llm"):
        fields = [("amount", m["amount"]), ("currency", "USD"), ("payee", m["payee"]),
                  ("date", m["received_at"].strftime("%d-%m")), ("type", "debit → outflow")]
        out["body_html"], out["legend"] = _llm_marks(m["body"], fields)
        out["kind"] = "llm"
        out["llm"] = m["llm"]
        payee = m["payee"]
        date_note = "From the SMS (LLM)"
    else:
        out["kind"] = "rule"
        out["rule"] = {
            "pos": m["pos"], "sender": m["sender"], "type": rule["type"],
            "transfer": rule.get("transfer", False), "id": rule["id"],
            "regex_html": highlight_regex(rule["regex"]),
            # The rules page opens on a sender's ordered rule list; there is
            # no full-page URL that opens one rule's editor.
            "url": "/rules?sender=%s" % m["sender"],
        }
        out["body_html"] = highlight_body(m["body"], rule["regex"])
        out["legend"] = regex_legend(rule["regex"], m["body"])
        names = {name for name, _, _ in out["legend"]}
        if "payee" in names:
            payee = m["payee"]
        if {"day", "month"} <= names:
            date_note = "day + month groups; year from receive date"

    label = payee or rule.get("label", "")
    sign = {"outflow": "−", "inflow": "+"}.get(rule["type"], "")
    out["shared"] = [
        ("Date", date, date_note),
        ("Amount", "%s%s" % (sign, m["amount"]), "amount group" if not rule.get("llm") else "LLM"),
        ("Currency", "USD", "currency group" if not rule.get("llm") else "LLM"),
        ("Type", "Transfer" if rule.get("transfer") else rule["type"].capitalize(),
         "Transfer rule" if rule.get("transfer") else ("Rule setting" if not rule.get("llm") else "LLM")),
        ("Payee", payee or "—", "payee group" if payee and not rule.get("llm") else ("LLM" if payee else "No payee group")),
        ("Description", label or "—", ("Copied from payee" + ("" if rule.get("llm") else " (no description group)")) if payee else "Rule label"),
    ]

    cat = CATEGORIES.get(label, (None, None, "None: no category fit"))
    rows = [("Account", {led: rule[led] for led in LEDGERS})]
    if rule.get("transfer"):
        rows.append(("Transfer to", dict(rule["to"])))
    rows.append(("Category", {"securo": cat[0], "sure": cat[1]}))
    out["per_ledger"] = [(name, vals, len(set(vals.values())) > 1) for name, vals in rows]
    out["cat_source"] = cat[2]
    return out


def _matches(message, params, skip=()):
    if "sender" not in skip and params.get("sender") and message["sender"] != params["sender"]:
        return False
    if "parse" not in skip and params.get("parse"):
        # "cant" groups the SMS no ledger can take: unparsed and duplicates.
        if params["parse"] == "cant":
            if message["parse"] == "parsed":
                return False
        elif message["parse"] != params["parse"]:
            return False
    for led in LEDGERS:
        want = params.get(led)
        if led in skip or not want:
            continue
        state = message["state"][led]
        if want == "missing":
            # "Not in X yet": writable later, i.e. not written and not pending.
            if state not in ("none", "failed") or message["parse"] != "parsed":
                return False
        elif state != want:
            return False
    return True


FILTER_KEYS = ["sender", "parse", "securo", "sure"]


def render(request: Request, message_id=None):
    qp = request.query_params
    params = {k: qp.get(k) or None for k in FILTER_KEYS + ["sms", "all", "to", "step", "one", "ostep", "view"]}
    try:
        variant = int(qp.get("variant", "1"))
    except ValueError:
        variant = 1
    if variant not in VARIANTS:
        variant = 1
    ticked = [int(x) for x in qp.getlist("ids") if x.isdigit()]

    listed = [m for m in MESSAGES if _matches(m, params)]
    selected_ids = [m["id"] for m in listed] if params["all"] == "1" else [i for i in ticked if i in BY_ID]
    target = params["to"] if params["to"] in LEDGERS else "sure"

    sms = message_id or (int(params["sms"]) if (params["sms"] or "").isdigit() else None)
    detail = BY_ID.get(sms) if sms else None

    def url(**changes):
        """The current page URL with some params changed (None drops one)."""
        state = {k: v for k, v in params.items() if v}
        state["variant"] = str(variant)
        ids = ticked
        for key, value in changes.items():
            if key == "ids":
                ids = value or []
            elif value is None:
                state.pop(key, None)
            else:
                state[key] = str(value)
        pairs = list(state.items()) + [("ids", str(i)) for i in ids]
        return "/sms?" + urlencode(pairs)

    # Counts per ledger state follow the other filters, so the numbers on a
    # filter control say what picking it would show.
    counts = {}
    for led in LEDGERS:
        pool = [m for m in MESSAGES if _matches(m, params, skip=(led,))]
        counts[led] = {s: sum(1 for m in pool if m["state"][led] == s and m["parse"] == "parsed") for s in STATES}
        counts[led]["missing"] = counts[led]["none"] + counts[led]["failed"]
        counts[led]["cant"] = sum(1 for m in pool if m["parse"] != "parsed")
    matrix_pool = [m for m in MESSAGES if _matches(m, params, skip=("securo", "sure")) and m["parse"] == "parsed"]
    matrix = {a: {b: sum(1 for m in matrix_pool if m["state"]["securo"] == a and m["state"]["sure"] == b) for b in STATES} for a in STATES}

    ctx = {
        "variant": variant,
        "variants": VARIANTS,
        "p": params,
        "messages": listed,
        "all_messages": MESSAGES,
        "total": len(MESSAGES),
        "senders": sorted({m["sender"] for m in MESSAGES}),
        "ticked": set(selected_ids),
        "selected_ids": selected_ids,
        "target": target,
        # Both ledgers' outcome for the current selection, for variants that
        # show the choice of target with its consequences side by side.
        "sel": {led: preview(selected_ids, led) for led in LEDGERS},
        "bulk": preview(selected_ids, target) if params["step"] in ("preview", "done") else None,
        "detail": detail,
        "why": explain(detail) if detail else None,
        "one": preview([detail["id"]], params["one"]) if detail and params["one"] in LEDGERS else None,
        "verdict": verdict,
        "counts": counts,
        "matrix": matrix,
        "ledgers": LEDGERS,
        "active": ACTIVE_LEDGER,
        "states": STATES,
        "state_label": STATE_LABEL,
        "state_tone": STATE_TONE,
        "url": url,
        "nav_active": "sms",
        "sure_added": SURE_ADDED,
    }
    return templates.TemplateResponse(request, "sms/prototype_ledger/v%d.html" % variant, ctx)
