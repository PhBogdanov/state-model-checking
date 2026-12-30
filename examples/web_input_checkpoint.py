"""A second Web input event can arrive inside a synchronous edit callback.

Reproduced on JetBrains/compose-multiplatform-core PR #3766 (c7613f76b819)
and jb-main (6296e8bcba18). The mutant clears the entire list as in the
published code. SPEC removes just the processed prefix. The model covers
two insertText events in arrival order, without composition or sorting.

A browser frame drains the events present at entry. Dispatching an edit
may synchronously enqueue the second event via DOM dispatchEvent. No other
browser task runs in the middle of this callback.
"""
from dataclasses import dataclass, replace

from bfs_check import Mutant, Spec


@dataclass(frozen=True)
class State:
    received: str = ""
    queued: str = ""
    scheduled: bool = False
    batch_size: int = 0
    committed: str = ""


def make_step(*, clear_all: bool = False):
    def step(s: State):
        # The second event can arrive before, during or after the first checkpoint.
        if len(s.received) < 2:
            event = "ab"[len(s.received)]
            yield f"beforeinput({event})", replace(
                s, received=s.received + event, queued=s.queued + event, scheduled=True,
            )

        if s.batch_size:
            remainder = "" if clear_all else s.queued[s.batch_size:]
            yield "finish_checkpoint", replace(s, queued=remainder, batch_size=0)
        elif s.scheduled:
            yield "dispatch_edits", replace(
                s, scheduled=False, batch_size=len(s.queued),
                committed=s.committed + s.queued,
            )

    return step


SPEC = Spec(
    name="web_reentrant_input",
    init=State(),
    step=make_step(),
    invariants={
        "no_lost_input": lambda s: (
            "A pending edit disappeared during checkpoint cleanup"
            if s.committed + s.queued[s.batch_size:] != s.received else None
        ),
    },
    witnesses={
        "nested_input": lambda s: s.batch_size == 1 and s.scheduled,
    },
    quiescence={
        "both_committed_once": lambda s: (
            s.committed == "ab" and not s.scheduled and not s.queued and not s.batch_size
        ),
    },
)

MUTANTS = [
    Mutant("clear_entire_event_list", step=make_step(clear_all=True), expect_check="no_lost_input"),
]
