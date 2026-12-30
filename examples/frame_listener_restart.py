"""One listener, two starts and a deferred removal on the iOS main thread.

Reproduced on JetBrains/compose-multiplatform-core PR #3771 (425e78eb68d0)
and jb-main (6296e8bcba18). The mutant models the published registration
logic. SPEC models a proposed fix. The issue predates the frame-rate change.

KeyboardInsetsManager guards start/stop with isStarted. FrameChoreographer
applies queued changes at a tick and removals again in an asynchronous
out-of-frame callback. Ticks with no pending changes are omitted. A second
tick can also be driven manually before the first callback runs, as in the
simulator test. Only ticks invoke the onDisplayLinkTick callback we count.
"""
from dataclasses import dataclass, replace

from bfs_check import Mutant, Spec


@dataclass(frozen=True)
class State:
    starts_left: int = 2
    started: bool = False
    registrations: int = 0
    adding: bool = False
    removing: bool = False
    pending_ends: int = 0


def make_step(*, cancel_removal: bool = False):
    def step(s: State):
        if not s.started and s.starts_left:
            yield "manager.start", replace(
                s, starts_left=s.starts_left - 1, started=True, adding=True,
                removing=False if cancel_removal else s.removing,
            )
        if s.started:
            yield "manager.stop", replace(s, started=False, adding=False, removing=True)

        remaining = 0 if s.removing else s.registrations
        if s.pending_ends:
            yield "out_of_frame", replace(
                s, registrations=remaining, removing=False, pending_ends=s.pending_ends - 1,
            )
        if s.adding or s.removing:
            # One tick callback per entry. A restart replaces the old registration.
            yield "display_link_tick", replace(
                s, registrations=remaining + int(s.adding),
                adding=False, removing=False, pending_ends=s.pending_ends + 1,
            )

    return step


SPEC = Spec(
    name="ios_frame_listener_restart",
    init=State(),
    step=make_step(),
    invariants={
        "one_callback_per_tick": lambda s: (
            "Expected one registered listener after applying the pending changes"
            if s.started and not s.adding and s.registrations != 1 else None
        ),
    },
    witnesses={
        "restart_before_removal": lambda s: s.registrations == 1 and s.adding,
    },
    quiescence={
        "unsubscribed": lambda s: (
            not s.starts_left and not s.started and not s.registrations
            and not s.adding and not s.removing and not s.pending_ends
        ),
    },
)

MUTANTS = [
    Mutant("cancel_pending_removal", step=make_step(cancel_removal=True),
           expect_check="one_callback_per_tick"),
]
