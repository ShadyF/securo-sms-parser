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
RULES = {
    ("HARBORBK", 1): {"type": "outflow", "securo": "Harbor Current", "sure": "Harbor Current"},
    ("HARBORBK", 2): {"type": "inflow", "securo": "Harbor Current", "sure": "Harbor Current"},
    ("CEDARPAY", 1): {"type": "outflow", "securo": "Cedar Visa", "sure": "Cedar Visa"},
    # Made after Sure arrived; nobody picked a Securo account for it.
    ("CEDARPAY", 2): {"type": "inflow", "securo": None, "sure": "Cedar Visa"},
    ("ORBITCARD", 1): {"type": "outflow", "securo": "Orbit Wallet", "sure": "Orbit Wallet"},
    # Older rule; never given a Sure account.
    ("ORBITCARD", 2): {"type": "inflow", "securo": "Orbit Wallet", "sure": None},
    ("MERIDIAN", 1): {"type": "transfer", "securo": "Meridian Current", "sure": "Meridian Current"},
}

PAYEES = ["GREENLEAF MARKET", "CITY PARKING", "FUEL STOP 21", "NORTHSIDE PHARMACY",
          "BLUE KETTLE CAFE", "METRO TRANSIT", "BOOKNOOK", "PIXEL ARCADE"]


def _kind(i: int):
    """(sender, rule position or None, parse status) for list index i."""
    if i in (5, 19, 33, 47, 58):
        return ["ORBITCARD", "HARBORBK", "CEDARPAY", "ORBITCARD", "HARBORBK"][[5, 19, 33, 47, 58].index(i)], None, "unparsed"
    if i in (8, 26, 41, 54):
        return None, None, "duplicate"
    cycle = [("HARBORBK", 1), ("CEDARPAY", 1), ("ORBITCARD", 1), ("HARBORBK", 1), ("CEDARPAY", 2),
             ("ORBITCARD", 2), ("MERIDIAN", 1), ("HARBORBK", 2), ("CEDARPAY", 1), ("ORBITCARD", 1), ("HARBORBK", 1)]
    sender, pos = cycle[(i * 7) % len(cycle)]
    return sender, pos, "parsed"


def _body(sender: str, pos, i: int, amount: str, payee: str) -> str:
    if pos is None:
        return {
            "ORBITCARD": "ORBIT: Your December statement is ready. Minimum due USD 120.00 by 28/12.",
            "HARBORBK": "HarborBank: One-time code 4417 for online login. Never share this code.",
            "CEDARPAY": "Cedar Pay: Double points on every tap this weekend. Reply STOP to opt out.",
        }[sender]
    return {
        ("HARBORBK", 1): f"HarborBank: Card ending 4821 charged USD {amount} at {payee}. Avail bal USD 1,{200 + i:03d}.55",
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
        row["body"] = _body(src["sender"], src["pos"], src["i"], src["amount"], src["payee"])
        row["rule"] = RULES.get((row["sender"], row["pos"])) if row["parse"] == "parsed" else None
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
