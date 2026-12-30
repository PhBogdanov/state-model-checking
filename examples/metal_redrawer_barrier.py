"""When can HybridMetalRedrawer release the context after dispose()?

Design check from JetBrains/compose-multiplatform-core PR #3755, c5d4d5867f93.
See HybridMetalRedrawer.ios.kt (dispose, onInflightCommandBufferFinished)
and HybridMetalRecovery.ios.kt (disposeOrDefer, takeDeferredCleanupLocked).
The mutations test two ways of breaking the teardown protocol in this PR.

One foreground frame, one FIFO Metal queue, one command buffer. The render
queue can finish a submission that already passed its last lifecycle check.
GPU scheduling resolves a frame, but only completion releases its resources.
One bit represents the group and counter together. The early-release mutant
moves BOTH to scheduling. Releasing just the group leaves the locked recheck.

The wait can time out. Reading the counter and stashing deferred cleanup
is one critical section shared with the last completion. A posted cleanup
runs on the main thread. Background disposal and GPU errors are out of scope.
The separate metal_retry_budget.py example covers drawable acquisition failures.
"""
from dataclasses import dataclass, replace

from bfs_check import Mutant, Spec


@dataclass(frozen=True)
class State:
    frame: str = "IDLE"
    gpu: str = "NONE"
    inflight: bool = False
    teardown: str = "IDLE"


def make_step(
    *,
    leave_on_scheduled: bool = False,
    stale_timeout: bool = False,
):
    def step(s: State):
        if s.frame == "IDLE":
            yield "UI:enqueue_frame", replace(s, frame="QUEUED")
        elif s.frame == "QUEUED":
            yield "RQ:begin_submission", replace(s, frame="ENCODING")
        elif s.frame == "ENCODING":
            yield "RQ:commit", replace(s, frame="SUBMITTED", gpu="COMMITTED", inflight=True)

        if s.gpu == "COMMITTED":
            yield "GPU:on_scheduled", replace(s, gpu="SCHEDULED", inflight=not leave_on_scheduled)
        elif s.gpu == "SCHEDULED":
            # The last completion claims any deferred cleanup under the same lock.
            teardown = "CLEANUP_POSTED" if s.teardown == "DEFERRED" else s.teardown
            yield "GPU:on_completed", replace(s, gpu="DONE", inflight=False, teardown=teardown)

        if s.teardown == "IDLE" and s.frame != "IDLE":
            frame = "DROPPED" if s.frame == "QUEUED" else s.frame
            yield "UI:dispose", replace(s, frame=frame, teardown="WAIT")
        elif s.teardown == "WAIT" and s.frame != "ENCODING":
            if s.inflight:
                yield "UI:wait_timed_out", replace(s, teardown="RECHECK")
            else:
                yield "UI:drained_close", replace(s, teardown="CLOSED")
        elif s.teardown == "RECHECK":
            if s.inflight or stale_timeout:
                yield "UI:defer_cleanup", replace(s, teardown="DEFERRED")
            else:
                yield "UI:recheck_and_close", replace(s, teardown="CLOSED")
        elif s.teardown == "CLEANUP_POSTED":
            yield "UI:run_cleanup", replace(s, teardown="CLOSED")

    return step


SPEC = Spec(
    name="hybrid_redrawer_teardown_barrier",
    init=State(),
    step=make_step(),
    invariants={
        "no_gpu_use_after_context_close": lambda s: (
            "Context closed before command buffer completion"
            if s.teardown == "CLOSED" and s.gpu in ("COMMITTED", "SCHEDULED") else None
        ),
    },
    quiescence={
        "teardown_completed_cleanly": lambda s: (
            "The GPU finished but no callback remains to claim deferred cleanup"
            if s.teardown == "DEFERRED" and s.gpu == "DONE"
            else s.teardown == "CLOSED" and s.frame in ("SUBMITTED", "DROPPED")
            and s.gpu in ("NONE", "DONE") and not s.inflight
        ),
    },
    witnesses={
        "teardown_during_gpu_work": lambda s: s.teardown == "WAIT" and s.gpu == "SCHEDULED",
        "completion_before_recheck": lambda s: s.teardown == "RECHECK" and s.gpu == "DONE",
        "completion_after_deferral": lambda s: s.teardown == "CLEANUP_POSTED",
    },
)

MUTANTS = [
    Mutant(
        name="release_barrier_on_scheduled",
        step=make_step(leave_on_scheduled=True),
        expect_kind=("SAFETY",),
        expect_check="no_gpu_use_after_context_close",
    ),
    Mutant(
        name="defer_based_on_stale_timeout",
        step=make_step(stale_timeout=True),
        expect_kind=("QUIESCENCE",),
        expect_check="teardown_completed_cleanly",
    ),
]
