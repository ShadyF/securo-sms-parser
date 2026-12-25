"""Sure client, picker lists and ledger, run against a stub Sure server.

The stub (tests/stubs/stub_sure.py) mirrors Sure's paginated list envelope,
its per_page clamp and the usage endpoint, so the client's paging, caching,
auth handling and key-scope check are tested over real HTTP. No real Sure
instance is contacted; every account and category is synthetic.
"""

import pytest

import app.ledger
import app.sure.client
import app.sure.lists
from app.ledger import SURE, refuses_pick
from app.sure.client import SureAuthError, SureClient, SureError
from helpers import serve_stub
from stubs.stub_sure import SureStubState, make_sure_app

KEY = "sure-key-synthetic"


def synthetic_accounts(count: int) -> list[dict]:
    # Ids shaped like Sure's UUIDs; names obviously synthetic.
    return [
        {"id": f"00000000-0000-4000-8000-{n:012d}", "name": f"Test Account {n:03d}", "currency": "EGP"}
        for n in range(count)
    ]


CATEGORIES = [
    {"id": "10000000-0000-4000-8000-000000000001", "name": "Groceries"},
    {"id": "10000000-0000-4000-8000-000000000002", "name": "Transport"},
]


@pytest.fixture(scope="module")
def stub_server():
    # One stub server per module; each test resets its state.
    state = SureStubState(key=KEY)
    thread, server, port = serve_stub(make_sure_app(state))
    yield state, f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def sure(stub_server, monkeypatch):
    """Sure configured against a fresh stub state; a short client timeout."""
    state, url = stub_server
    state.__init__(key=KEY)
    monkeypatch.setenv("SURE_API_URL", url + "/")
    monkeypatch.setenv("SURE_API_KEY", KEY)
    monkeypatch.setattr(app.sure.client, "SURE_TIMEOUT", 2.0)
    return state


# --- every page is read ---


def test_accounts_read_every_page_at_100_per_page(sure):
    sure.accounts = synthetic_accounts(250)

    accounts, available = app.ledger.get(SURE).accounts()

    assert available is True
    assert accounts == sure.accounts
    # Three pages at the cap of 100, in order, and no fourth call.
    assert sure.calls_to("/api/v1/accounts") == [
        {"page": "1", "per_page": "100"},
        {"page": "2", "per_page": "100"},
        {"page": "3", "per_page": "100"},
    ]


def test_categories_read_every_page(sure):
    sure.categories = [
        {"id": f"10000000-0000-4000-8000-{n:012d}", "name": f"Test Category {n:03d}"}
        for n in range(150)
    ]

    categories, available = app.ledger.get(SURE).categories()

    assert (categories, available) == (sure.categories, True)
    assert len(sure.calls_to("/api/v1/categories")) == 2


def test_a_missing_total_reads_until_an_empty_page(sure):
    sure.accounts = synthetic_accounts(150)
    sure.omit_total_pages = True

    accounts, _ = app.ledger.get(SURE).accounts()

    # Pages 1 and 2 carry items; page 3 is empty and ends the read.
    assert accounts == sure.accounts
    assert len(sure.calls_to("/api/v1/accounts")) == 3


def test_an_endless_list_stops_at_the_page_guard(sure, monkeypatch):
    sure.accounts = synthetic_accounts(250)
    monkeypatch.setattr(app.sure.client, "MAX_PAGES", 2)

    with pytest.raises(SureError, match="more than 2 pages"):
        app.sure.lists.client().accounts()


def test_an_exact_page_boundary_stops_on_the_last_page(sure):
    sure.accounts = synthetic_accounts(200)

    accounts, _ = app.ledger.get(SURE).accounts()

    assert len(accounts) == 200
    assert len(sure.calls_to("/api/v1/accounts")) == 2


def test_an_empty_list_is_available_and_empty(sure):
    assert app.ledger.get(SURE).accounts() == ([], True)


# --- the in-process cache, per ledger ---


def test_second_read_is_served_from_the_cache(sure):
    sure.accounts = synthetic_accounts(3)
    app.ledger.get(SURE).accounts()
    app.ledger.get(SURE).accounts()

    assert len(sure.calls_to("/api/v1/accounts")) == 1


def test_sure_cache_is_separate_from_securos(sure):
    import app.securo.lists

    sure.accounts = synthetic_accounts(2)
    app.ledger.get(SURE).accounts()

    # Sure's entry lives in Sure's cache only; Securo's cache stays empty.
    assert "accounts" in app.sure.lists._cache
    assert app.securo.lists._cache == {}


def test_stale_entry_answers_when_sure_fails(sure, monkeypatch):
    sure.accounts = synthetic_accounts(2)
    app.ledger.get(SURE).accounts()

    # Past the cache lifetime Sure fails, but the stale list still answers.
    monkeypatch.setattr(app.sure.lists, "CACHE_SECONDS", 0.0)
    sure.fail_lists_times = 1
    accounts, available = app.ledger.get(SURE).accounts()

    assert (accounts, available) == (sure.accounts, True)
    assert len(sure.calls_to("/api/v1/accounts")) == 2


def test_a_failure_with_no_entry_reads_as_unavailable(sure):
    sure.fail_lists_times = 1

    assert app.ledger.get(SURE).accounts() == ([], False)


def test_a_failure_is_remembered_briefly(sure, monkeypatch):
    # A hung or failing Sure costs one call per failure window, not one per
    # page load; after the window the next load asks Sure again.
    sure.fail_lists_times = 1
    sure.accounts = synthetic_accounts(1)
    app.ledger.get(SURE).accounts()
    assert app.ledger.get(SURE).accounts() == ([], False)
    assert len(sure.calls_to("/api/v1/accounts")) == 1

    monkeypatch.setattr(app.sure.lists, "FAILURE_SECONDS", 0.0)
    assert app.ledger.get(SURE).accounts() == (sure.accounts, True)


def test_a_malformed_list_is_never_rendered(sure):
    sure.malformed_lists = True

    assert app.ledger.get(SURE).categories() == ([], False)
    with pytest.raises(SureError, match="malformed"):
        app.sure.lists.client().categories()


# --- auth and configuration ---


def test_the_key_goes_in_x_api_key_and_a_wrong_key_is_an_auth_error(sure, monkeypatch):
    monkeypatch.setenv("SURE_API_KEY", "wrong-key-synthetic")

    with pytest.raises(SureAuthError) as caught:
        app.sure.lists.client().accounts()

    assert caught.value.status == 401
    assert caught.value.payload["error"] == "unauthorized"
    # The pickers show the list as unavailable instead of raising.
    assert app.ledger.get(SURE).accounts() == ([], False)


@pytest.mark.parametrize("unset", ["SURE_API_URL", "SURE_API_KEY"])
def test_unconfigured_sure_is_never_called(sure, monkeypatch, unset):
    monkeypatch.setenv(unset, "")

    assert app.ledger.get(SURE).accounts() == ([], False)
    assert app.ledger.get(SURE).categories() == ([], False)
    assert app.sure.lists.key_access() is None
    assert sure.calls == []
    # A caller that builds a client anyway gets a ledger error, not a crash.
    with pytest.raises(SureError, match="not configured"):
        app.sure.lists.client()


def test_a_403_is_an_auth_error(sure):
    sure.refuse_status = 403

    with pytest.raises(SureAuthError) as caught:
        app.sure.lists.client().categories()

    assert caught.value.status == 403
    assert caught.value.payload["error"] == "insufficient_scope"


def test_a_slow_sure_is_a_timeout(sure, monkeypatch):
    monkeypatch.setattr(app.sure.client, "SURE_TIMEOUT", 0.2)
    sure.list_delay = 1.0

    with pytest.raises(app.sure.client.SureTimeoutError):
        app.sure.lists.client().accounts()


def test_a_redirect_is_not_followed(sure):
    # Following it could send the key to another host.
    sure.redirect_to = "https://elsewhere.example.internal/api/v1/accounts"

    with pytest.raises(SureError, match="set SURE_API_URL to the final URL"):
        app.sure.lists.client().accounts()


def test_unreachable_sure_is_a_sure_error(monkeypatch):
    # A closed loopback port: the transport error becomes SureError.
    client = SureClient("http://127.0.0.1:9", KEY)

    with pytest.raises(SureError):
        client.accounts()


# --- the key's scope ---


def test_read_write_key_can_write(sure):
    sure.scopes = ["read_write"]

    assert app.sure.lists.key_access() == app.sure.lists.READ_WRITE


def test_read_only_key_is_flagged(sure):
    sure.scopes = ["read"]

    assert app.sure.lists.key_access() == app.sure.lists.READ_ONLY
    # The check reads usage only: nothing is written to Sure.
    assert [path for path, _ in sure.calls] == ["/api/v1/usage"]


def test_key_scope_is_cached(sure):
    app.sure.lists.key_access()
    app.sure.lists.key_access()

    assert len(sure.calls_to("/api/v1/usage")) == 1


def test_a_refused_key_reads_as_refused(sure, monkeypatch):
    monkeypatch.setenv("SURE_API_KEY", "wrong-key-synthetic")

    assert app.sure.lists.key_access() == app.sure.lists.REFUSED


def test_unknown_access_when_sure_is_down(sure, monkeypatch):
    # A closed port: no answer at all leaves the access unknown.
    monkeypatch.setenv("SURE_API_URL", "http://127.0.0.1:9")

    assert app.sure.lists.key_access() is None


# --- the ledger protocol ---


def test_reference_lists_read_sure_live(sure):
    sure.accounts = synthetic_accounts(2)
    sure.categories = CATEGORIES
    target = app.ledger.get(SURE)
    target.reference_lists()
    categories, accounts = target.reference_lists()

    assert (categories, accounts) == (CATEGORIES, sure.accounts)
    # Past the picker cache: both calls reached Sure.
    assert len(sure.calls_to("/api/v1/accounts")) == 2


def test_reference_lists_raise_for_the_retry_policy(sure):
    sure.fail_lists_times = 1

    with pytest.raises(app.ledger.LedgerError):
        app.ledger.get(SURE).reference_lists()


def test_sure_transfers_take_no_category(sure):
    target = app.ledger.get(SURE)

    assert (target.name, target.label) == ("sure", "Sure")
    assert target.transfer_category_id([{"id": "c1", "name": "Transfers"}]) is None


# --- a save refuses a stale pick from either ledger ---


def test_a_save_refuses_a_stale_sure_pick(sure):
    sure.accounts = synthetic_accounts(2)
    sure.categories = CATEGORIES
    live, gone = sure.accounts[0]["id"], "00000000-0000-4000-8000-999999999999"

    assert refuses_pick(SURE, "accounts", live) is False
    assert refuses_pick(SURE, "accounts", gone) is True
    assert refuses_pick(SURE, "categories", CATEGORIES[1]["id"]) is False
    assert refuses_pick(SURE, "categories", gone) is True
    # The empty pick is the "no account" choice: never refused.
    assert refuses_pick(SURE, "accounts", "") is False


def test_a_pick_that_left_the_live_list_is_refused_after_the_cache_expires(sure, monkeypatch):
    sure.accounts = synthetic_accounts(2)
    picked = sure.accounts[1]["id"]
    assert refuses_pick(SURE, "accounts", picked) is False

    # The account is deleted in Sure; once the cache expires the pick is stale.
    sure.accounts = sure.accounts[:1]
    monkeypatch.setattr(app.sure.lists, "CACHE_SECONDS", 0.0)

    assert refuses_pick(SURE, "accounts", picked) is True


def test_a_save_refuses_a_stale_securo_pick(monkeypatch):
    # The same check serves Securo through the seam.
    class FakeSecuro:
        def accounts(self):
            return [{"id": "acct-1", "name": "Test Card"}], True

        def categories(self):
            return [{"id": "cat-1", "name": "Groceries"}], True

    monkeypatch.setitem(app.ledger._registry, app.ledger.SECURO, FakeSecuro)
    monkeypatch.setenv("SECURO_MCP_URL", "http://stub/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "t")

    assert refuses_pick(app.ledger.SECURO, "accounts", "acct-1") is False
    assert refuses_pick(app.ledger.SECURO, "accounts", "acct-9") is True
    assert refuses_pick(app.ledger.SECURO, "categories", "cat-9") is True


def test_an_unset_ledger_refuses_every_non_empty_pick(sure, monkeypatch):
    # Nothing could have offered an id for a ledger with no keys.
    monkeypatch.setenv("SURE_API_KEY", "")

    assert refuses_pick(SURE, "accounts", "any-id") is True
    assert refuses_pick(SURE, "accounts", "") is False
    assert sure.calls == []


def test_an_unknown_kind_fails_loudly(sure):
    with pytest.raises(ValueError):
        refuses_pick(SURE, "account", "any-id")


def test_an_unavailable_list_refuses_nothing(sure):
    # Sure is down: no live list, so no verdict (as for Securo).
    sure.fail_lists_times = 5

    assert refuses_pick(SURE, "accounts", "any-id") is False
