"""Fix verification. Reject stale replies and finish any request sharing the refresh.

A and B are distinct login sessions, even if they belong to the same user.
One refresh can start in A. Another request can join while A is active.
Logout clears the token. B may sign in before A's reply arrives.
Checking the session and writing the result form one uninterrupted step.
"""
from dataclasses import dataclass, replace

from bfs_check import Mutant, Spec


@dataclass(frozen=True)
class State:
    session: str | None = "A"
    token_for: str | None = "A.old"
    captured: str | None = None
    leader_pc: str = "IDLE"
    waiter_pc: str = "IDLE"


def same_session(s: State):
    return s.session == s.captured


def make_step(*, accept_reply=same_session, wake_on_error=True):
    def step(s: State):
        if s.leader_pc == "IDLE":
            yield "req1:on_401_start_refresh", replace(s, captured=s.session, leader_pc="IN_FLIGHT")
        if s.leader_pc != "IN_FLIGHT":
            return

        if s.session == "A":
            if s.waiter_pc == "IDLE":
                yield "req2:join_inflight_refresh", replace(s, waiter_pc="WAITING")
            yield "auth:logout", replace(s, session=None, token_for=None)
        elif s.session is None:
            yield "auth:sign_in_B", replace(s, session="B", token_for="B.current")

        waiting = s.waiter_pc == "WAITING"
        accepted = accept_reply(s)
        outcome = "DONE_OK" if accepted else "DONE_FAIL"
        reply_token = f"{s.captured}.new"
        yield "net:refresh_ok", replace(
            s, token_for=reply_token if accepted else s.token_for,
            leader_pc=outcome, waiter_pc=outcome if waiting else s.waiter_pc,
        )
        yield "net:refresh_err", replace(
            s, leader_pc="DONE_FAIL",
            waiter_pc="DONE_FAIL" if waiting and wake_on_error else s.waiter_pc,
        )

    return step


def callers_settled(s: State):
    if s.waiter_pc == "WAITING":
        return "request 2 is still waiting after the refresh finished"
    if s.leader_pc == "DONE_OK" and s.token_for != f"{s.captured}.new":
        return "refresh succeeded without storing the new token"
    return s.leader_pc in ("DONE_OK", "DONE_FAIL") and s.waiter_pc in ("IDLE", s.leader_pc)


def saved_fresh_token(s: State):
    return s.session == "A" and s.token_for == "A.new" and s.leader_pc == "DONE_OK"


SPEC = Spec(
    name="token_refresh_fix_verified",
    init=State(),
    step=make_step(),
    invariants={
        "no_token_while_logged_out": lambda s: (
            "A's token returned after logout"
            if s.session is None and s.token_for is not None else None
        ),
        "token_matches_session": lambda s: (
            "A's reply replaced B's token"
            if s.session is not None and (s.token_for is None or not s.token_for.startswith(f"{s.session}."))
            else None
        ),
    },
    quiescence={"all_callers_settled": callers_settled},
    witnesses={
        "logout_during_inflight_refresh": lambda s: s.leader_pc == "IN_FLIGHT" and s.session is None,
        "new_login_before_reply": lambda s: s.leader_pc == "IN_FLIGHT" and s.session == "B",
        "second_caller_coalesced": lambda s: s.leader_pc == "IN_FLIGHT" and s.waiter_pc == "WAITING",
        "solo_refresh_saved": lambda s: saved_fresh_token(s) and s.waiter_pc == "IDLE",
        "shared_refresh_saved": lambda s: saved_fresh_token(s) and s.waiter_pc == "DONE_OK",
    },
)

MUTANTS = [
    Mutant("always_save", step=make_step(accept_reply=lambda s: True),
           expect_kind=("SAFETY",), expect_check="no_token_while_logged_out"),
    Mutant("only_check_signed_in", step=make_step(accept_reply=lambda s: s.session is not None),
           expect_kind=("SAFETY",), expect_check="token_matches_session"),
    Mutant("drop_waiter_on_error", step=make_step(wake_on_error=False),
           expect_kind=("QUIESCENCE",), expect_check="all_callers_settled"),
]
