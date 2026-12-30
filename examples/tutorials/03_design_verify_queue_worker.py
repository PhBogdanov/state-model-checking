"""Design verification. Can a worker miss a wakeup or retry forever?

A one-slot outbox remembers a wakeup between checking the queue and sleeping.
A normal message may succeed on either attempt. A poison message always fails.
The item's type and outcome remain visible until the next enqueue.
"""
from dataclasses import dataclass, replace

from bfs_check import Mutant, Spec

MAX_ATTEMPTS = 2


@dataclass(frozen=True)
class State:
    worker_pc: str = "RUNNING"
    queued: bool = False
    poison: bool = False
    outcome: str | None = None
    wakeup: bool = False
    attempts_left: int = 0


def make_step(*, recheck_wakeup_before_park: bool = True, retry_forever: bool = False):
    def step(s: State):
        if not s.queued:
            parked = s.worker_pc == "PARKED"
            queued = replace(
                s, worker_pc="RUNNING" if parked else s.worker_pc, wakeup=not parked,
                queued=True, poison=False, outcome=None, attempts_left=MAX_ATTEMPTS,
            )
            yield "producer:enqueue", queued
            yield "producer:enqueue_poison", replace(queued, poison=True)

        if s.worker_pc == "RUNNING":
            if s.queued:
                yield "worker:take_item", replace(s, worker_pc="PROCESSING", wakeup=False)
            else:
                yield "worker:observe_empty", replace(s, worker_pc="CHECKED_EMPTY", wakeup=False)
        elif s.worker_pc == "CHECKED_EMPTY":
            if recheck_wakeup_before_park and s.wakeup:
                yield "worker:wake_on_permit", replace(s, worker_pc="RUNNING", wakeup=False)
            else:
                yield "worker:park", replace(s, worker_pc="PARKED")
        elif s.worker_pc == "PROCESSING":
            if not s.poison:
                yield "worker:deliver_ok", replace(
                    s, worker_pc="RUNNING", queued=False, outcome="DELIVERED", attempts_left=0,
                )
            remaining = s.attempts_left if retry_forever else s.attempts_left - 1
            if remaining > 0:
                yield "worker:transient_fail_retry", replace(
                    s, worker_pc="RUNNING", attempts_left=remaining,
                )
            else:
                yield "worker:move_to_dlq", replace(
                    s, worker_pc="RUNNING", queued=False, outcome="DEAD_LETTERED", attempts_left=0,
                )

    return step


SPEC = Spec(
    name="perpetual_outbox_worker",
    init=State(),
    step=make_step(),
    terminal_policy="forbidden",
    is_progress=lambda before, _action, after: (
        before.queued and not after.queued and after.outcome in ("DELIVERED", "DEAD_LETTERED")
    ),
    invariants={
        "attempts_bounded": lambda s: 0 <= s.attempts_left <= MAX_ATTEMPTS,
    },
    witnesses={
        "enqueue_after_empty_check": lambda s: s.worker_pc == "CHECKED_EMPTY" and s.queued,
        "poison_item_retried": lambda s: s.worker_pc == "PROCESSING" and s.poison and s.attempts_left == 1,
        "ordinary_item_delivered": lambda s: not s.queued and not s.poison and s.outcome == "DELIVERED",
        "poison_item_dead_lettered": lambda s: not s.queued and s.poison and s.outcome == "DEAD_LETTERED",
    },
)

MUTANTS = [
    Mutant("sleep_without_rechecking_wakeup", step=make_step(recheck_wakeup_before_park=False),
           expect_kind=("QUIESCENCE",), expect_check="unexpected_terminal_state"),
    Mutant("retry_poison_item_forever", step=make_step(retry_forever=True),
           expect_kind=("LIVELOCK",), expect_check="non_progress_cycle"),
]
