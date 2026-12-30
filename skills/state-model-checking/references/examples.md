# A worker, a reset and a stale commit

## Minimal starter template

A worker records the current epoch before starting I/O. A reset clears the stored result and advances the epoch. The worker must save a result that is still current and discard one that predates a reset. The model allows one reset and one worker. The block below is a complete Python file for a strict run with the [checker](../scripts/bfs_check.py).

```python
from dataclasses import dataclass, replace
from bfs_check import Mutant, Spec


@dataclass(frozen=True)
class State:
    epoch: int = 1
    committed_epoch: int | None = None
    worker_pc: str = "IDLE"
    captured_epoch: int = 0
    can_reset: bool = True


def make_step(*, verify_epoch_on_commit: bool = True):
    def step(s: State):
        if s.worker_pc == "IDLE":
            yield "W:start_io", replace(s, worker_pc="IO_CALL", captured_epoch=s.epoch)
        elif s.worker_pc == "IO_CALL":
            next_committed = (
                s.captured_epoch
                if (not verify_epoch_on_commit or s.captured_epoch == s.epoch)
                else s.committed_epoch
            )
            yield "W:commit", replace(s, committed_epoch=next_committed, worker_pc="DONE")

        if s.can_reset:
            yield "C:reset", replace(s, epoch=s.epoch + 1, committed_epoch=None, can_reset=False)

    return step


SPEC = Spec(
    name="epoch_worker",
    init=State(),
    step=make_step(verify_epoch_on_commit=True),
    invariants={
        "no_stale_epoch_commit": lambda s: s.committed_epoch in (None, s.epoch),
    },
    quiescence={
        "actors_finished": lambda s: s.worker_pc == "DONE" and not s.can_reset,
    },
    witnesses={
        "reset_overlapped_inflight_io": lambda s: s.worker_pc == "IO_CALL" and s.captured_epoch != s.epoch,
        "fresh_commit": lambda s: s.worker_pc == "DONE" and s.committed_epoch == s.epoch,
    },
)

MUTANTS = [
    Mutant(
        name="skip_epoch_check_on_commit",
        step=make_step(verify_epoch_on_commit=False),
        expect_check="no_stale_epoch_commit",
    ),
]
```

The mutant skips the epoch check. The failing schedule is `W:start_io → C:reset → W:commit`. At the last step the epoch is 2 and the mutant commits 1. In a real test, a latch can hold the worker after it starts I/O. The test resets the resource, releases the worker and checks which value is visible.

## Six modeling pitfalls

The following fragments illustrate individual decisions. Only the starter above is a complete model.

### 1. Where can another actor run?

A single transition that reads the epoch and writes the result hides the entire race. In the template, `W:start_io` saves the observed epoch. `W:commit` reads it back after a possible reset. Comparing and writing in one step assumes those two operations are atomic with respect to reset. If reset can intervene there too, the comparison needs its own step.

### 2. Can the witness pass without overlap?

```python
# Both events can happen one after the other.
both_finished = lambda s: not s.can_reset and s.worker_pc == "DONE"

# The old epoch is still in use when reset advances the current one.
during_io = lambda s: s.worker_pc == "IO_CALL" and s.captured_epoch != s.epoch
```

A negative control for the starter is to insert this block after `SPEC` is defined. The mutant keeps its original transitions.

```python
original_step = SPEC.step

def serialized(s):
    for action, target in original_step(s):
        if action == "C:reset" and s.worker_pc == "IO_CALL":
            continue
        yield action, target

SPEC = replace(SPEC, step=serialized)
```

The overlap witness now fails with `UNREACHED_WITNESS`. Replacing it with `both_finished` lets strict mode pass. The mutant still hits the race even though the base model can no longer reach it.

The second witness, `fresh_commit`, catches a different mistake. A worker that discards every result can never commit a stale one. Keeping the original mutant and removing the write from the base makes `fresh_commit` unreachable. This is why the stored result starts empty.

State equality matters here too. Python dictionaries treat `1` and `True` as the same key. If a field can hold an ID or a flag, `("id", 1)` and `("flag", True)` keep the two states distinct.

### 3. Did the observer see a consistent snapshot?

A fast path might read a flag before acquiring the queue lock. The observer has to remember what it read across that gap. This example models a faulty observer that trusts the old flag under the lock even though work can start meanwhile.

```python
if s.obs_pc == "IDLE":
    yield "read_fast", replace(s, obs_pc="VERIFY", saw_idle=not s.active)
elif s.obs_pc == "VERIFY" and s.lock_owner is None:
    reports_idle = s.saw_idle and not s.queued
    yield "check_queue", replace(s, obs_pc="DONE", false_idle=reports_idle and s.active)
```

If the implementation rereads the flag under the lock, the corresponding condition is `s.saw_idle and not s.queued and not s.active`. A separate invariant checks `not s.false_idle`.

### 4. Is the search finite?

An ever-increasing attempt number makes each retry look like a new state. For a real retry budget, the remaining attempts belong in the state. For an unlimited retry loop, irrelevant attempt numbers can be omitted so the cycle becomes visible. A model-only bound limits the claim to that budget.

Suppose a client promises three retries. If the service always recovers on the second attempt, a client that starts with one retry already spent still passes. Track service failures separately from the client's counter. Allow three failures followed by success and require a path that delivers the result on attempt four. Starting one retry short should break that check.

```python
if s.remaining > 0:
    yield "retry", replace(s, remaining=s.remaining - 1, pc="REQUEST")
else:
    yield "give_up", replace(s, pc="DONE")
```

If request identity matters, a bounded supply of distinct IDs avoids accidentally equating a late callback with a fresh request.

### 5. Who is still waiting?

An empty queue and a free lock can coexist with a worker stuck on a receive. In a terminating model, the final check covers every actor.

```python
quiescence = {
    "clean_exit": lambda s: (
        s.worker_pc == "DONE" and s.producer_pc == "DONE"
        and s.lock_owner is None and not s.queue
    ),
}
```

A perpetual service can use `terminal_policy="forbidden"` with empty `quiescence`. A dead end now fails immediately. For an `IDLE → BUSY → IDLE` cycle, `is_progress=lambda before, action, after: action == "done"` marks completion as progress. A separate retry loop without a completion still fails.

### 6. Can a tap arrive between two updates?

A model might allow a submit action between an error and a fallback. The real button may be unmounted. The producer may also deliver both updates on the UI thread before the next input event.

A single transition is justified only if no relevant actor can observe or act on the intermediate value. This depends on the collector, buffering, scheduling and synchronous reentry. A test clock reading `0 ms` for both updates leaves their order relative to the tap unresolved.

```python
if s.button_mounted and s.button_enabled and not s.overlay_blocks_input:
    yield "tap", replace(s, pending_submit=(s.feed_state == "ERROR"))

# Separate steps when a collector can suspend or another actor can intervene.
if s.feed_pc == "FAIL":
    yield "emit_error", replace(s, feed_state="ERROR", feed_pc="FALLBACK")
elif s.feed_pc == "FALLBACK":
    yield "emit_fallback", replace(s, feed_state="READY", feed_pc="WAIT_TIMER")
```

## Runtime blind spots beyond sequential Python

- **Memory ordering.** This search assumes sequential consistency. Shared reads outside a common lock need a separate visibility argument under the target memory model. A device stress run can expose failures and still miss legal reorderings.
- **Contended cleanup.** Acquisition in a cancelled coroutine may succeed immediately or suspend and fail. Check the actual primitive and model both paths if resource release depends on them.
- **Exception contracts.** Cancellation, a domain error and a temporary I/O failure can trigger different retry, cleanup or parent-cancellation behavior.
- **Reentry and sentinels.** An immediate dispatcher can call back before the next statement. Platform values such as thread ID `0` on Web can also collide with an idle marker.

[Back to the workflow](../SKILL.md)
