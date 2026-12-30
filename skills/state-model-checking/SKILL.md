---
name: state-model-checking
description: |
  Find races, deadlocks and livelocks by exploring a bounded Python model.
  Use in design, debugging, code review or fix verification when a failure would
  be costly and it is hard to establish safety or progress across interacting
  state transitions, event orderings, waits or retries. Prefer focused tests
  when they settle the question.
---

# State model checking

The question is which order of events can break a specific contract. A compact Python model describes the legal steps. [The checker](scripts/bfs_check.py) searches reachable states and returns a trace to try against the real implementation.

## When to model

Start with the guarantee. What must never happen, or what work must eventually finish? Assess the cost of breaking that guarantee, including how widely a failure could spread and how hard it would be to recover.

For high-impact risks, look for paths that interact. Can an earlier decision become invalid before it takes effect? Can all remaining actions be blocked, or can work repeat without progress? You don't need to know a failing sequence before starting.

When choosing a technique, prefer direct checks if the impact is minor or the code and a few tests settle the question. Async code and large state counts alone do not justify a search.

Model the smallest part that preserves the unresolved interaction. Record bounds and any omitted behavior that could affect the result.

## Choose a mode

| Mode | Evidence |
| --- | --- |
| Bug hunting | A `--quick` run on the current behavior. A failure is useful evidence. Keep the failing trace and check whether it can occur in real code. Respect read-only scope. |
| Fix verification | The pre-fix model fails for the intended reason. The fixed model passes strict mode and catches the old behavior as a mutant. The same deterministic test fails before the production fix and passes after it. |
| Design verification | A strict run covers the risky orderings and successful outcomes. Before code exists, record the schedules and expected results as test cases. Replay them once the implementation exists. |

## 1. Check the boundaries

Read the implementation and its immediate neighbors, or the proposed design if there is no code yet. Which callers can actually enter? Can a callback run inline? Can the producer suspend, buffer, drop or conflate an update? A timestamp alone cannot establish event order.

Map each transition to a code location or design rule in a short table. Flag assumptions that could change the result.

| Model transition | Code or design rule | What makes it reachable? |
| --- | --- | --- |
| Reset during I/O | Worker read and reset handler | The worker releases the lock before awaiting the response. The caller can still reset the resource. |

## 2. Model the protocol

The [runnable template and six modeling pitfalls](references/examples.md) show a worker, a reset and a stale commit.

- **State.** Use a frozen dataclass or immutable tuple. Include every fact that affects the next step or a check. Python equates `True` with `1` and `False` with `0`. Distinct tags keep those states separate.
- **Steps.** `step(state)` yields every enabled `(action_label, next_state)` pair. Separate a shared read, a suspension and a later write. Keep an uninterrupted critical section together when peers use the same lock. Model a lock-free fast path and its locked recheck separately. On a single thread, include switches only where the runtime can actually suspend, yield or reenter.
- **Bounds.** Cap actors, requests and retries. Preserve identity when stale callbacks matter. Model external failures independently of the counter under test. For N retries, include N failures followed by success. A growing counter can hide a cycle by making every state unique. Report the bounds.
- **Safety.** Define named `invariants` before writing transitions. They run in every visited state. Check functions return `True` or `None` on success and `False` or a nonempty error string on failure.
- **Witnesses.** Require a reachable state at the hazard point, such as `s.worker_pc == "IO_CALL" and s.captured_epoch != s.epoch`. Two final flags can both be true after sequential execution. A useful negative control is to remove just the overlap from the base model and confirm `UNREACHED_WITNESS`.
- **Successful outcomes.** For each promised success, add a witness for the observable result. A worker that discards every reply never writes stale data. Check that a fresh reply actually changes storage. If callers can share work, cover both single and shared requests. Remove the success path from the base alone and confirm the check fails.

### Termination and progress

A terminal state has zero outgoing transitions. A blocked worker can be stuck even when every lock is free.

| `terminal_policy` | Contract |
| --- | --- |
| `required` (default) | At least one terminal state. Strict mode requires a nonempty `quiescence` map. Its checks should account for every actor, queue and lock. |
| `optional` | A run may have no terminal states. If it reaches any, strict mode requires `quiescence`. |
| `forbidden` | A perpetual protocol fails at any dead end. Leave `quiescence` empty and check idle conditions in `invariants`. |

Every transition counts as non-progress by default. For a service loop, define `is_progress(before, action, after)` around useful work, such as completing a request. Both this predicate and witnesses return booleans. A reachable non-progress cycle can repeat forever, even when it has an exit. The search assumes no fairness.

## 3. Run and challenge the model

The engine needs Python 3.10+ and the standard library. Models are executable Python. The `-I -B` flags isolate imports and suppress bytecode writes. Only trusted models should run.

With `skill_dir` pointing to the directory containing this file, the following shell function accepts a self-contained model on standard input. Both `check_state_model --quick < model.py` and `check_state_model < model.py` preserve the CLI status during cleanup.

```bash
check_state_model() (
  set -e
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' EXIT
  cat > "$work/model.py"
  python3 -I -B "$skill_dir/scripts/bfs_check.py" "$@" "$work/model.py"
)
```

- **Exploration.** A module defines `SPEC = Spec(init=..., step=..., ...)` or `SPECS` for several named configurations. With `--quick`, `MUTANTS` may be omitted. If supplied, they run with relaxed checks.
- **Strict verification.** Omit `--quick`. Each base needs livelock checking and nonempty witnesses that are false initially. Define a nonempty `MUTANTS` list. Each `Mutant(name, step=..., expect_check=...)` changes only transitions. An optional `target` selects one configuration by name or mapping key. Otherwise the mutant must be caught on every configuration.
- **Coverage.** A mutant should remove one real guard or change one ordering. An unrelated self-loop proves little. Only matching safety, quiescence or livelock failures count. The names `non_progress_cycle`, `no_terminal_states` and `unexpected_terminal_state` belong to the engine. A passing run can list `[UNCOVERED]` checks. Report those gaps.

Exit codes are `0` for success, `1` for a failed check, `2` for CLI or model configuration errors and `3` for a passing base missing mandatory mutants. Exceeding `max_states=200_000` or `max_transitions_per_state=10_000` reports `STATE_LIMIT`. The search is incomplete.

## 4. Replay the trace

Safety and quiescence failures include a shortest trace. A cycle report includes a path into the cycle and one complete turn. Check the steps against the boundary table and [runtime assumptions](references/examples.md#runtime-blind-spots-beyond-sequential-python).

When code exists, reproduce the schedule with the real class and relevant neighbors. Paired latches can hold a worker between reading and committing without sleeps. Assert the observable outcome. Report the trace, test result, impact and remaining assumptions. Keep unconfirmed schedules labeled as hypotheses. A short race window alone says little about the cost of a failure.
