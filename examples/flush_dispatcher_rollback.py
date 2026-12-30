"""Can a task run even though dispatch() reported failure?

JetBrains/compose-multiplatform-core PR #3753
  First PR commit  ee776eec4f70ff752431fc4cfbe8c47e346a5dff
  PR revision      502c2f85a48f1523a705a1b40a4b7e04125b46ab
  Tests   compose/ui/ui/src/skikoTest/kotlin/androidx/compose/ui/platform/
          FlushCoroutineDispatcherTest.kt, lines 969–1056

The old catch block released the drain slot and rethrew the exception. The
fix rethrows only if rollback removed the caller's task. The first mutant
keeps the fixed queue and restores just the unconditional throw.

On Desktop, flush() can pop a task, pause while dispatch() throws, then run
it. On Web, a reentrant flush() can finish before the host throws. Either
order violates the same contract if dispatch() reports failure to its caller.

The second mutant tests a design choice in the new performingRunThreadId
fast path. Zero is a valid thread ID on Web, so the idle sentinel is -1.
The older revision used a boolean.

Model assumptions:
  - Collapses `ImmediateTaskQueue` to one tracked task (`queued: bool`) with
    sequence-checked rollback (`was_still_queued`) and models each
    `synchronized(immediateTasksLock)` block as one atomic transition.
  - Desktop (`multi_threaded=True`) allows OS-thread interleavings across
    `LAUNCH_DRAIN`, `ROLLBACK_WAIT_LOCK`, and `RUNNING_TASK`. Web
    (`multi_threaded=False`) models a single-threaded event loop where `flush()`
    only overlaps `dispatch()` via synchronous re-entrancy during `LAUNCH_DRAIN`
    (completing inline before `host.dispatch` returns or throws) and
    `hasImmediateTasks()` overlaps `RUNNING_TASK` only via synchronous re-entrancy
    from inside the running task body.
  - Assumes sequentially consistent `@Volatile` and monitor-lock visibility.
"""
from dataclasses import dataclass, replace
from bfs_check import Mutant, Spec

NO_THREAD_ID = -1
UNPROBED_TID = -2


@dataclass(frozen=True)
class State:
    worker_tid: int
    multi_threaded: bool
    queued: bool = False
    executed_count: int = 0
    performing_tid: int = NO_THREAD_ID
    dispatch_pc: str = "IDLE"
    dispatch_threw: bool = False
    flush_pc: str = "IDLE"
    obs_pc: str = "IDLE"
    obs_read_tid: int = UNPROBED_TID
    false_idle_seen: bool = False


def make_step(
    *,
    unconditional_rethrow_on_reject: bool = False,
    buggy_zero_sentinel: bool = False,
):
    def is_idle_tid(tid: int) -> bool:
        return tid in (NO_THREAD_ID, 0) if buggy_zero_sentinel else tid == NO_THREAD_ID

    def step(s: State):
        stack_free_for_dispatch = s.multi_threaded or (
            s.flush_pc != "RUNNING_TASK" and s.obs_pc != "CHECK_QUEUE_LOCK"
        )
        if s.dispatch_pc == "IDLE" and stack_free_for_dispatch:
            yield "D:enqueue_task", replace(s, queued=True, dispatch_pc="LAUNCH_DRAIN")
        elif s.dispatch_pc == "LAUNCH_DRAIN" and stack_free_for_dispatch:
            yield "D:host_launch_ok", replace(s, dispatch_pc="DONE")
            yield "D:host_launch_rejected", replace(s, dispatch_pc="ROLLBACK_WAIT_LOCK")
        elif s.dispatch_pc == "ROLLBACK_WAIT_LOCK" and stack_free_for_dispatch:
            was_still_queued = s.queued
            threw = True if unconditional_rethrow_on_reject else was_still_queued
            yield "D:rollback_under_lock", replace(
                s,
                queued=False,
                dispatch_threw=threw,
                dispatch_pc="DONE",
            )

        can_enter_flush = s.multi_threaded or (
            s.obs_pc != "CHECK_QUEUE_LOCK"
            and s.dispatch_pc in ("LAUNCH_DRAIN", "DONE")
        )
        if s.flush_pc == "IDLE" and s.dispatch_pc != "IDLE" and can_enter_flush:
            if s.queued:
                yield "F:pop_and_mark_performing", replace(
                    s,
                    queued=False,
                    performing_tid=s.worker_tid,
                    flush_pc="RUNNING_TASK",
                )
            elif s.dispatch_pc == "DONE":
                yield "F:nothing_to_flush", replace(s, flush_pc="DONE")
        elif s.flush_pc == "RUNNING_TASK" and (
            s.multi_threaded or s.obs_pc != "CHECK_QUEUE_LOCK"
        ):
            yield "F:execute_and_clear_performing", replace(
                s,
                executed_count=s.executed_count + 1,
                performing_tid=NO_THREAD_ID,
                flush_pc="DONE",
            )

        if s.obs_pc == "IDLE":
            yield "O:read_performing_tid", replace(
                s, obs_pc="CHECK_QUEUE_LOCK", obs_read_tid=s.performing_tid
            )
        elif s.obs_pc == "CHECK_QUEUE_LOCK":
            saw_not_performing = is_idle_tid(s.obs_read_tid)
            active_work = s.queued or s.flush_pc == "RUNNING_TASK"
            currently_idle_under_lock = (not s.queued) and is_idle_tid(s.performing_tid)
            false_idle = saw_not_performing and active_work and currently_idle_under_lock
            yield "O:check_queue_under_lock", replace(
                s, obs_pc="DONE", false_idle_seen=s.false_idle_seen or false_idle
            )

    return step


def build_spec(name: str, *, worker_tid: int, multi_threaded: bool) -> Spec[State]:
    return Spec(
        name=name,
        init=State(worker_tid=worker_tid, multi_threaded=multi_threaded),
        step=make_step(),
        invariants={
            "no_execution_and_rejection": lambda s: (
                "dispatch() reported failure and the task still ran"
                if (s.dispatch_threw and s.executed_count > 0)
                else None
            ),
            "at_most_once_execution": lambda s: s.executed_count <= 1,
            "no_false_idle": lambda s: not s.false_idle_seen,
        },
        quiescence={
            "all_actors_done_and_accounted": lambda s: (
                s.dispatch_pc == "DONE"
                and s.flush_pc == "DONE"
                and s.obs_pc == "DONE"
                and not s.queued
                and (s.executed_count == 1) != s.dispatch_threw
            ),
        },
        witnesses={
            "flush_owns_task_at_rollback": lambda s: (
                s.dispatch_pc == "ROLLBACK_WAIT_LOCK"
                and (s.flush_pc == "RUNNING_TASK" if s.multi_threaded else s.executed_count == 1)
            ),
            "observer_probed_during_run": lambda s: (
                s.obs_pc == "CHECK_QUEUE_LOCK" and s.obs_read_tid == s.worker_tid
            ),
        },
        state_formatter=lambda s: (
            f"q={int(s.queued)} run={s.executed_count} tid={s.performing_tid} "
            f"D={s.dispatch_pc} F={s.flush_pc} O={s.obs_pc} threw={s.dispatch_threw}"
        ),
    )


DESKTOP_SPEC = build_spec("flush_dispatcher_desktop", worker_tid=1, multi_threaded=True)
WEB_SPEC = build_spec("flush_dispatcher_web_tid0", worker_tid=0, multi_threaded=False)

SPECS = [DESKTOP_SPEC, WEB_SPEC]

MUTANTS = [
    Mutant(
        name="rethrow_without_checking_rollback_winner",
        step=make_step(unconditional_rethrow_on_reject=True),
        expect_kind=("SAFETY",),
        expect_check="no_execution_and_rejection",
    ),
    Mutant(
        name="zero_thread_id_sentinel_on_web",
        step=make_step(buggy_zero_sentinel=True),
        expect_kind=("SAFETY",),
        expect_check="no_false_idle",
        target="flush_dispatcher_web_tid0",
    ),
]
