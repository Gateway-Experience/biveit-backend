# Paying by bank transfer (SePay): asking for the money, matching what comes in to who it's from, and until when that
# pays a plan. The tables and SePay's API are faked, in memory; webhooks are really signed.

import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from src.app import create_app
from src.config import settings
from src.controllers import payments as payments_controller
from src.modules import payments
from src.modules.payments.services import bank_accounts, payment_requests, sepay, sepay_purchases
from src.services import orders, plan_reminders
from src.utils.auth import get_current_user

_LIVE = payments.Provider.SEPAY
_SECRET = "sepay-test-secret"
_USER = {"id": 7, "username": "anh@example.com", "role": None, "meta": {}, "language": "vi"}
_PROJECT = {"id": 42, "name": "Cozy"}
_ACCOUNT = {"id": 1, "bank": "TPBank", "account_number": "0123456789", "holder": "BIVEIT", "is_active": True}
_MONTHLY = 990_000
_DAY = timedelta(days=1)


def _raw(ref, amount, content, at, code=None):
    """A transfer as SePay's API lists it. `at`: UTC (theirs are in Vietnam's time)."""
    return {
        "id": ref, "amount_in": amount, "transaction_content": content, "code": code,
        "transaction_date": at.astimezone(payments.VIETNAM_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S"),
    }  # fmt: skip


@pytest.fixture
def bank(monkeypatch):
    """The payment tables, and the bank account SePay watches (`transfers`: what its API lists), in memory."""
    state = {"requests": [], "kept": [], "subscriptions": {}, "transfers": [], "events": [], "emails": [],
             "accounts": {1: _ACCOUNT}}  # fmt: skip

    def get_received(request):
        return sum(
            row["amount"]
            for row in state["kept"]
            if (row["payment_request_id"] or 0) == request["id"]
            or (not row["payment_request_id"] and row["code"] == request["code"])
        )

    async def insert_request(row):
        saved = {**row, "id": len(state["requests"]) + 1, "created_at": datetime.now(UTC)}
        state["requests"] = [*state["requests"], saved]
        return saved

    async def find_requests(criteria):
        found = [row for row in state["requests"] if all(row[key] == value for key, value in criteria.items())]
        return [{**row, "received": get_received(row)} for row in found]

    async def find_by_codes(provider, codes):
        return [row for row in state["requests"] if row["provider"] == provider and row["code"] in codes]

    async def find_unpaid_amounts(provider, created_after):
        remaining = [row["amount"] - get_received(row) for row in state["requests"] if row["provider"] == provider]
        return [amount for amount in remaining if amount > 0]

    async def insert_new(row):
        if any(kept["provider_ref"] == row["provider_ref"] for kept in state["kept"]):
            return None
        saved = {**row, "id": len(state["kept"]) + 1, "payment_request_id": None}
        state["kept"] = [*state["kept"], saved]
        return saved

    async def get_transaction(transaction_id):
        return next((row for row in state["kept"] if row["id"] == transaction_id), None)

    async def find_by_requests(provider, requests):
        ids, codes = [row["id"] for row in requests], [row["code"] for row in requests]
        return [
            row
            for row in state["kept"]
            if row["payment_request_id"] in ids or (not row["payment_request_id"] and row["code"] in codes)
        ]

    async def assign(transaction_id, payment_request_id, assigned_by):
        row = await get_transaction(transaction_id)
        if row["code"] or row["payment_request_id"]:
            return None
        assigned = {**row, "payment_request_id": payment_request_id, "assigned_by": assigned_by}
        state["kept"] = [assigned if kept["id"] == transaction_id else kept for kept in state["kept"]]
        return assigned

    async def get_account(account_id):
        return state["accounts"].get(account_id)

    async def get_active_account():
        return next((account for account in state["accounts"].values() if account["is_active"]), None)

    async def upsert_account(bank, account_number, holder, added_by):
        account = {"id": len(state["accounts"]) + 1, "bank": bank, "account_number": account_number, "holder": holder,
                   "is_active": not state["accounts"]}  # fmt: skip
        state["accounts"] = {**state["accounts"], account["id"]: account}
        return account

    async def activate_account(account_id):
        state["accounts"] = {key: {**row, "is_active": key == account_id} for key, row in state["accounts"].items()}

    async def find_subscriptions(criteria, include_deleted=False):
        rows = state["subscriptions"].values()
        return [row for row in rows if all(row.get(key) == value for key, value in criteria.items())]

    async def upsert(row):
        known = state["subscriptions"].get(row["provider_ref"], {"id": len(state["subscriptions"]) + 1})
        saved = {"deleted_at": None, "trial_ends_at": None, **known, **row, "updated_at": datetime.now(UTC)}
        state["subscriptions"] = {**state["subscriptions"], row["provider_ref"]: saved}
        return saved

    async def find_incoming_transfers(provider, *, search="", since=None):
        assert provider == _LIVE
        return [sepay.to_transfer(raw) for raw in state["transfers"] if search in raw["transaction_content"]]

    async def insert_event(event):
        state["events"] = [*state["events"], event]
        return event

    async def count_events(criteria):
        return sum(all(event.get(key) == value for key, value in criteria.items()) for event in state["events"])

    async def send_email(to, subject, text, *args, **kwargs):
        state["emails"] = [*state["emails"], (to, subject, text)]

    @asynccontextmanager
    async def lock(*args):
        yield

    monkeypatch.setattr(settings, "sepay_api_token", "token")
    monkeypatch.setattr(settings, "sepay_webhook_secret", _SECRET)
    monkeypatch.setattr(settings, "sepay_sandbox_api_token", "")
    monkeypatch.setattr(settings, "posthog_key", "")
    requests_repo, transactions_repo = sepay_purchases.payment_requests_repo, sepay_purchases.bank_transactions_repo
    for repo, fakes in [
        (requests_repo, {"insert": insert_request, "find": find_requests, "find_by_codes": find_by_codes,
                         "find_unpaid_amounts": find_unpaid_amounts}),
        (transactions_repo, {"insert_new": insert_new, "get": get_transaction, "find_by_requests": find_by_requests,
                             "assign": assign}),
        (payment_requests.bank_accounts_repo, {"get": get_account, "get_active": get_active_account,
                                               "upsert": upsert_account, "activate": activate_account}),
        (bank_accounts, {"send_email": send_email}),
        (sepay_purchases.subscriptions_repo, {"find": find_subscriptions, "upsert": upsert}),
        (sepay_purchases.events_repo, {"insert": insert_event, "count": count_events}),
        (sepay, {"find_incoming_transfers": find_incoming_transfers}),
        (sepay_purchases, {"send_email": send_email}),
        (plan_reminders, {"send_email": send_email}),
        (payments, {"find_subscriptions": find_subscriptions}),
        (sepay_purchases.redis, {"lock": lock}),
    ]:  # fmt: skip
        for name, fake in fakes.items():
            monkeypatch.setattr(repo, name, fake)
    return state


async def _ask(plan="monthly", renewed=None, provider=_LIVE):
    return await payments.request_plan_payment(provider, _USER, _PROJECT, payments.Plan(plan), "2026-12-19", renewed)


def _transfer_in(bank, amount, content, at, ref=None):
    bank["transfers"] = [*bank["transfers"], _raw(ref or f"tx-{len(bank['transfers']) + 1}", amount, content, at)]


def _sign(body, secret=_SECRET, sent_at=None):
    raw_body, timestamp = json.dumps(body).encode(), str(sent_at or int(time.time()))
    signature = hmac.new(secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    return raw_body, {"x-sepay-timestamp": timestamp, "x-sepay-signature": f"sha256={signature}"}


def _webhook(code, **fields):
    return {"id": 92704, "code": code, "content": f"{code} chuyen tien", "transferType": "in", **fields}


# --- asking ---


async def test_a_request_says_all_it_takes_to_pay_it(bank):
    transfer = await _ask()
    assert (transfer["amount"], transfer["remaining"], transfer["account_number"]) == (_MONTHLY, _MONTHLY, "0123456789")
    assert sepay_purchases.find_codes(transfer["code"]) == [transfer["code"]]
    assert parse_qs(urlsplit(transfer["qr_url"]).query) == {
        "acc": ["0123456789"], "bank": ["TPBank"], "amount": ["990000"], "des": [transfer["code"]],
    }  # fmt: skip


async def test_asking_again_gives_the_same_code_until_its_paid(bank):
    first = await _ask()
    assert (await _ask())["code"] == first["code"]
    assert (await _ask("yearly"))["code"] != first["code"]
    _transfer_in(bank, _MONTHLY, first["code"], datetime.now(UTC))
    await payments.catch_up_transfers()
    assert (await _ask())["code"] != first["code"]


async def test_a_partly_paid_request_is_finished_even_after_switching_accounts(bank):
    first = await _ask()
    _transfer_in(bank, 400_000, first["code"], datetime.now(UTC))
    assert await payments.catch_up_transfers() == []
    other = await payments.add_bank_account("ACB", "1", "BIVEIT", 1)
    await payments.activate_bank_account(other["id"], 1)
    again = await _ask()
    assert (again["code"], again["remaining"], again["bank"]) == (first["code"], 590_000, "TPBank")
    # A fresh one asks for the money on the new account.
    assert (await _ask("yearly"))["bank"] == "ACB"


async def test_nobody_is_asked_to_pay_where_it_would_go_unnoticed(bank, monkeypatch):
    with pytest.raises(sepay.SepayError):
        await _ask(provider=payments.Provider.SEPAY_SANDBOX)
    monkeypatch.setattr(settings, "sepay_sandbox_api_token", "test-token")
    # A test QR never points at a real account.
    assert (await _ask(provider=payments.Provider.SEPAY_SANDBOX))["account_number"] == "0000000000"


# --- matching ---


@pytest.mark.parametrize(
    "message",
    ["BV7K2M9QXA", "bv7k2m9qxa chuyen tien", "MBVCB.123.BV7K2M9QXA.CT tu 0123", "BV7K 2M9-QXA", "BVBV7K2M9QXA"],
)
def test_a_code_is_found_whatever_the_bank_or_the_payer_did_to_it(message):
    assert "BV7K2M9QXA" in sepay_purchases.find_codes(message)


async def test_a_webhook_gets_the_plan_going_and_repeats_change_nothing(bank):
    code = (await _ask())["code"]
    paid_at = datetime.now(UTC).replace(microsecond=0)
    _transfer_in(bank, _MONTHLY, f"{code} chuyen tien", paid_at)
    row = await payments.handle_webhook(_LIVE, *_sign(_webhook(code)))
    assert (row["target_id"], row["status"], row["plan"], row["created_at"]) == (42, "active", "monthly", paid_at)
    assert payments.to_access([row], paid_at)["can_host"]
    again = await payments.handle_webhook(_LIVE, *_sign(_webhook(code)))
    assert (again["id"], again["ends_at"], len(bank["kept"])) == (row["id"], row["ends_at"], 1)
    assert bank["emails"] == []


async def test_a_webhook_ahead_of_the_api_is_tried_again(bank):
    code = (await _ask())["code"]
    with pytest.raises(sepay_purchases.TransferNotListed):
        await payments.handle_webhook(_LIVE, *_sign(_webhook(code)))


async def test_a_webhook_thats_not_about_us_leaves_no_trace(bank):
    await _ask()
    for body in [_webhook("BVAAAAAAAA"), _webhook(None, content="tien an trua"), _webhook(None, id=0)]:
        assert await payments.handle_webhook(_LIVE, *_sign(body)) is None
    assert (bank["events"], bank["kept"]) == ([], [])


async def test_only_sepay_gets_to_say_so(bank):
    body = _webhook((await _ask())["code"])
    stale = int(time.time()) - 600
    for raw_body, headers in [_sign(body, secret="wrong"), _sign(body, sent_at=stale), (b"{}", {})]:
        with pytest.raises(payments.InvalidSignature):
            await payments.handle_webhook(_LIVE, raw_body, headers)


async def test_private_transfers_are_never_kept(bank):
    code = (await _ask())["code"]
    now = datetime.now(UTC)
    _transfer_in(bank, 50_000, "tien an trua", now)
    _transfer_in(bank, _MONTHLY, "mung cuoi", now)  # exactly what someone owes: might be theirs, so it's looked at
    _transfer_in(bank, _MONTHLY, code, now)
    [row] = await payments.catch_up_transfers()
    assert row["provider_ref"] == code
    assert [kept["content"] for kept in bank["kept"]] == ["mung cuoi", code]
    [(_, subject, text)] = bank["emails"]
    assert "990,000" in subject and "mung cuoi" in text
    await payments.catch_up_transfers()
    assert len(bank["emails"]) == 1


async def test_an_admin_can_say_whose_a_transfer_is(bank):
    code = (await _ask())["code"]
    _transfer_in(bank, _MONTHLY, "quen ghi ma", datetime.now(UTC))
    assert await payments.catch_up_transfers() == []
    with pytest.raises(payments.UnknownPaymentRequest):
        await payments.assign_transfer(1, "BVNOPENOPE", 1)
    row = await payments.assign_transfer(1, code.lower(), 1)
    assert (row["provider_ref"], row["status"]) == (code, "active")
    with pytest.raises(payments.TransferNotUnmatched):
        await payments.assign_transfer(1, code, 1)


async def test_paying_in_two_goes_counts_and_paying_too_much_is_told(bank):
    code, now = (await _ask())["code"], datetime.now(UTC).replace(microsecond=0)
    _transfer_in(bank, 400_000, code, now - _DAY)
    _transfer_in(bank, 590_000, code, now)
    [row] = await payments.catch_up_transfers()
    assert (row["created_at"], bank["emails"]) == (now, [])  # paid once it was all there
    _transfer_in(bank, 10_000, code, now)
    [again] = await payments.catch_up_transfers()
    assert again["ends_at"] == row["ends_at"]
    [(_, _, text)] = bank["emails"]
    assert "10,000 VND more" in text


async def test_paying_for_two_plans_at_once_is_told(bank):
    monthly, yearly = await _ask(), await _ask("yearly")
    for transfer in [monthly, yearly]:
        _transfer_in(bank, transfer["amount"], transfer["code"], datetime.now(UTC))
        await payments.catch_up_transfers()
    [(_, _, text)] = bank["emails"]
    assert "paid twice" in text


# --- how long it's paid for ---


def _paid(*payments_made):
    """One plan's requests and the transfers that pay them, from (plan, when it was paid)."""
    base = {"provider": _LIVE, "purchase_ref": "BV00000001", "user_id": 7, "target_type": "PROJECT", "target_id": 42,
            "product": "plan", "regular_amount": None, "terms_version": None,
            "created_at": datetime(2027, 1, 1, tzinfo=UTC)}  # fmt: skip
    requests = [
        {**base, "id": index, "code": f"BV0000000{index}", "plan": plan, "amount": 100}
        for index, (plan, _) in enumerate(payments_made, 1)
    ]
    transfers = [
        {"code": f"BV0000000{index}", "payment_request_id": None, "amount": 100, "transferred_at": paid_at}
        for index, (_, paid_at) in enumerate(payments_made, 1)
    ]
    return sepay_purchases.to_purchase(requests, transfers)


@pytest.mark.parametrize(
    ("renewed_on", "plan", "ends_on"),
    [
        (datetime(2027, 2, 5, tzinfo=UTC), "monthly", datetime(2027, 3, 10, tzinfo=UTC)),  # early: no days lost
        (datetime(2027, 2, 15, tzinfo=UTC), "monthly", datetime(2027, 3, 10, tzinfo=UTC)),  # in grace: none gained
        (datetime(2027, 2, 20, tzinfo=UTC), "monthly", datetime(2027, 3, 20, tzinfo=UTC)),  # after it: starts over
        (datetime(2027, 2, 5, tzinfo=UTC), "yearly", datetime(2028, 2, 10, tzinfo=UTC)),  # a longer plan next
    ],
)
def test_a_renewal_carries_on_from_where_it_was_paid_until(renewed_on, plan, ends_on):
    row = _paid(("monthly", datetime(2027, 1, 10, tzinfo=UTC)), (plan, renewed_on))
    assert (row["ends_at"], row["plan"], row["provider_ref"]) == (ends_on, plan, "BV00000001")
    assert [payment["price"] for payment in row["snapshot"]["payments"]] == [100, 100]


def test_a_month_from_the_31st_ends_with_the_next_one():
    assert _paid(("monthly", datetime(2027, 1, 31, tzinfo=UTC)))["ends_at"] == datetime(2027, 2, 28, tzinfo=UTC)


def test_nothing_paid_is_nothing_bought():
    assert sepay_purchases.to_purchase([{"id": 1, "code": "BV00000001", "amount": 100}], []) is None


def test_a_plan_paid_by_transfer_stops_by_itself_then_has_its_grace_period():
    row = {
        **_paid(("monthly", datetime(2027, 1, 10, tzinfo=UTC))),
        "id": 1,
        "updated_at": datetime(2027, 1, 10, tzinfo=UTC),
    }
    ends_at = row["ends_at"]
    running, in_grace, over = [
        payments.to_access([row], moment) for moment in (ends_at - _DAY, ends_at + _DAY, ends_at + 8 * _DAY)
    ]
    assert running["plan_subscription"] and running["can_host"]
    assert in_grace["plan_subscription"] is None and in_grace["can_host"] and in_grace["can_edit"]
    assert not over["can_host"] and not over["can_edit"] and over["can_download"]


async def test_the_next_period_can_be_paid_from_two_weeks_before_until_the_grace_period_is_over(bank):
    code = (await _ask())["code"]
    _transfer_in(bank, _MONTHLY, code, datetime.now(UTC))
    [row] = await payments.catch_up_transfers()
    ends_at = row["ends_at"]
    for moment, is_renewable in [(-15 * _DAY, False), (-14 * _DAY, True), (6 * _DAY, True), (7 * _DAY, False)]:
        found = await payments.find_renewable_plan(_LIVE, 42, ends_at + moment)
        assert bool(found) is is_renewable
    renewal = await _ask("yearly", renewed=row)
    _transfer_in(bank, renewal["amount"], renewal["code"], datetime.now(UTC))
    [renewed, *_] = await payments.catch_up_transfers()
    assert (renewed["id"], renewed["plan"]) == (row["id"], "yearly") and renewed["ends_at"] > ends_at
    assert (len(bank["subscriptions"]), bank["emails"]) == (1, [])


# --- what's shown ---


async def test_the_design_is_bought_for_good_and_its_order_is_in_vnd(bank):
    code = (await _ask("ai_design"))["code"]
    _transfer_in(bank, 2_990_000, code, datetime.now(UTC))
    [row] = await payments.catch_up_transfers()
    assert (row["billing"], row["product"], row["ends_at"]) == ("lifetime", "one_time", None)
    order = orders.to_order(row, None, await payments.find_payments(row))
    assert (order["currency"], order["price"], order["regular_price"]) == ("vnd", 2_990_000, 4_290_000)
    assert (order["status"], order["payments"][0]["total"]) == ("active", 2_990_000)


def test_sepay_gets_the_answer_it_wants(monkeypatch):
    async def handle_payment_webhook(provider, raw_body, headers):
        if provider == payments.Provider.SEPAY_SANDBOX:
            raise payments.InvalidSignature("no")

    monkeypatch.setattr(payments_controller.fulfilment, "handle_payment_webhook", handle_payment_webhook)
    client = TestClient(create_app())
    live = client.post("/api/payments/webhook/sepay", json={})
    assert (live.status_code, live.json()) == (200, {"success": True})
    assert client.post("/api/payments/webhook/sepay/sandbox", json={}).status_code == 401


async def test_sepays_pages_are_all_read_and_its_times_are_vietnams(monkeypatch):
    asked = []

    async def request(method, url, headers):
        asked.append(parse_qs(urlsplit(url).query))
        page = int(asked[-1]["page"][0])
        raw = _raw(f"tx-{page}", 5, "x", datetime(2027, 1, 1, 17, tzinfo=UTC))
        return 200, {"data": [raw], "meta": {"pagination": {"last_page": 2}}}, {}

    monkeypatch.setattr(settings, "sepay_api_token", "token")
    monkeypatch.setattr(sepay.http, "request", request)
    transfers = await sepay.find_incoming_transfers(_LIVE, since=datetime(2027, 1, 1, tzinfo=UTC))
    assert [transfer["provider_ref"] for transfer in transfers] == ["tx-1", "tx-2"]
    assert transfers[0]["raw"]["transaction_date"] == "2027-01-02 00:00:00"
    assert transfers[0]["transferred_at"] == datetime(2027, 1, 1, 17, tzinfo=UTC)
    assert asked[0]["transaction_date_from"] == ["2027-01-01 07:00:00"]


# --- reminders ---


_ENDS_AT = datetime(2027, 2, 10, 3, tzinfo=UTC)


@pytest.mark.parametrize(
    ("after", "reminder"),
    [
        (-8 * _DAY, None), (-7 * _DAY, "week_before"), (-2 * _DAY, "week_before"), (-1 * _DAY, "day_before"),
        (0 * _DAY, "due"), (5 * _DAY, "last_call"), (7 * _DAY, None),
    ],
)  # fmt: skip
def test_only_the_latest_reminder_is_due(after, reminder):
    assert plan_reminders.to_due_reminder(_ENDS_AT, _ENDS_AT + after) == reminder


@pytest.fixture
def plans(bank, monkeypatch):
    """A plan paid by transfer, and one paid by card, both on live sites and both running out at _ENDS_AT."""

    async def get_user(user_id):
        return _USER

    async def find_projects(criteria):
        return [_PROJECT]

    async def find_projects_with_active_domain(project_ids):
        return set(project_ids)

    monkeypatch.setattr(plan_reminders.users_repo, "get", get_user)
    monkeypatch.setattr(plan_reminders.projects_repo, "find", find_projects)
    monkeypatch.setattr(
        plan_reminders.deployments, "find_projects_with_active_domain", find_projects_with_active_domain
    )
    plan = {"user_id": 7, "target_type": "PROJECT", "product": "plan", "plan": "monthly", "billing": "recurring",
            "ends_at": _ENDS_AT, "updated_at": _ENDS_AT, "created_at": _ENDS_AT - 30 * _DAY}  # fmt: skip
    bank["subscriptions"] = {
        "transfer": {**plan, "id": 1, "provider": "sepay", "status": "active", "target_id": 42},
        "card": {**plan, "id": 2, "provider": "polar", "status": "ended", "target_id": 43},
    }
    return bank


async def test_only_plans_paid_by_transfer_get_reminders_and_each_only_once(plans):
    assert await plan_reminders.send_due_reminders(_ENDS_AT - 7 * _DAY) == [1]
    assert await plan_reminders.send_due_reminders(_ENDS_AT - 6 * _DAY) == []
    assert await plan_reminders.send_due_reminders(_ENDS_AT + _DAY) == [1]
    [(to, before, _), (_, after, text)] = plans["emails"]
    assert to == "anh@example.com"
    assert "sẽ hết hạn ngày 10/02/2027" in before and "đã hết hạn" in after
    assert "990.000" in text and "17/02/2027" in text and "/projects/42" in text


async def test_we_hear_of_every_overdue_live_site_once_however_it_was_paid(plans):
    assert await plan_reminders.alert_overdue_plans(_ENDS_AT + 6 * _DAY) == []
    assert await plan_reminders.alert_overdue_plans(_ENDS_AT + 7 * _DAY) == [1, 2]
    assert await plan_reminders.alert_overdue_plans(_ENDS_AT + 8 * _DAY) == []
    plans["events"] = []
    assert await plan_reminders.alert_overdue_plans(_ENDS_AT + 11 * _DAY) == []  # old news


# --- our bank accounts ---


async def test_the_first_account_is_used_right_away_and_every_change_is_told(bank):
    bank["accounts"] = {}
    with pytest.raises(payments.NoBankAccount):
        await _ask()
    first = await payments.add_bank_account("TPBank", "01", "ANH", 1)
    second = await payments.add_bank_account("ACB", "02", "BIVEIT", 1)
    assert (await _ask())["bank"] == "TPBank"
    await payments.activate_bank_account(second["id"], 1)
    assert (await _ask())["bank"] == "ACB"
    with pytest.raises(payments.UnknownBankAccount):
        await payments.activate_bank_account(99, 1)
    assert first["is_active"] and not second["is_active"]
    assert [subject for _, subject, _ in bank["emails"]] == [
        "Bank account added: TPBank 01", "Bank account added: ACB 02", "Bank account switched to: ACB 02",
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"bank": "TPBank", "account_number": "0123 456-789", "holder": " le quoc anh "}, 200),
        ({"bank": "Techcombank", "account_number": "0123456789", "holder": "ANH"}, 422),  # SePay can't link it
        ({"bank": "TPBank", "account_number": "01&amount=1", "holder": "ANH"}, 422),
    ],
)
def test_an_admin_adds_an_account(monkeypatch, body, status):
    added = []

    async def add_bank_account(*account):
        added.append(account)

    async def get_bank_accounts():
        return [
            {
                "id": 1,
                "bank": "TPBank",
                "account_number": "0123456789",
                "holder": "LE QUOC ANH",
                "is_active": True,
                "added_by": 1,
            }
        ]

    monkeypatch.setattr(payments, "add_bank_account", add_bank_account)
    monkeypatch.setattr(payments, "get_bank_accounts", get_bank_accounts)
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: {**_USER, "role": "ADMIN"}
    response = TestClient(app).post("/api/admin/bank-accounts", json=body)
    assert response.status_code == status
    assert added == ([("TPBank", "0123456789", "LE QUOC ANH", 7)] if status == 200 else [])
    if status == 200:
        assert "TPBank" in response.json()["banks"] and "added_by" not in response.json()["accounts"][0]
