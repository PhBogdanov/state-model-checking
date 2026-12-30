"""Bug hunting. Can a late reply put the old token back after logout?

Run with --quick. Exit 1 and a three-step counterexample are expected.
One request can start once. Only the successful reply writes a token.
"""
from dataclasses import dataclass, replace

from bfs_check import Spec


@dataclass(frozen=True)
class State:
    signed_in: bool = True
    has_token: bool = True
    refresh: str = "idle"


def step(s: State):
    if s.signed_in and s.refresh == "idle":
        yield "start refresh", replace(s, refresh="pending")

    if s.signed_in:
        yield "log out", replace(s, signed_in=False, has_token=False)

    if s.refresh == "pending":
        yield "save reply", replace(s, refresh="done", has_token=True)


SPEC = Spec(
    name="token_refresh_bug_hunt",
    init=State(),
    step=step,
    invariants={
        "no_token_while_logged_out": lambda s: (
            "refresh stored a token after logout cleared the session"
            if not s.signed_in and s.has_token else None
        ),
    },
)
