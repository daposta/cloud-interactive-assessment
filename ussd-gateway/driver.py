#!/usr/bin/env python3
"""USSD gateway driver.

    python ussd-gateway/driver.py --scenario all
    python ussd-gateway/driver.py --scenario double_tap --verbose

Drives a running service the way a real gateway does: form-encoded callbacks
carrying the accumulated input, expecting plain text beginning CON or END.

NOTE: the scaffold's own `ussd-gateway/driver.py` was not present in the working
directory, so this is a stand-in built from the contract described in the brief.
Every scenario below is a failure seen on live short codes. Where the real
driver's scenarios differ, the service should not need to change - the
behaviours asserted here (one session, one vend; never claim an outcome we do
not have; answer inside the gateway's budget) are the contract, not the wording.

After each scenario the ledger is checked through /ops, because a screen that
says the right thing while the books say something else is the failure this
whole service exists to prevent.
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx

BASE = "http://localhost:8000"
SUBSCRIBER = "2348031234567"
RECIPIENT = "08079998877"
AMOUNT_NAIRA = 500


class Driver:
    def __init__(self, base: str, api_key: str, ops_key: str, secret: str | None, verbose: bool):
        self.base, self.verbose = base.rstrip("/"), verbose
        self.api = {"X-API-Key": api_key}
        self.ops = {"X-API-Key": ops_key}
        self.secret = secret
        self.failures: list[str] = []

    # -- gateway ---------------------------------------------------------
    def callback(self, session_id: str, text: str, phone: str = SUBSCRIBER) -> str:
        form = {
            "sessionId": session_id,
            "serviceCode": "*384#",
            "phoneNumber": phone,
            "text": text,
        }
        headers = {"X-USSD-Secret": self.secret} if self.secret else {}
        r = httpx.post(f"{self.base}/ussd", data=form, headers=headers, timeout=30)
        if r.status_code != 200:
            self.fail(f"gateway got HTTP {r.status_code}; a subscriber sees a network error")
        body = r.text
        if not (body.startswith("CON ") or body.startswith("END ")):
            self.fail(f"reply does not begin with CON or END: {body[:60]!r}")
        if self.verbose:
            print(f"      {text or '<dial>':<28} -> {body.splitlines()[0][:64]}")
        return body

    def walk_to_confirm(self, sid: str, phone: str = SUBSCRIBER) -> None:
        for text in ["", "1", f"1*{RECIPIENT}", f"1*{RECIPIENT}*{AMOUNT_NAIRA}"]:
            self.callback(sid, text, phone)

    @property
    def confirm_text(self) -> str:
        return f"1*{RECIPIENT}*{AMOUNT_NAIRA}*1"

    # -- assertions ------------------------------------------------------
    def fail(self, why: str) -> None:
        self.failures.append(why)
        print(f"      FAIL  {why}")

    def expect(self, cond: bool, why: str) -> None:
        if not cond:
            self.fail(why)

    def vend_count(self, session_id: str) -> int:
        r = httpx.get(f"{self.base}/vends?limit=200", headers=self.api, timeout=15)
        return sum(1 for v in r.json()["vends"] if v["client_reference"] == f"ussd:{session_id}")

    def books_balance(self) -> None:
        tb = httpx.get(f"{self.base}/ops/trial-balance", headers=self.ops, timeout=15).json()
        self.expect(tb["balanced"], "the ledger does not balance")
        drift = httpx.get(f"{self.base}/ops/drift", headers=self.ops, timeout=15).json()
        self.expect(not drift["drift_detected"], "cached balances drifted from the entries")
        stranded = httpx.get(f"{self.base}/ops/stranded", headers=self.ops, timeout=15).json()
        self.expect(stranded["every_vend_has_a_path_forward"], "a vend has no route out")

    def balance_kobo(self, phone: str = SUBSCRIBER) -> int:
        r = httpx.get(f"{self.base}/agents/MSISDN-{phone}/balance", headers=self.api, timeout=15)
        return r.json()["available_kobo"] if r.status_code == 200 else -1


class PreflightError(Exception):
    """The service cannot be driven. Reported once, not eleven times."""


def preflight(d: Driver) -> None:
    """Check the service is up and the credentials work, before any scenario.

    Without this, an unreachable service or a mistyped key produces one failure
    per scenario - eleven identical ConnectErrors and eleven duplicate lines in
    the summary - which buries the single fact that matters.
    """
    try:
        health = httpx.get(f"{d.base}/health", timeout=5)
    except httpx.ConnectError as exc:
        raise PreflightError(
            f"nothing is listening on {d.base}\n\n"
            f"  Start it:      docker compose up          (the whole system)\n"
            f"                 make run                   (this service alone)\n\n"
            f"  If you just started compose, give it a few seconds - the\n"
            f"  container reports healthy only once it is accepting requests:\n"
            f"                 docker compose ps"
        ) from exc
    except httpx.HTTPError as exc:
        raise PreflightError(f"could not reach {d.base}: {exc}") from exc

    if health.status_code != 200:
        raise PreflightError(f"{d.base}/health returned {health.status_code}, expected 200")

    # The vending key: used to read /vends and to set up agents.
    r = httpx.get(f"{d.base}/vends?limit=1", headers=d.api, timeout=10)
    if r.status_code == 401:
        raise PreflightError(
            "the vending API key was rejected (401).\n\n"
            "  --api-key must match API_KEY on the running service.\n"
            "  Under compose that comes from .env:\n"
            "                 grep '^API_KEY=' .env"
        )

    # The ops key: used for the ledger checks after every scenario.
    r = httpx.get(f"{d.base}/ops/trial-balance", headers=d.ops, timeout=10)
    if r.status_code == 401:
        raise PreflightError(
            "the ops API key was rejected (401).\n\n"
            "  --ops-key must match OPS_API_KEY, which is deliberately a\n"
            "  different secret from API_KEY:\n"
            "                 grep '^OPS_API_KEY=' .env"
        )

    # The gateway secret, if the service is enforcing one.
    probe = {
        "sessionId": f"preflight-{uuid.uuid4().hex[:8]}",
        "serviceCode": "*384#",
        "phoneNumber": SUBSCRIBER,
        "text": "",
    }
    headers = {"X-USSD-Secret": d.secret} if d.secret else {}
    r = httpx.post(f"{d.base}/ussd", data=probe, headers=headers, timeout=10)
    if r.status_code == 401:
        raise PreflightError(
            "the USSD gateway secret was rejected (401).\n\n"
            "  --ussd-secret must match USSD_SHARED_SECRET on the service.\n"
            "  If the service has none configured, omit the flag entirely:\n"
            "                 grep '^USSD_SHARED_SECRET=' .env"
        )
    if r.status_code == 404:
        raise PreflightError(
            "POST /ussd returned 404 - the running service has no USSD endpoint.\n\n"
            "  It is almost certainly an image built before the channel existed:\n"
            "                 docker compose up -d --build vending\n\n"
            "  Confirm what is actually running:\n"
            "                 docker compose exec vending python -c \\\n"
            "                   \"import src.main as m; "
            "print('/ussd' in {r.path for r in m.app.routes})\""
        )
    if r.status_code != 200:
        raise PreflightError(f"POST /ussd returned {r.status_code}, expected 200")

    # The subscriber needs float, or every vend scenario fails for the wrong reason.
    balance = d.balance_kobo()
    if balance < 0:
        raise PreflightError(
            f"the subscriber MSISDN-{SUBSCRIBER} is not registered.\n\n"
            f"  curl -X POST {d.base}/agents \\\n"
            f"    -H \"X-API-Key: $API_KEY\" -H 'content-type: application/json' \\\n"
            f"    -d '{{\"agent_id\":\"MSISDN-{SUBSCRIBER}\",\"name\":\"Subscriber\"}}'"
        )
    needed = AMOUNT_NAIRA * 100 * 20  # enough for every scenario
    if balance < needed:
        raise PreflightError(
            f"MSISDN-{SUBSCRIBER} has {balance / 100:,.2f} but the scenarios need "
            f"at least {needed / 100:,.2f}.\n\n"
            f"  curl -X POST {d.base}/agents/MSISDN-{SUBSCRIBER}/topup \\\n"
            f"    -H \"X-API-Key: $API_KEY\" -H 'content-type: application/json' \\\n"
            f"    -d '{{\"amount_kobo\": {needed * 5}}}'"
        )


def sid(tag: str) -> str:
    return f"AT-{tag}-{uuid.uuid4().hex[:10]}"


# -- scenarios -----------------------------------------------------------
def happy(d: Driver) -> None:
    """The whole menu, start to delivered."""
    s = sid("happy")
    before = d.balance_kobo()
    d.walk_to_confirm(s)
    reply = d.callback(s, d.confirm_text)
    d.expect(reply.startswith("END "), "a completed vend must end the session")
    d.expect(d.vend_count(s) == 1, f"expected 1 vend, got {d.vend_count(s)}")
    d.expect(d.balance_kobo() == before - AMOUNT_NAIRA * 100, "the subscriber was not charged once")


def gateway_retry(d: Driver) -> None:
    """The gateway resends a callback whose response it never received."""
    s = sid("retry")
    d.walk_to_confirm(s)
    first = d.callback(s, d.confirm_text)
    again = d.callback(s, d.confirm_text)
    d.expect(first == again, "a retry got a different screen")
    d.expect(d.vend_count(s) == 1, f"a retry vended twice ({d.vend_count(s)})")


def double_tap(d: Driver) -> None:
    """The subscriber taps Confirm twice because nothing happened fast enough."""
    s = sid("tap")
    d.walk_to_confirm(s)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: d.callback(s, d.confirm_text), range(2)))
    d.expect(all(r.startswith("END ") for r in replies), "a tap did not end the session")
    d.expect(d.vend_count(s) == 1, f"a double tap vended twice ({d.vend_count(s)})")


def retry_storm(d: Driver) -> None:
    """Every callback duplicated, and the confirm hit six times at once."""
    s = sid("storm")
    for text in ["", "1", f"1*{RECIPIENT}", f"1*{RECIPIENT}*{AMOUNT_NAIRA}"]:
        a, b = d.callback(s, text), d.callback(s, text)
        d.expect(a == b, f"replay differed at {text!r}")
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda _: d.callback(s, d.confirm_text), range(6)))
    d.expect(d.vend_count(s) == 1, f"a retry storm vended {d.vend_count(s)} times")


def slow_operator(d: Driver) -> None:
    """The operator outlives the gateway's patience."""
    s = sid("slow")
    d.walk_to_confirm(s)
    started = time.perf_counter()
    reply = d.callback(s, d.confirm_text)
    elapsed = time.perf_counter() - started
    d.expect(elapsed < 8.0, f"the subscriber waited {elapsed:.1f}s; the gateway allows 8")
    d.expect(reply.startswith("END "), "the session must end within the budget")
    if "held" in reply or "confirm" in reply.lower():
        d.expect("Do not try again" in reply, "a held vend must tell them not to retry")
    d.expect(d.vend_count(s) == 1, "a slow operator produced the wrong number of vends")


def cancel(d: Driver) -> None:
    """The subscriber changes their mind at the confirm screen."""
    s = sid("cancel")
    before = d.balance_kobo()
    d.walk_to_confirm(s)
    reply = d.callback(s, f"1*{RECIPIENT}*{AMOUNT_NAIRA}*2")
    d.expect(reply.startswith("END "), "cancelling must end the session")
    d.expect(d.vend_count(s) == 0, "cancelling vended anyway")
    d.expect(d.balance_kobo() == before, "cancelling charged the subscriber")


def bad_amount(d: Driver) -> None:
    """A fat-fingered amount must not cost the subscriber the session."""
    s = sid("badamt")
    for text in ["", "1", f"1*{RECIPIENT}"]:
        d.callback(s, text)
    reply = d.callback(s, f"1*{RECIPIENT}*abc")
    d.expect(reply.startswith("CON "), "a bad amount ended the session instead of re-prompting")
    d.expect(d.vend_count(s) == 0, "a bad amount vended")


def bad_number(d: Driver) -> None:
    s = sid("badnum")
    d.callback(s, "")
    d.callback(s, "1")
    reply = d.callback(s, "1*abcdef")
    d.expect(reply.startswith("CON "), "a bad number ended the session instead of re-prompting")


def lost_session(d: Driver) -> None:
    """A restart mid-flow: the service has never seen this session id."""
    s = sid("lost")
    reply = d.callback(s, f"1*{RECIPIENT}*{AMOUNT_NAIRA}")
    d.expect(reply.startswith("CON "), "a rebuilt session should continue, not end")
    d.expect("1. Confirm" in reply, "should have resumed at the confirm screen")
    done = d.callback(s, d.confirm_text)
    d.expect(done.startswith("END "), "the rebuilt session did not complete")
    d.expect(d.vend_count(s) == 1, "a rebuilt session vended the wrong number of times")


def separate_sessions(d: Driver) -> None:
    """Two dials are two vends. Idempotency is per session, not per subscriber."""
    a, b = sid("sep-a"), sid("sep-b")
    for s in (a, b):
        d.walk_to_confirm(s)
        d.callback(s, d.confirm_text)
    d.expect(d.vend_count(a) == 1 and d.vend_count(b) == 1, "two dials did not make two vends")


def unknown_choice(d: Driver) -> None:
    s = sid("choice")
    d.callback(s, "")
    reply = d.callback(s, "9")
    d.expect(reply.startswith("END "), "an unknown menu choice should end politely")


SCENARIOS = {
    "happy": happy,
    "gateway_retry": gateway_retry,
    "double_tap": double_tap,
    "retry_storm": retry_storm,
    "slow_operator": slow_operator,
    "cancel": cancel,
    "bad_amount": bad_amount,
    "bad_number": bad_number,
    "lost_session": lost_session,
    "separate_sessions": separate_sessions,
    "unknown_choice": unknown_choice,
}


def main() -> int:
    ap = argparse.ArgumentParser(description="Drive the /ussd endpoint like a real gateway.")
    ap.add_argument("--scenario", default="all", help=f"one of: all, {', '.join(SCENARIOS)}")
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--api-key", required=True)
    ap.add_argument("--ops-key", required=True)
    ap.add_argument("--ussd-secret", default=None)
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    chosen = list(SCENARIOS) if args.scenario == "all" else [args.scenario]
    unknown = [s for s in chosen if s not in SCENARIOS]
    if unknown:
        print(f"unknown scenario(s): {unknown}. Known: {list(SCENARIOS)}")
        return 2

    d = Driver(args.base, args.api_key, args.ops_key, args.ussd_secret, args.verbose)

    try:
        preflight(d)
    except PreflightError as exc:
        # One clear failure, not one per scenario.
        print(f"cannot drive {args.base}\n\n  {exc}\n")
        return 2

    print(f"driving {args.base}/ussd  ({len(chosen)} scenario(s))\n")

    results = []
    for name in chosen:
        before = len(d.failures)
        print(f"  {name}")
        try:
            SCENARIOS[name](d)
            d.books_balance()
        except Exception as exc:  # noqa: BLE001 - a scenario crash is a failure
            d.fail(f"{name} raised {type(exc).__name__}: {exc}")
        ok = len(d.failures) == before
        results.append((name, ok))
        print(f"      {'ok' if ok else 'FAILED'}")

    passed = sum(1 for _, ok in results if ok)
    print(f"\n{passed}/{len(results)} scenarios passed")
    if d.failures:
        print("\nfailures:")
        for f in d.failures:
            print(f"  - {f}")
    return 0 if not d.failures else 1


if __name__ == "__main__":
    sys.exit(main())
