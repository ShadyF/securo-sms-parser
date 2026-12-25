"""Settings page (#20): the effective configuration with secrets masked
server-side, the LLM provider status from config only, the Securo token
expiry decoded without verification, and the notification test.

Read-only except one switch: every other value comes from the environment
at request time. The LLM categorization switch (#21 follow-up) is stored in
the app_settings table and flipped here. The raw secret never reaches the template. URLs
keep scheme, host, path, and user name and mask only the password or token
part (approved design). The provider status mirrors config.llm_providers():
the first configured provider runs, there is no fallback on error, and no
provider is ever called from this page. The Ledgers table is the one
place the page reads a ledger: the cached picker lists for their sizes and,
for Sure, the key's scope; an unconfigured ledger is never called.
"""

import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from starlette.responses import RedirectResponse

from app import config, ledger
from app.db import db_session
from app.models import Rule
from app.pipeline import categorize, notify
from app.sure import lists as sure_lists

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))

# Mask shapes from the approved design: a standalone secret and a token-only
# URL userinfo get eight dots, a password inside a URL gets four. The lock
# icon marks every masked part.
SECRET_MASK = "••••••••"
URL_MASK = "••••"
LOCK = '<svg class="i" aria-hidden="true"><use href="#i-lock"/></svg>'
SECRET_MASK_HTML = Markup(f'{LOCK}<span class="msk">{SECRET_MASK}</span>')
URL_MASK_HTML = Markup(f'{LOCK}<span class="msk">{URL_MASK}</span>')

SECRETS_NOTE = Markup(
    'Secrets show as <span class="mono">••••••••</span>; they never reach the browser.'
)

# Amber warning window for the Securo token expiry (owner decision).
TOKEN_WARN_DAYS = 14


def mask_url(value: str) -> Markup:
    """One URL or comma-separated URLs: scheme, host, path, and user name
    stay; the password or token part is masked. Fail closed: a URL that
    cannot be parsed is fully masked, never shown raw."""
    out = []
    for url in (u.strip() for u in value.split(",") if u.strip()):
        out.append(_mask_one(url))
    return Markup(", ".join(str(part) for part in out))


def _mask_one(url: str) -> Markup:
    head, sep, tail = url.partition("://")
    if not sep:
        return SECRET_MASK_HTML
    # The authority ends at the first path, query, or fragment marker.
    cut = len(tail)
    for ch in "/?#":
        index = tail.find(ch)
        if index != -1:
            cut = min(cut, index)
    authority, rest = tail[:cut], tail[cut:]
    if "@" not in authority:
        return Markup(escape(url))
    userinfo, _, hostinfo = authority.rpartition("@")
    if ":" in userinfo:
        # user:password — keep the user name, mask the password.
        masked = Markup(escape(userinfo.partition(":")[0])) + ":" + URL_MASK_HTML + escape("@")
    else:
        # A bare userinfo is the credential itself (the ntfy token): mask all.
        masked = SECRET_MASK_HTML + escape("@")
    return Markup(escape(head)) + "://" + masked + escape(hostinfo) + escape(rest)


def _looks_like_jwt(token: str) -> bool:
    return len(token.split(".")) == 3


def jwt_expiry(token: str) -> Optional[datetime]:
    """The JWT exp claim decoded server-side, without verifying the signature
    (owner decision). None when the token is not a JWT or carries no usable
    exp: the page then shows plain state, never a crash."""
    if not _looks_like_jwt(token):
        return None
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return datetime.fromtimestamp(float(claims["exp"]), timezone.utc)
    except (ValueError, TypeError, KeyError, OverflowError, OSError):
        return None


def token_expiry(token: str) -> Optional[dict]:
    """The expiry facts for the token row and the index: {"exp", "days",
    "tone", "text"}, or None when no exp claim is readable. Amber under
    TOKEN_WARN_DAYS; expired reads expired."""
    exp = jwt_expiry(token)
    if exp is None:
        return None
    delta = exp - datetime.now(timezone.utc)
    days = delta.days  # full days remaining, floored
    if days < 0:
        # Expired: count the full days elapsed, truncated toward zero.
        ago = int(-delta.total_seconds() // 86400)
        return {
            "exp": exp,
            "days": days,
            "tone": "bad",
            "text": f"expired {ago} day{'s' if ago != 1 else ''} ago",
        }
    if days == 0:
        text = f"expires {exp:%d %b %Y} · today"
    else:
        text = f"expires {exp:%d %b %Y} · in {days} day{'s' if days != 1 else ''}"
    return {"exp": exp, "days": days, "tone": "amb" if days < TOKEN_WARN_DAYS else "", "text": text}


def _spec_vars(spec: dict) -> list:
    """The spec's variables as settings rows: base URL first when it comes
    from an env var, then key (a secret) and model. A fixed base URL has no
    row here; the card adds it when configured."""
    rows = []
    if spec["base_url_var"]:
        rows.append((spec["base_url_var"], False))
    rows.append((spec["key_var"], True))
    rows.append((spec["model_var"], False))
    return rows


def _provider_cards() -> list:
    """The chain as cards, rendered from config.LLM_PROVIDERS so the page and
    the worker read one spec. The first configured provider is active (jobs.py
    uses providers[0]); the others are standby; an unconfigured card names
    what is missing. Configured state comes from config.llm_providers() so
    the page and the worker agree; the variable list only feeds the rows."""
    configured_names = {p["name"] for p in config.llm_providers()}
    cards = []
    active_found = False
    for spec in config.LLM_PROVIDERS:
        rows = []
        missing = []
        for name, secret in _spec_vars(spec):
            value = os.environ.get(name, "")
            if value:
                rows.append(
                    {
                        "name": name,
                        "value": SECRET_MASK_HTML if secret else escape(value),
                        "why": "set",
                        "why_tone": "",
                        "none": False,
                    }
                )
            else:
                missing.append(name)
                rows.append({"name": name, "none": True})

        # Thinking is optional: show it, but never count it as missing.
        if spec.get("thinking_var"):
            thinking = os.environ.get(spec["thinking_var"], "")
            rows.append(
                {
                    "name": spec["thinking_var"],
                    "value": escape(thinking) if thinking else "not set",
                    "why": "set" if thinking else "optional",
                    "why_tone": "",
                    "none": False,
                }
            )
        configured = spec["name"] in configured_names
        if configured and spec["base_url_var"] is None:
            # The base URL is fixed in code, not an env var.
            rows.append(
                {
                    "name": "base URL",
                    "value": escape(config.OPENROUTER_BASE_URL),
                    "why": "fixed in code",
                    "why_tone": "",
                    "none": False,
                }
            )
        if configured and not active_found:
            state, role, card_class = "active", "Handles every LLM parse", "on"
            active_found = True
        elif configured:
            state = "standby"
            card_class = ""
            prior = [c["label"] for c in cards if c["configured"]]
            if len(prior) == 1:
                role = f"Used only if {prior[0]} is not configured"
            else:
                role = "Used only if both above are not configured"
        else:
            state, card_class = "off", "off"
            count = len(missing)
            if count == 1:
                role = f"Skipped: {missing[0]} is missing"
            elif count == 2:
                role = "Skipped: both variables are missing"
            else:
                role = "Skipped: all three variables are missing"
        cards.append(
            {
                "label": spec["label"],
                "state": state,
                "role": role,
                "card_class": card_class,
                "configured": configured,
                "rows": rows,
            }
        )
    return cards


def _kv_row(name: str, value: str, why: str, why_tone: str = "", secret: bool = False, value_html=None) -> dict:
    """One variable row; an unset value renders as the missing state. value_html
    overrides the rendered value (masked URLs); it must be Markup."""
    if value or value_html is not None:
        return {
            "name": name,
            "value": value_html if value_html is not None else (SECRET_MASK_HTML if secret else escape(value)),
            "why": why,
            "why_tone": why_tone,
            "none": False,
        }
    return {"name": name, "none": True}


# Each ledger's two env vars, in the order the Settings rows list them.
LEDGER_VARS = {
    ledger.SECURO: ("SECURO_MCP_URL", "SECURO_MCP_TOKEN"),
    ledger.SURE: ("SURE_API_URL", "SURE_API_KEY"),
}


def read_ledger_state() -> Optional[dict]:
    """The active ledger and each ledger's rules with no account, or None
    when the database is down (the page still renders; see read_switch)."""
    try:
        with db_session() as session:
            return {
                "active": ledger.active_ledger(session),
                "total": session.query(Rule).count(),
                # Only what the page shows: id and sender, for the rule links.
                "missing": {
                    name: [
                        {"id": rule.id, "sender": rule.sender}
                        for rule in ledger.rules_without_account(session, name)
                    ]
                    for name in ledger.LEDGERS
                },
            }
    except Exception:
        return None


def _ledger_table(state: Optional[dict]) -> list:
    """One row per ledger for the Ledgers table (Settings variant C).

    Keys come from the environment. List sizes come through the ledger
    seam, so they are the cached picker lists; an unconfigured ledger is
    never called. For Sure, the key's scope is read too: a read-only key is
    flagged, because every Sure write would be refused with 403. Rule counts
    and the active ledger come from ``state``; without it (database down)
    they read as unknown and the switch is hidden.
    """
    # One key only locks the active ledger: there is nothing to switch to.
    locked = sum(ledger.configured(n) for n in ledger.LEDGERS) == 1

    # Without the database only a lock still tells the active ledger; with
    # both keys set the stored choice is unknown, so no ledger shows Active.
    if state is not None:
        active = state["active"]
    elif locked:
        active = ledger.resolve_active_ledger(
            None, ledger.configured(ledger.SECURO), ledger.configured(ledger.SURE)
        )
    else:
        active = None

    rows = []
    for name in ledger.LEDGERS:
        target = ledger.get(name)
        # One source of truth for "configured"; the env names only feed the
        # half-set message.
        has = ledger.configured(name)
        missing = [] if has else [var for var in LEDGER_VARS[name] if not os.environ.get(var, "")]
        row = {
            "name": name,
            "label": target.label,
            "has": has,
            # Both set, one set (a broken half-config), or none (unset on purpose).
            "missing": missing if len(missing) == 1 else [],
            "key_label": "URL + token" if name == ledger.SECURO else "URL + key",
            "accounts": None,
            "categories": None,
            "lists_ok": False,
            "key_access": None,
            # The New SMS column: Active (locked with one key), Make active,
            # or needs a key.
            "active": name == active and has,
            "locked": locked,
            "switchable": state is not None and ledger.can_switch(name),
            # Rules with an account: n of total; None while unknown.
            "with_account": None,
            "rule_total": None,
            "missing_rules": [],
        }

        # Rule counts, when the database answered.
        if state is not None:
            row["missing_rules"] = state["missing"][name]
            row["rule_total"] = state["total"]
            row["with_account"] = state["total"] - len(row["missing_rules"])

        # The list sizes, only for a ledger with both keys set.
        if row["has"]:
            accounts, acc_ok = target.accounts()
            categories, cat_ok = target.categories()
            row.update(
                accounts=len(accounts),
                categories=len(categories),
                lists_ok=acc_ok and cat_ok,
            )

        # Sure's key access: read_write, read_only, refused, or None unknown.
        if name == ledger.SURE and row["has"]:
            row["key_access"] = sure_lists.key_access()
        rows.append(row)
    return rows


def _switch_warning(ledgers: list, switch: Optional[str]) -> Optional[dict]:
    """The warning shown before a switch, or None when there is nothing to
    warn about: the asked-for ledger must be switchable, not already active,
    and have rules with no account."""
    # The asked-for ledger's table row, when the name is a ledger at all.
    row = next((row for row in ledgers if row["name"] == switch), None)

    # Warn only when a switch is possible and some rules would be refused.
    if row is None or not row["switchable"] or row["active"] or not row["missing_rules"]:
        return None
    return {"name": row["name"], "label": row["label"], "rules": row["missing_rules"]}


def build_view(
    test: Optional[str] = None,
    reason: Optional[str] = None,
    llm_categorize: Optional[bool] = True,
    ledger_state: Optional[dict] = None,
    switch: Optional[str] = None,
) -> dict:
    """Everything the page renders, read from the environment at request
    time. test/reason carry the last notification-test result after a plain
    form post redirected back (?test=sent|failed). ledger_state is
    read_ledger_state(); switch names the ledger a Make active click asked
    for when the page must warn before switching (?switch=sure)."""
    cards = _provider_cards()
    active = next((c for c in cards if c["state"] == "active"), None)
    configured_count = sum(1 for c in cards if c["configured"])

    targets = config.apprise_targets()
    mcp_url = os.environ.get("SECURO_MCP_URL", "")
    mcp_token = os.environ.get("SECURO_MCP_TOKEN", "")
    expiry = token_expiry(mcp_token) if mcp_token else None
    ingest_token = os.environ.get("INGEST_API_TOKEN", "")
    db_url = os.environ.get("DATABASE_URL", "")
    # Redis has a working default in config, so unset still shows a value.
    redis_url_set = bool(os.environ.get("REDIS_URL", ""))
    redis_display = config.redis_url()
    queue_set = bool(os.environ.get("QUEUE", ""))
    queue_value = os.environ.get("QUEUE") or "default"
    public_base = os.environ.get("PUBLIC_BASE_URL", "")

    # The section index: one row per section, dot and one-line health.
    total = len(config.LLM_PROVIDERS)
    index = []
    if active is None:
        index.append(("llm", "LLM providers", "bad", "None configured"))
    else:
        index.append(
            ("llm", "LLM providers", "ok", f"{active['label']} active · {configured_count} of {total} configured")
        )
    if llm_categorize is None:
        index.append(("categorize", "Categorization", "amb", "Switch unreadable · database down"))
    else:
        index.append(
            (
                "categorize",
                "Categorization",
                "ok",
                "Categorization on" if llm_categorize else "Categorization off",
            )
        )
    if not targets:
        index.append(("notify", "Notifications", "bad", "APPRISE_URLS not set"))
    else:
        summary = f"{len(targets)} apprise target{'s' if len(targets) != 1 else ''}"
        if test == "sent":
            summary += " · test sent"
        index.append(("notify", "Notifications", "ok", summary))
    # The Ledgers row replaces the Securo MCP row (Settings variant C). The
    # worst finding wins: a broken config, then a read-only Sure key or an
    # expired token, then amber warnings, then the plain key summary.
    ledgers = _ledger_table(ledger_state)
    by_name = {row["name"]: row for row in ledgers}
    securo_row, sure_row = by_name[ledger.SECURO], by_name[ledger.SURE]
    half_set = [var for row in ledgers for var in row["missing"]]
    if not any(row["has"] for row in ledgers) and not half_set:
        index.append(("ledgers", "Ledgers", "bad", "No ledger key set"))
    elif half_set:
        index.append(("ledgers", "Ledgers", "bad", " · ".join(f"{n} not set" for n in half_set)))
    elif sure_row["key_access"] == sure_lists.REFUSED:
        index.append(("ledgers", "Ledgers", "bad", "Sure refused the key"))
    elif sure_row["key_access"] == sure_lists.READ_ONLY:
        index.append(("ledgers", "Ledgers", "bad", "Sure key is read-only"))
    elif securo_row["has"] and expiry and expiry["days"] < 0:
        index.append(("ledgers", "Ledgers", "bad", "Securo token expired"))
    elif securo_row["has"] and expiry and expiry["days"] < TOKEN_WARN_DAYS:
        when = "today" if expiry["days"] == 0 else f"in {expiry['days']} days"
        index.append(("ledgers", "Ledgers", "amb", f"Securo token expires {when}"))
    elif any(row["has"] and not row["lists_ok"] for row in ledgers):
        down = [row["label"] for row in ledgers if row["has"] and not row["lists_ok"]]
        index.append(("ledgers", "Ledgers", "amb", f"{' and '.join(down)} lists unavailable"))
    else:
        keyed = [row["label"] for row in ledgers if row["has"]]
        summary = (
            "Securo and Sure keys set"
            if len(keyed) == 2
            else f"{keyed[0]} key set · {'Sure' if keyed[0] == 'Securo' else 'Securo'} not configured"
        )
        index.append(("ledgers", "Ledgers", "ok", summary))
    if not ingest_token:
        index.append(("ingest", "Ingest API", "bad", "INGEST_API_TOKEN not set"))
    else:
        index.append(("ingest", "Ingest API", "ok", "Token set"))
    # Only DATABASE_URL has no working default: Redis falls back to config.
    storage_missing = [] if db_url else ["DATABASE_URL"]
    if storage_missing:
        index.append(
            ("storage", "Storage and queue", "bad", " · ".join(f"{n} not set" for n in storage_missing))
        )
    else:
        index.append(
            (
                "storage",
                "Storage and queue",
                "ok",
                f"Postgres, Redis, queue {queue_value}" if queue_set else "Postgres, Redis, queue default",
            )
        )
    # Ledgers lead the index, as they lead the page (variant C).
    index.sort(key=lambda row: row[0] != "ledgers")
    index = [{"anchor": a, "name": n, "tone": t, "summary": s} for a, n, t, s in index]

    # The header badge: problems are red, a partly configured chain amber,
    # everything set green (approved design frames 1-3).
    problems = []
    if active is None:
        problems.append("No LLM provider")
    if not targets:
        problems.append("notifications off")
    # Either ledger may be unset; a problem is no ledger at all, a ledger
    # with only one of its two variables, or a Sure key that cannot write.
    if not any(row["has"] for row in ledgers) and not half_set:
        problems.append("no ledger key set")
    problems.extend(f"{var} missing" for var in half_set)
    if sure_row["key_access"] == sure_lists.REFUSED:
        problems.append("Sure refused the key")
    if sure_row["key_access"] == sure_lists.READ_ONLY:
        problems.append("Sure key is read-only")
    if not ingest_token:
        problems.append("ingest token missing")
    if not db_url:
        problems.append("database URL missing")
    if problems:
        count = len(problems)
        header = {
            "tone": "bad",
            "text": f"{count} problem{'s' if count != 1 else ''}",
            "meta": " · ".join(problems),
        }
    elif configured_count < total:
        count = total - configured_count
        header = {
            "tone": "amb",
            "text": f"{count} provider{'s' if count != 1 else ''} not configured",
            "meta": SECRETS_NOTE,
        }
    else:
        header = {"tone": "ok", "text": "All variables set", "meta": SECRETS_NOTE}

    # The notification-test result slot: empty until a test runs, or filled
    # from the query after a plain form post (no JS keeps its result too).
    result = None
    if test == "sent":
        result = {"state": "sent", "targets": len(targets), "sent": len(targets)}
    elif test == "failed":
        result = {"state": "failed", "targets": None, "sent": 0, "errors": [reason] if reason else []}

    # The Securo token row: the expiry text replaces the plain "set" state
    # when an exp claim is readable; a JWT without exp still says JWT.
    if not mcp_token:
        token_row = _kv_row("SECURO_MCP_TOKEN", "", "")
    elif expiry:
        token_row = {
            "name": "SECURO_MCP_TOKEN",
            "value": SECRET_MASK_HTML,
            "why": expiry["text"],
            "why_tone": expiry["tone"],
            "none": False,
        }
    elif _looks_like_jwt(mcp_token):
        token_row = _kv_row("SECURO_MCP_TOKEN", mcp_token, "set · JWT", secret=True)
    else:
        token_row = _kv_row("SECURO_MCP_TOKEN", mcp_token, "set", secret=True)

    # The Sure rows: the URL masked like every URL, the key masked with its
    # scope as the reason; a key that cannot write reads red.
    sure_url = os.environ.get("SURE_API_URL", "")
    sure_key = os.environ.get("SURE_API_KEY", "")
    if not sure_key:
        sure_key_row = _kv_row("SURE_API_KEY", "", "")
    elif sure_row["key_access"] == sure_lists.READ_WRITE:
        sure_key_row = _kv_row("SURE_API_KEY", sure_key, "set · read_write", secret=True)
    elif sure_row["key_access"] == sure_lists.READ_ONLY:
        sure_key_row = _kv_row("SURE_API_KEY", sure_key, "set · read-only", "bad", secret=True)
    elif sure_row["key_access"] == sure_lists.REFUSED:
        sure_key_row = _kv_row("SURE_API_KEY", sure_key, "set · refused by Sure", "bad", secret=True)
    else:
        sure_key_row = _kv_row("SURE_API_KEY", sure_key, "set · scope unknown", secret=True)
    sure_rows = [
        _kv_row("SURE_API_URL", "", "set", value_html=mask_url(sure_url) if sure_url else None),
        sure_key_row,
    ]

    return {
        "index": index,
        "ledgers": ledgers,
        "switch_warning": _switch_warning(ledgers, switch),
        # The line under the table: ledgers with a key whose rules lack an
        # account, so their SMS are refused there.
        "short_ledgers": [row for row in ledgers if row["has"] and row["missing_rules"]],
        "sure_key_access": sure_row["key_access"],
        "header": header,
        "providers": cards,
        "llm_note": active is None,
        "llm_categorize": llm_categorize,
        "targets": targets,
        "public_base_set": bool(public_base),
        "notify_rows": [
            _kv_row(
                "APPRISE_URLS",
                "",
                f"{len(targets)} target{'s' if len(targets) != 1 else ''}",
                value_html=mask_url(",".join(targets)) if targets else None,
            ),
            _kv_row("PUBLIC_BASE_URL", public_base, "set")
            if public_base
            else _kv_row("PUBLIC_BASE_URL", "", ""),
        ],
        "securo_rows": [
            _kv_row("SECURO_MCP_URL", mcp_url, "set") if mcp_url else _kv_row("SECURO_MCP_URL", "", ""),
            token_row,
        ],
        "sure_rows": sure_rows,
        "ingest_rows": [
            _kv_row("INGEST_API_TOKEN", ingest_token, "set", secret=True)
            if ingest_token
            else _kv_row("INGEST_API_TOKEN", "", ""),
            {
                "name": "endpoint",
                "value": escape("POST /sms-transaction"),
                "why": "fixed path",
                "why_tone": "",
                "none": False,
            },
        ],
        "storage_rows": [
            _kv_row(
                "DATABASE_URL",
                "",
                "set",
                value_html=mask_url(db_url) if db_url else None,
            ),
            _kv_row(
                "REDIS_URL",
                "",
                "set" if redis_url_set else "default value",
                value_html=mask_url(redis_display),
            ),
            {
                "name": "QUEUE",
                "value": escape(queue_value),
                "why": "set" if queue_set else "default value",
                "why_tone": "",
                "none": False,
            },
        ],
        "test": test,
        "result": result,
        "now": datetime.now(timezone.utc).strftime("%d %b %Y %H:%M"),
    }


def _htmx(request: Request) -> bool:
    return "hx-request" in request.headers


def read_switch() -> Optional[bool]:
    """The categorization switch, or None when the database is down.

    The page must render without a database: it is where a missing
    DATABASE_URL shows up, so an unreadable switch is reported, not raised.
    """
    try:
        with db_session() as session:
            return categorize.categorization_enabled(session)
    except Exception:
        return None


@router.get("/settings")
def settings_page(
    request: Request,
    test: str | None = None,
    reason: str | None = None,
    switch: str | None = None,
):
    # The query carries the last test result after a plain form post, and
    # the ledger a switch must warn about; values are read from the env at
    # request time, the switches from the database.
    llm_categorize = read_switch()
    ledger_state = read_ledger_state()
    return templates.TemplateResponse(
        request,
        "settings/index.html",
        {
            **build_view(
                test=test,
                reason=reason,
                llm_categorize=llm_categorize,
                ledger_state=ledger_state,
                switch=switch,
            ),
            "nav_active": "settings",
        },
    )


@router.post("/settings/active-ledger")
def active_ledger_switch(
    request: Request, ledger_name: str = Form(alias="ledger"), confirm: str = Form(default="")
):
    """Make a ledger active; new SMS are written there from the next parse.

    A ledger some rules have no account for gets a warning first: the page
    lists those rules and the owner confirms. A ledger the owner cannot
    switch to (one key only, or no key) changes nothing.
    """
    with db_session() as session:
        # A stale or forged form for a locked or unset ledger is ignored.
        if not ledger.can_switch(ledger_name):
            return RedirectResponse("/settings#ledgers", status_code=303)

        # Rules with no account for it would refuse every new SMS: warn
        # before switching unless the owner already confirmed.
        if confirm != "yes" and ledger.rules_without_account(session, ledger_name):
            return RedirectResponse(f"/settings?switch={ledger_name}#ledgers", status_code=303)

        ledger.set_active_ledger(session, ledger_name)
    return RedirectResponse("/settings#ledgers", status_code=303)


@router.post("/settings/categorize")
def categorize_switch(request: Request, llm: str = Form(default="")):
    """Flip categorization; an unticked checkbox posts nothing, so off."""
    with db_session() as session:
        categorize.set_categorization_enabled(session, llm == "on")
    return RedirectResponse("/settings#categorize", status_code=303)


@router.post("/settings/notify-test")
def notify_test(request: Request):
    """Send the test notification and show the result in place: HTMX gets the
    result fragment, a plain form post redirects to the page (approved
    design). apprise failures are results, not exceptions; an unexpected
    error still answers with a failed block."""
    try:
        outcome = notify.send_test()
    except Exception:
        outcome = {"targets": len(config.apprise_targets()), "sent": 0, "ok": False, "errors": []}
    result = {**outcome, "state": "sent" if outcome["ok"] else "failed"}
    if _htmx(request):
        return templates.TemplateResponse(
            request,
            "settings/_nt_result.html",
            {"result": result, "now": datetime.now(timezone.utc).strftime("%d %b %Y %H:%M")},
        )
    location = f"/settings?test={result['state']}"
    if result["state"] == "failed" and result["errors"]:
        location += f"&reason={quote(result['errors'][0])}"
    return RedirectResponse(location, status_code=303)