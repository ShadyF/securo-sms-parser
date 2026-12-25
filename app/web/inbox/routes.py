"""The Inbox routes (#18, extended by #19): the queue page, the deep-linked
detail panes, and the row actions.

Server-rendered HTMX over the approval service (app.pipeline.approval) and the job
helpers (app.pipeline.jobs). Deep links: ?item=s|w|p|u{id}, or an auth
episode key: ?item=token (Securo) or ?item=auth-sure (#39), or a rule's
no-account row: ?item=noacct-sure-12 (#40).
"""

from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.pipeline import jobs
from app.pipeline import auth_episode
from app.pipeline.approval import approve_suggestion, reject_suggestion
from app.web.sms_browser import TONES, display_status, matched_rule
from app.db import db_session
from app.web.inbox import keys
from app.web.inbox.panes import (
    dead_letter_parse_context,
    dead_letter_write_context,
    done_context,
    review_context,
    auth_detail_context,
    no_account_detail_context,
    unparsed_context,
)
from app.web.inbox.queue import items, pinned
import app.config as config
from app.models import LlmParse, Message, Rule, Suggestion, Write
from app.pipeline import llm
from app import ledger
from app.rules.admin import RuleError

router = APIRouter()
templates = Jinja2Templates(
    directory=str(Path(__file__).resolve().parent.parent.parent / "templates")
)


def _redirect_home(session, removed_key: Optional[str]) -> RedirectResponse:
    """The no-JS landing: the queue after the action, or the inbox top."""
    rest = [q for q in items(session) if q["key"] != removed_key]
    return RedirectResponse(f"/?item={rest[0]['key']}" if rest else "/", status_code=303)


def _is_htmx(request: Request) -> bool:
    return bool(request.headers.get("hx-request"))


def _fragment_redirect(request: Request, key: str) -> Optional[RedirectResponse]:
    """A direct reload of a fragment route has no chrome and no CSS; send the
    browser to the full inbox page with the same item selected instead."""
    if not _is_htmx(request):
        return RedirectResponse(f"/?item={key}", status_code=303)
    return None


def _item_key(item: str) -> str:
    """A deep-link key: s|w|p|u plus an id, or an auth episode. Bad keys 404."""
    if not keys.valid(item):
        raise HTTPException(status_code=404)
    return item


def _detail_for(session, key: str):
    """The detail pane for one queue key: (kind, context)."""
    auth_ledger = keys.auth_ledger(key)
    if auth_ledger is not None:
        ctx = auth_detail_context(session, auth_ledger)
        if ctx is None:
            # The episode lifted while the pane was open.
            return "gone", {"outcome": _gone_outcome(session)}
        return "auth", ctx
    refusal = keys.no_account_target(key)
    if refusal is not None:
        ctx = no_account_detail_context(session, *refusal)
        if ctx is None:
            # Every SMS of the rule was written or discarded meanwhile.
            return "gone", {"outcome": _gone_outcome(session)}
        return "no_account", ctx
    prefix, item_id = key[0], int(key[1:])
    if prefix == "s":
        return "suggestion", review_context(session, item_id)
    if prefix == "w":
        return "write", dead_letter_write_context(session, item_id)
    if prefix == "p":
        return "parse", dead_letter_parse_context(session, item_id)
    return "unparsed", unparsed_context(session, item_id)


def _stale_message_id(session, key: str) -> Optional[int]:
    """The message behind a gone row, for the Open SMS link; None when unknown."""
    item_id = keys.item_id(key)
    if item_id is None:
        return None
    if key[0] == "w":
        row = session.get(Write, item_id)
        return row.message_id if row else None
    if key[0] == "p":
        row = session.get(LlmParse, item_id)
        return row.message_id if row else None
    if key[0] == "u":
        return item_id
    return None


def _outcome(
    session,
    *,
    tone: str = "",
    icon: str = "",
    headline: str,
    story: str,
    rows: Optional[list] = None,
    message_id: Optional[int] = None,
    removed_key: Optional[str] = None,
) -> dict:
    """The outcome panel data: what just happened, and the next item in line."""
    rest = [q for q in items(session) if q["key"] != removed_key]
    return {
        "tone": tone,
        "icon": icon,
        "headline": headline,
        "story": story,
        "rows": rows or [],
        "sms_url": f"/sms?sms={message_id}" if message_id else None,
        "next": rest[0] if rest else None,
    }


def _gone_outcome(session, removed_key: Optional[str] = None, message_id: Optional[int] = None) -> dict:
    """The stale deep link: the item left the list in another tab or run."""
    return _outcome(
        session,
        headline="This item is no longer waiting",
        story="It was decided, retried, or discarded elsewhere, or the link is stale.",
        message_id=message_id,
        removed_key=removed_key,
    )


def _settle(request, session, outcome: dict, removed_key: Optional[str]):
    """One action's response: the outcome pane plus the re-swapped queue for
    HTMX, or the no-JS redirect to the next waiting item."""
    redirect = None if _is_htmx(request) else _redirect_home(session, removed_key)
    if redirect is not None:
        return redirect
    return templates.TemplateResponse(
        request,
        "inbox/_outcome.html",
        {"request": request, "d": {"outcome": outcome}, **_queue_context(session), "queue_oob": True},
    )


def _queue_context(session) -> dict:
    """The left pane's data: the waiting items, the pinned rows (one per
    ledger whose auth episode stands, then one per rule with no-account
    refusals), and the count of both."""
    # Every route that redraws the left pane passes these three together.
    queue = items(session)
    episodes = pinned(session)
    return {"queue": queue, "episodes": episodes, "queue_count": len(queue) + len(episodes)}


def _row_for(session, key: str):
    """The row behind an action key: w = write, p = parse, u = message."""
    prefix, row_id = key[0], int(key[1:])
    if prefix == "w":
        return session.get(Write, row_id)
    if prefix == "p":
        return session.get(LlmParse, row_id)
    return session.get(Message, row_id)


def _message_id_for(row, key: str) -> int:
    """The message behind an action key; a u key's row is the message itself."""
    return row.id if key[0] == "u" else row.message_id


def _on_write_ledger(write_id: int, action):
    """Bind a write action, and its re-enqueue, to that write row's ledger.

    The jobs address a write by message and ledger; the Inbox key names the
    row, so the row's own ledger is read inside the action's session and
    reused for the enqueue after the commit.
    """
    bound = {}

    def run(session, message_id) -> bool:
        bound["ledger"] = session.get(Write, write_id).ledger
        return action(session, message_id, bound["ledger"])

    def enqueue(message_id) -> None:
        jobs.enqueue_write(message_id, bound["ledger"])

    return run, enqueue


def _act(request: Request, key: str, action, outcome_fn, enqueue=None):
    """One row action: load the row, run the action, settle, then enqueue.

    ``action`` resets or discards the row and reports whether it applied; a
    stale row gets the gone panel. ``outcome_fn`` builds the panel for the
    message behind ``key``. ``enqueue`` puts the job back on the RQ queue
    after the commit, so the worker never sees an uncommitted row.
    """
    with db_session() as session:
        row = _row_for(session, key)
        if row is None:
            raise HTTPException(status_code=404)
        message_id = _message_id_for(row, key)
        if action(session, message_id):
            outcome = outcome_fn(session, key, message_id)
            after = message_id if enqueue is not None else None
        else:
            # Stale tab: the row left the list already.
            outcome = _gone_outcome(session, message_id=message_id)
            after = None
        response = _settle(request, session, outcome, key)
    if after is not None:
        # The job goes on the queue only after the action committed.
        enqueue(after)
    return response


@router.get("/")
def home(request: Request, item: str | None = None):
    # Selection: ?item=<key> wins; otherwise the newest waiting item, then
    # the first pinned auth episode row. A key that left the list opens the
    # gone panel.
    selected = _item_key(item) if item is not None else None
    with db_session() as session:
        listed = _queue_context(session)
        queue, episodes = listed["queue"], listed["episodes"]
        if selected is None:
            selected = queue[0]["key"] if queue else (episodes[0]["key"] if episodes else None)
        waiting = any(row["key"] == selected for row in queue + episodes)
        if selected is not None and not waiting:
            detail_kind = "gone"
            d = {
                "outcome": _gone_outcome(
                    session, message_id=_stale_message_id(session, selected)
                )
            }
            selected = None
        elif selected is None:
            detail_kind = "suggestion"
            d = None
        else:
            detail_kind, d = _detail_for(session, selected)
        ctx = {
            "request": request,
            "nav_active": "home",
            **listed,
            "selected": selected,
            "detail_kind": detail_kind,
            "d": d,
        }
    return templates.TemplateResponse(request, "inbox/needs_you.html", ctx)


def _partial_context(request, session, key: str):
    """The detail-pane partial data for one row route: pane, queue, selection."""
    detail_kind, d = _detail_for(session, key)
    return {
        "request": request,
        "d": d,
        "detail_kind": detail_kind,
        **_queue_context(session),
        "selected": key if detail_kind != "gone" else None,
        "queue_oob": True,
    }


# One partial template per detail kind; the gone panel shares the outcome one.
_PARTIALS = {
    "suggestion": "inbox/_suggestion_detail.html",
    "write": "inbox/_detail_dead_letter.html",
    "parse": "inbox/_detail_dead_letter.html",
    "unparsed": "inbox/_detail_unparsed.html",
    "auth": "inbox/_detail_auth.html",
    "no_account": "inbox/_detail_no_account.html",
    "gone": "inbox/_outcome.html",
}


def _render_partial(request, session, key: str):
    ctx = _partial_context(request, session, key)
    return templates.TemplateResponse(request, _PARTIALS[ctx["detail_kind"]], ctx)


@router.get("/suggestions/{suggestion_id}")
def suggestion_detail(request: Request, suggestion_id: int):
    # The HTMX row swap: the detail pane alone, with the queue re-swapped out
    # of band so the selection highlight moves with it (design: .sel follows).
    key = keys.suggestion_key(suggestion_id)
    if (redirect := _fragment_redirect(request, key)) is not None:
        return redirect
    with db_session() as session:
        return _render_partial(request, session, key)


@router.get("/dead-letters/writes/{write_id}")
def dead_letter_write_detail(request: Request, write_id: int):
    key = keys.write_key(write_id)
    if (redirect := _fragment_redirect(request, key)) is not None:
        return redirect
    with db_session() as session:
        return _render_partial(request, session, key)


@router.get("/dead-letters/parses/{parse_id}")
def dead_letter_parse_detail(request: Request, parse_id: int):
    key = keys.parse_key(parse_id)
    if (redirect := _fragment_redirect(request, key)) is not None:
        return redirect
    with db_session() as session:
        return _render_partial(request, session, key)


@router.get("/unparsed/{message_id}")
def unparsed_detail(request: Request, message_id: int):
    key = keys.unparsed_key(message_id)
    if (redirect := _fragment_redirect(request, key)) is not None:
        return redirect
    with db_session() as session:
        return _render_partial(request, session, key)


@router.get("/token")
def token_detail(request: Request):
    # Securo's episode pane under its #19 route.
    return _auth_pane(request, ledger.SECURO)


@router.get("/auth/{ledger_name}")
def auth_detail(request: Request, ledger_name: str):
    # Another ledger's episode pane; Securo's lives at /token only, and an
    # unknown ledger is a bad link.
    if ledger_name not in ledger.LEDGERS or ledger_name == ledger.SECURO:
        raise HTTPException(status_code=404)
    return _auth_pane(request, ledger_name)


def _auth_pane(request: Request, ledger_name: str):
    """One ledger's auth episode pane, or the full page on a direct load."""
    key = keys.auth_key(ledger_name)
    if (redirect := _fragment_redirect(request, key)) is not None:
        return redirect
    with db_session() as session:
        return _render_partial(request, session, key)


@router.post("/suggestions/{suggestion_id}/approve")
def approve_route(
    request: Request,
    suggestion_id: int,
    regex: str = Form(...),
    rule_type: str = Form(...),
    account_id: str = Form(default=""),
    to_account_id: str = Form(default=""),
    shown_ledger: str = Form(default="", alias="ledger"),
):
    form = {
        "regex": regex,
        "rule_type": rule_type,
        "account_id": account_id,
        "to_account_id": to_account_id,
    }
    result = None
    with db_session() as session:
        suggestion = session.get(Suggestion, suggestion_id)
        if suggestion is None:
            raise HTTPException(status_code=404)
        d = review_context(session, suggestion_id, form=form)
        try:
            # Stale picks must not save, like the rules page checks. The
            # picks are checked against the active ledger's list the pane
            # showed, and the rule takes them for that same ledger.
            label = d["ledger_label"]

            # The picks came from the ledger the pane showed. A switch since
            # then, or a list that cannot be read, would save an account id
            # under the wrong ledger, so both refuse and re-render the pane.
            if shown_ledger and shown_ledger != d["ledger"]:
                raise RuleError(f"The active ledger changed to {label}. Pick a {label} account.")
            if not d["acc_ok"]:
                raise RuleError(f"{label} accounts could not be loaded. Retry, then approve.")

            if account_id and ledger.stale_pick(
                d["accounts"], d["acc_ok"], account_id
            ):
                raise RuleError(f"{label} account is required.")
            if to_account_id and ledger.stale_pick(
                d["accounts"], d["acc_ok"], to_account_id
            ):
                raise RuleError(f"Destination account no longer exists in {label}'s list.")
            result = approve_suggestion(
                session,
                suggestion_id,
                account_id=account_id,
                regex=regex,
                rule_type=rule_type,
                to_account_id=to_account_id,
                ledger_name=d["ledger"],
            )
        except RuleError as exc:
            d.update(error=str(exc), hint=exc.hint)
            return templates.TemplateResponse(
                request, "inbox/_suggestion_detail.html", {"request": request, "d": d}, status_code=422
            )
        # Already decided by another tab: the panel shows the recorded state.
        done = done_context(session, suggestion_id, result)
        queue = items(session)
        rerun = list((result or {}).get("rerun", []))
        redirect = (
            None
            if _is_htmx(request)
            else _redirect_home(session, keys.suggestion_key(suggestion_id))
        )
    # Commit done: each re-run message goes through the parse job, which picks
    # its category and creates the write (#21). Both paths enqueue: the plain
    # form post must not lose the messages.
    for message_id in rerun:
        jobs.enqueue_parse(message_id)
    if redirect is not None:
        return redirect
    return templates.TemplateResponse(
        request,
        "inbox/_suggestion_detail.html",
        {"request": request, "done": done, "queue": queue, "queue_oob": True},
    )


@router.post("/suggestions/{suggestion_id}/reject")
def reject_route(request: Request, suggestion_id: int):
    with db_session() as session:
        suggestion = session.get(Suggestion, suggestion_id)
        if suggestion is None:
            raise HTTPException(status_code=404)
        reject_suggestion(session, suggestion_id)
        done = done_context(session, suggestion_id, None)
        queue = items(session)
        if not _is_htmx(request):
            return _redirect_home(session, keys.suggestion_key(suggestion_id))
    return templates.TemplateResponse(
        request,
        "inbox/_suggestion_detail.html",
        {"request": request, "done": done, "queue": queue, "queue_oob": True},
    )


@router.post("/suggestions/{suggestion_id}/ask-again")
def ask_again_route(
    request: Request,
    suggestion_id: int,
    regex: str = Form(default=""),
    rule_type: str = Form(default=""),
    account_id: str = Form(default=""),
    to_account_id: str = Form(default=""),
):
    """Ask the LLM for a new regex, telling it why the current one fails.

    Runs in the request because the owner waits for it, like the playground's
    propose. The new regex replaces the stored proposal; the owner's type,
    account and transfer picks stay.
    """
    form = {
        "regex": regex,
        "rule_type": rule_type,
        "account_id": account_id,
        "to_account_id": to_account_id,
    }
    with db_session() as session:
        suggestion = session.get(Suggestion, suggestion_id)
        if suggestion is None:
            raise HTTPException(status_code=404)

        # Decided in another tab: show the recorded outcome instead.
        if suggestion.status != "pending":
            done = done_context(session, suggestion_id, None)
            return templates.TemplateResponse(
                request,
                "inbox/_suggestion_detail.html",
                {"request": request, "done": done, "queue": items(session), "queue_oob": True},
            )

        # The pane's own checks name what is wrong with the current regex.
        d = review_context(session, suggestion_id, form=form)
        providers = config.llm_providers()
        if not providers:
            d.update(llm_note="Unavailable: no LLM provider is configured.")
            return templates.TemplateResponse(
                request, "inbox/_suggestion_detail.html", {"request": request, "d": d}, status_code=422
            )
        if not d["valid"]:
            reason = d["error"]
        elif d["write_preview"] is None:
            reason = "it does not match this SMS, so no transaction comes out"
        else:
            reason = "the owner asked for a different regex"
        feedback = llm.regex_feedback(regex, reason)

        # Ask the first provider with the same inputs the pipeline used:
        # the active ledger's lists, as the pane shows them.
        parse = session.get(LlmParse, suggestion.parse_id)
        message = session.get(Message, parse.message_id)
        rules = session.query(Rule).filter(Rule.sender == message.sender).all()
        try:
            content = llm.chat(
                providers[0],
                llm.build_messages(
                    message,
                    rules,
                    ledger.get(d["ledger"]).categories()[0],
                    d["accounts"],
                    feedback,
                    ledger_label=d["ledger_label"],
                ),
            )
            proposed = llm.parse_answer(content).get("proposed_regex")
            if not isinstance(proposed, str) or not proposed.strip():
                raise llm.LlmError("The answer has no proposed_regex.")
        except llm.LlmError as exc:
            d.update(llm_note=f"{exc} Try again, or edit the regex by hand.")
            return templates.TemplateResponse(
                request, "inbox/_suggestion_detail.html", {"request": request, "d": d}, status_code=422
            )

        # Store the new proposal so a reload shows it, then re-run the checks.
        suggestion.proposed_regex = proposed
        session.commit()
        d = review_context(session, suggestion_id, form={**form, "regex": proposed})
        d.update(llm_note=f"New regex from {providers[0]['name']}.")
    return templates.TemplateResponse(
        request, "inbox/_suggestion_detail.html", {"request": request, "d": d}
    )


@router.post("/dead-letters/writes/{write_id}/retry")
def retry_write_route(request: Request, write_id: int):
    def outcome(session, key, message_id):
        # The outcome panel shows the message, the delivery, and the account
        # the job will send: the stored transaction's (#8), not the current
        # rule's, which a later edit may have changed.
        message = session.get(Message, message_id)
        write = session.get(Write, keys.item_id(key))
        txn = jobs.stored_transaction(write) if write else None
        rule = matched_rule(session, message) if message and txn is None else None
        # The account name comes from the list of the ledger the write goes to.
        target = ledger.get(write.ledger if write else ledger.SECURO)
        account_id = txn.account_id if txn else (rule.accounts_for(target.name)[0] if rule else "")
        accounts, _ = target.accounts()
        account_name = next(
            (a["name"] for a in accounts if a["id"] == account_id),
            account_id or "—",
        )
        display = display_status(message.status, ["pending"]) if message else ""
        return _outcome(
            session,
            tone="ok",
            icon="#i-retry",
            headline=(
                f"Retry queued · {target.label} write job for {message.sender if message else ''}"
            ),
            story=(
                "The worker runs the job again. This row has left the list; "
                "if the job fails again, it comes back as a new dead letter."
            ),
            rows=[
                ("Message", display, TONES.get(display, "mut")),
                (f"{target.label} delivery", "pending", "amb"),
                ("Account", account_name, ""),
            ],
            message_id=message_id,
            removed_key=key,
        )

    reset, enqueue = _on_write_ledger(write_id, jobs.reset_write_for_retry)
    return _act(request, keys.write_key(write_id), reset, outcome, enqueue)


@router.post("/dead-letters/writes/{write_id}/discard")
def discard_write_route(request: Request, write_id: int):
    def outcome(session, key, message_id):
        return _outcome(
            session,
            tone="bad",
            icon="#i-trash",
            headline="Discarded · nothing went to Securo",
            story=(
                "The dead letter has left this list. The SMS stays stored "
                "and still shows in the SMS browser."
            ),
            message_id=message_id,
            removed_key=key,
        )

    discard, _ = _on_write_ledger(write_id, jobs.discard_write)
    return _act(request, keys.write_key(write_id), discard, outcome)


@router.post("/dead-letters/parses/{parse_id}/retry")
def retry_parse_route(request: Request, parse_id: int):
    def outcome(session, key, message_id):
        message = session.get(Message, message_id)
        parse = session.get(LlmParse, keys.item_id(key))
        display = display_status(message.status) if message else ""
        return _outcome(
            session,
            tone="ok",
            icon="#i-retry",
            headline=f"Retry queued · LLM parse job for {message.sender if message else ''}",
            story=(
                "The worker runs the job again: the SMS rules first, then the "
                "LLM. This row has left the list; if the job fails again, it "
                "comes back as a new dead letter."
            ),
            rows=[
                ("Message", display, TONES.get(display, "mut")),
                ("LLM provider", parse.provider or "—", ""),
            ],
            message_id=message_id,
            removed_key=key,
        )

    return _act(request, keys.parse_key(parse_id), jobs.reset_parse_for_retry, outcome, jobs.enqueue_parse)


@router.post("/dead-letters/parses/{parse_id}/discard")
def discard_parse_route(request: Request, parse_id: int):
    def outcome(session, key, message_id):
        return _outcome(
            session,
            tone="bad",
            icon="#i-trash",
            headline="Discarded · nothing went to Securo",
            story=(
                "The dead letter has left this list. The SMS stays stored "
                "and still shows in the SMS browser."
            ),
            message_id=message_id,
            removed_key=key,
        )

    return _act(request, keys.parse_key(parse_id), jobs.discard_parse, outcome)


@router.post("/unparsed/{message_id}/dismiss")
def dismiss_unparsed_route(
    request: Request,
    message_id: int,
    quiet: str = Form(default=""),
    selected: str = Form(default=""),
):
    # A hover dismiss on a row that is not open swaps only the queue, so the
    # open detail pane stays put. The selected row keeps the outcome flow.
    if quiet and _is_htmx(request):
        with db_session() as session:
            if session.get(Message, message_id) is None:
                raise HTTPException(status_code=404)
            jobs.dismiss_parse(session, message_id)
            return templates.TemplateResponse(
                request,
                "inbox/_suggestion_queue.html",
                {
                    "request": request,
                    **_queue_context(session),
                    "selected": selected if keys.valid(selected) else None,
                },
            )

    def outcome(session, key, mid):
        return _outcome(
            session,
            tone="ok",
            icon="#i-check",
            headline="Dismissed · the SMS stays stored",
            story=(
                "The SMS leaves the Inbox and still shows in the SMS "
                "browser as unparsed."
            ),
            message_id=mid,
            removed_key=key,
        )

    return _act(request, keys.unparsed_key(message_id), jobs.dismiss_parse, outcome)


# The outcome words of Retry all per ledger: Securo keeps its #19 text.
_RETRY_ALL_TEXT = {
    ledger.SECURO: (
        "jobs stopped by the token",
        "Each job runs again with the current token. A job that still "
        "sees 401 dead-letters again at once.",
    ),
    ledger.SURE: (
        "jobs stopped by the Sure key",
        "Each job runs again with the current Sure key. A job that Sure "
        "still refuses dead-letters again at once.",
    ),
}


@router.post("/token/retry-all")
def retry_all_route(request: Request):
    # Securo's Retry all under its #19 route.
    return _retry_all(request, ledger.SECURO)


@router.post("/auth/{ledger_name}/retry-all")
def auth_retry_all_route(request: Request, ledger_name: str):
    # Another ledger's Retry all; Securo's lives at /token/retry-all only.
    if ledger_name not in ledger.LEDGERS or ledger_name == ledger.SECURO:
        raise HTTPException(status_code=404)
    return _retry_all(request, ledger_name)


def _retry_all(request: Request, ledger_name: str):
    """Requeue every job one ledger's auth episode stopped."""
    enqueued: list = []
    with db_session() as session:
        if auth_episode.started(ledger_name) is None:
            # The episode lifted while the pane was open.
            outcome = _gone_outcome(session)
        else:
            # Jobs owns the retry policy: every job this ledger's episode
            # stopped resets and the (kind, message_id) pairs come back.
            enqueued = jobs.retry_all(session, ledger_name)
            what, story = _RETRY_ALL_TEXT[ledger_name]
            outcome = _outcome(
                session,
                tone="ok",
                icon="#i-retry",
                headline=f"Retry queued · {len(enqueued)} {what}",
                story=story,
            )
        response = _settle(request, session, outcome, None)

    # The jobs go on the queue only after the resets committed; each write
    # goes back to the ledger that refused it.
    for kind, message_id in enqueued:
        if kind == "write":
            jobs.enqueue_write(message_id, ledger_name)
        else:
            jobs.enqueue_parse(message_id)
    return response


def _no_account_key(ledger_name: str, rule_id: int) -> str:
    """The key of one rule's refusal row; an unknown ledger is a bad link."""
    if ledger_name not in ledger.LEDGERS:
        raise HTTPException(status_code=404)
    return keys.no_account_key(ledger_name, rule_id)


@router.get("/no-account/{ledger_name}/{rule_id}")
def no_account_detail(request: Request, ledger_name: str, rule_id: int):
    # One rule's no-account pane (#40), or the full page on a direct load.
    key = _no_account_key(ledger_name, rule_id)
    if (redirect := _fragment_redirect(request, key)) is not None:
        return redirect
    with db_session() as session:
        return _render_partial(request, session, key)


@router.post("/no-account/{ledger_name}/{rule_id}/retry-all")
def no_account_retry_all_route(request: Request, ledger_name: str, rule_id: int):
    """Write every SMS one rule's no-account row holds, with the rule as it is now."""
    key = _no_account_key(ledger_name, rule_id)
    label = ledger.get(ledger_name).label
    with db_session() as session:
        # Jobs owns the retry: each write takes the rule's current account.
        queued = jobs.retry_no_account(session, ledger_name, rule_id)
        rule = session.get(Rule, rule_id)
        if not queued:
            # Written or discarded in another tab meanwhile.
            outcome = _gone_outcome(session, removed_key=key)
        else:
            has_account = rule is not None and rule.accounts_for(ledger_name)[0] is not None
            outcome = _outcome(
                session,
                tone="ok",
                icon="#i-retry",
                headline=f"Retry queued · {len(queued)} SMS to {label} for rule #{rule_id}",
                story=(
                    f"Each SMS goes to {label} with the rule's {label} account and "
                    "the category from payee memory."
                    if has_account
                    else f"The rule still has no {label} account, so each SMS is "
                    "refused again and comes back to this row."
                ),
                removed_key=key,
            )
        response = _settle(request, session, outcome, key)

    # The writes go on the queue only after the resets committed.
    for message_id in queued:
        jobs.enqueue_write(message_id, ledger_name)
    return response


@router.post("/no-account/{ledger_name}/{rule_id}/discard-all")
def no_account_discard_all_route(request: Request, ledger_name: str, rule_id: int):
    """Discard every SMS one rule's no-account row holds."""
    key = _no_account_key(ledger_name, rule_id)
    label = ledger.get(ledger_name).label
    with db_session() as session:
        # Jobs owns the discard; a stale tab finds nothing left to drop.
        discarded = jobs.discard_no_account(session, ledger_name, rule_id)
        if not discarded:
            # Written or discarded in another tab meanwhile.
            outcome = _gone_outcome(session, removed_key=key)
        else:
            outcome = _outcome(
                session,
                tone="bad",
                icon="#i-trash",
                headline=f"Discarded · {discarded} SMS · nothing went to {label}",
                story=(
                    "The row has left this list. The SMS stay stored and still "
                    "show in the SMS list."
                ),
                removed_key=key,
            )
        return _settle(request, session, outcome, key)
