"""Mode 3 (design verification): perpetual outbox queue worker with wakeup permit.

Run in strict mode (expected exit code 0):
  python3 -I -B skills/state-model-checking/scripts/bfs_check.py \
    examples/tutorials/03_design_verify_queue_worker.py

Models a long-lived background worker loop (`terminal_policy="forbidden"`):
  1. The worker checks the queue and parks in two steps. If the producer
     enqueues an item after `worker:observe_empty` and before `worker:park`,
     rechecking the `wakeup` permit prevents a lost-wakeup dead end.
  2. Transient delivery failures decrement `attempts_left` and route poison
     messages to a dead-letter queue (`worker:move_to_dlq`) instead of
     spinning in a non-progress retry cycle.
"""
from dataclasses import dataclass, replace

from bfs_check import Mutant, Spec

MAX_ATTEMPTS = 2


@dataclass(frozen=True)
class State:
    worker_pc: str = "RUNNING"
    queued: bool = False
    poison: bool = False
    wakeup: bool = False
    attempts_left: int = 0


def make_step(*, recheck_wakeup_before_park: bool = True, retry_forever: bool = False):
    def step(s: State):
        if not s.queued:
            next_pc = "RUNNING" if s.worker_pc == "PARKED" else s.worker_pc
            next_wakeup = False if s.worker_pc == "PARKED" else True
            yield "producer:enqueue", replace(
                s, worker_pc=next_pc, queued=True, poison=False,
                wakeup=next_wakeup, attempts_left=MAX_ATTEMPTS,
            )
            yield "producer:enqueue_poison", replace(
                s, worker_pc=next_pc, queued=True, poison=True,
                wakeup=next_wakeup, attempts_left=MAX_ATTEMPTS,
            )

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
                    s, worker_pc="RUNNING", queued=False, poison=False, attempts_left=0,
                )
            remaining = s.attempts_left if retry_forever else s.attempts_left - 1
            if remaining > 0:
                yield "worker:transient_fail_retry", replace(
                    s, worker_pc="RUNNING", attempts_left=remaining,
                )
            else:
                yield "worker:move_to_dlq", replace(
                    s, worker_pc="RUNNING", queued=False, poison=False, attempts_left=0,
                )

    return step


SPEC = Spec(
    name="perpetual_outbox_worker",
    init=State(),
    step=make_step(),
    terminal_policy="forbidden",
    is_progress=lambda _u, act, _v: act in ("worker:deliver_ok", "worker:move_to_dlq"),
    invariants={
        "attempts_bounded": lambda s: 0 <= s.attempts_left <= MAX_ATTEMPTS,
    },
    witnesses={
        "enqueue_after_empty_check": lambda s: s.worker_pc == "CHECKED_EMPTY" and s.queued,
        "poison_item_retried": lambda s: s.worker_pc == "PROCESSING" and s.poison and s.attempts_left == 1,
    },
)

MUTANTS = [
    Mutant("sleep_without_rechecking_wakeup", step=make_step(recheck_wakeup_before_park=False),
           expect_kind=("QUIESCENCE",), expect_check="unexpected_terminal_state"),
    Mutant("retry_poison_item_forever", step=make_step(retry_forever=True),
           expect_kind=("LIVELOCK",), expect_check="non_progress_cycle"),
]
