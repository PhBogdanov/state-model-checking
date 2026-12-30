# state-model-checking

A small Python model checker and an [Agent Skill](skills/state-model-checking/SKILL.md) for finding races, deadlocks and retry loops. Python 3.10+, standard library only.

## Can a refresh put the token back after logout?

A request starts refreshing a token. The user logs out while the network is busy. The reply arrives and the app saves it. [This model](examples/tutorials/01_bug_hunt_token_refresh.py) has three fields and three possible actions.

Run from the repository root with Python 3.10 or later.

```bash
python3 -I -B skills/state-model-checking/scripts/bfs_check.py --quick examples/tutorials/01_bug_hunt_token_refresh.py
```

The example is intentionally broken. Exit code **1** means the checker found the bug. Here is the shortest trace.

```text
[1] start refresh -> {refresh='pending'}
[2] log out -> {signed_in=False, has_token=False}
[3] save reply -> {has_token=True, refresh='done'}
```

What if we save the reply only when someone is signed in? Try signing in to B while the reply for A is still in flight.

```bash
python3 -I -B examples/tutorials/replay_refresh.py
```

```text
When A replies     Always save   Signed in?    Same session?   Expected
Still in A         A.new         A.new         A.new           A.new
Logged out         A.new         empty         empty           empty
Now in B           A.new         A.new         B.current       B.current
```

The [asyncio replay](examples/tutorials/replay_refresh.py) holds the reply until the session changes. It uses labels in place of credentials. The last row is why the fix compares the current session to the one that started the request.

## Pick a question

If a few deterministic tests answer the question, use them. [Consider a model](skills/state-model-checking/SKILL.md#when-to-model) when a failure would be costly and it's unclear which combinations of steps could produce a wrong result or leave work unfinished.

| Mode | Question | Observable result |
| --- | --- | --- |
| Bug hunting | [Can a late reply undo logout?](examples/tutorials/01_bug_hunt_token_refresh.py) | The token reappears in three steps. |
| Fix verification | [Does the guard protect the next session too?](examples/tutorials/02_fix_verify_token_refresh.py) | B keeps its token. A second request sharing a failed refresh stops waiting. |
| Design verification | [Can a worker sleep through new work or retry forever?](examples/tutorials/03_design_verify_queue_worker.py) | A queued message wakes the worker. After two failed attempts, it moves to the dead-letter queue. |
| Fix verification | [Can an old read refill an invalidated cache?](examples/tutorials/04_cache_stampede_invalidation.py) | A late v1 is discarded. A fresh v2 is still cached. |

[Run the tutorials](examples/tutorials/README.md) for the schedules, expected exits and assumptions. [Compose Multiplatform case studies](examples/README.md) connect models to Kotlin code and platform tests.

## How it works

The agent reads the implementation, its callers and the code that delivers the callbacks. It writes a small Python model of what each participant can do next. [`bfs_check.py`](skills/state-model-checking/scripts/bfs_check.py) explores reachable states in breadth-first order. The agent then tries to reproduce the failing schedule against the real implementation.

## What a run checks

Bug hunting starts with a `SPEC` and `--quick`. Once the fix is in the model, a strict run needs witnesses and `MUTANTS`. The [starter template](skills/state-model-checking/references/examples.md) has all three.

- **Safety and deadlocks.** A broken invariant or a terminal state that fails its checks comes with a shortest trace. A useful terminal check accounts for every worker, including the one still waiting for a callback.
- **Livelocks.** A cycle of steps without progress comes with a path into the cycle and one trip around it. By default every edge counts as non-progress. A model can mark progress with `is_progress`. The checker assumes no scheduler fairness.
- **Coverage.** A mutant changes the transitions and names the check expected to catch it. `[UNCOVERED]` lists checks that caught no mutant. It can appear in a passing run.
- **Bounds.** Exceeding a search limit reports `STATE_LIMIT`. The search is incomplete.

The search assumes sequential consistency. It can't tell how likely a schedule is, what a missing callback does or which operations the hardware might reorder. Models are executable Python and need the same trust as any other script.

## Using the skill

The [skills CLI](https://github.com/vercel-labs/skills) supports installation from GitHub with `npx skills add PhBogdanov/state-model-checking`.

The [local installer](scripts/install.sh) supports Claude Code, Codex, Cursor and Antigravity. For example, a global Codex install takes one command.

```bash
./scripts/install.sh --codex
```

Other targets are `--claude`, `--cursor`, `--antigravity` and `--agents`. Codex uses `$CODEX_HOME/skills` when set and `~/.agents/skills` otherwise.

For a project install, `./scripts/install.sh --project /path/to/project --with-claude` copies the skill into `.agents/skills` and links it from `.claude/skills`. Replacing an existing installation requires `--force`.

### Example prompt

> Check what happens if logout finishes while a refresh is pending. Include a second login before the reply arrives. Show the shortest failing schedule, then replay it with a controlled response in a regression test.

## How to get a green check for a race that can't happen

In the [worker example](skills/state-model-checking/references/examples.md), a worker starts I/O, a reset bumps the epoch and the worker tries to commit an old result. A witness is a state the search has to reach. This one looks plausible.

```python
not s.can_reset and s.worker_pc == "DONE"
```

The reset happened. The worker finished. Did they overlap?

That check still passes if the worker starts and finishes before the reset. It gets worse. With reset disabled during I/O in the base model and the original mutant left in place, **strict mode still reports `[MUTATIONS PASS]`**. Only the mutant can hit the race.

The useful question is whether there's a moment when the worker is still waiting and its copy of the epoch is already stale.

```python
s.worker_pc == "IO_CALL" and s.captured_epoch != s.epoch
```

With the same edit to the base model, the checker now reports `UNREACHED_WITNESS`.

## `dispatch()` threw. Did the task run?

On Desktop, there's a slightly more annoying answer. **It hasn't run yet. It's about to.**

Here's a five-step trace from the [model of Compose Multiplatform's `FlushCoroutineDispatcher`](examples/flush_dispatcher_rollback.py). It puts one bug back into the version proposed in the PR. If the host rejects a request to start draining the queue, `dispatch()` throws even when rollback couldn't remove the task.

| Step | `dispatch()` | `flush()` on another thread |
| --- | --- | --- |
| 1 | Adds a task to the queue and releases the lock. | |
| 2 | The host rejects the request to start a drain. | |
| 3 | | Takes the task off the queue. |
| 4 | Tries to remove the task, finds nothing and throws anyway. | |
| 5 | | Runs the task. |

On single-threaded Web, a synchronous call to `flush()` inside the host dispatcher can run the task **before** the host throws. Same [broken contract](https://kotlinlang.org/api/kotlinx.coroutines/kotlinx-coroutines-core/kotlinx.coroutines/-coroutine-dispatcher/dispatch.html), opposite order.

Once those five steps are on paper, writing the test is fairly straightforward. The part worth automating is coming up with step 3.

I used this approach while working on two Compose Multiplatform PRs, the [dispatcher](https://github.com/JetBrains/compose-multiplatform-core/pull/3753) and the [Hybrid Metal renderer](https://github.com/JetBrains/compose-multiplatform-core/pull/3755). Both PRs were open at the time of writing. Each has its original Python checker attached. The smaller examples here use the shared engine that grew out of those reviews.

I replayed those five steps on two JVM threads using a temporary copy of the dispatcher. Latches paused the [catch block](https://github.com/JetBrains/compose-multiplatform-core/blob/502c2f85a48f1523a705a1b40a4b7e04125b46ab/compose/ui/ui/src/skikoMain/kotlin/androidx/compose/ui/platform/FlushCoroutineDispatcher.skiko.kt#L157-L177) before rollback and [`flush()`](https://github.com/JetBrains/compose-multiplatform-core/blob/502c2f85a48f1523a705a1b40a4b7e04125b46ab/compose/ui/ui/src/skikoMain/kotlin/androidx/compose/ui/platform/FlushCoroutineDispatcher.skiko.kt#L338-L351) just before `task.run()`. On the [old code](https://github.com/JetBrains/compose-multiplatform-core/blob/ee776eec4f70ff752431fc4cfbe8c47e346a5dff/compose/ui/ui/src/skikoMain/kotlin/androidx/compose/ui/platform/FlushCoroutineDispatcher.skiko.kt#L150-L155), `dispatch()` threw and the task ran. With the fix, `dispatch()` returned normally and the task ran once.

The [two regression tests in the PR](https://github.com/JetBrains/compose-multiplatform-core/blob/502c2f85a48f1523a705a1b40a4b7e04125b46ab/compose/ui/ui/src/skikoTest/kotlin/androidx/compose/ui/platform/FlushCoroutineDispatcherTest.kt#L969-L1056) use a reentrant `flush()`. One dispatches the same `Runnable` again. The other checks that a coroutine which already started can still finish normally.

### Run the dispatcher example

From the repository root, one command checks the fixed model and two deliberately broken versions (mutants).

```bash
python3 -I -B skills/state-model-checking/scripts/bfs_check.py examples/flush_dispatcher_rollback.py
```

The fixed model visits 48 states on Desktop and 38 on Web. Both pass. The first mutant restores the unconditional throw. The second tries `0` as the idle thread ID. On Web, `0` is a perfectly good ID for the running thread. Both mutants get caught.

<details>
<summary>Reproducing the five-step failure</summary>

This exploratory run isolates the first mutant on Desktop. It prints the trace and exits with code `1`. The temporary file is removed on exit.

```bash
(
  set -e
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' EXIT
  cat > "$work/buggy_flush.py" <<'PY'
import sys
from dataclasses import replace
sys.path.insert(0, "examples")
from flush_dispatcher_rollback import DESKTOP_SPEC, make_step

SPEC = replace(DESKTOP_SPEC, step=make_step(unconditional_rethrow_on_reject=True))
PY
  python3 -I -B skills/state-model-checking/scripts/bfs_check.py --quick "$work/buggy_flush.py"
)
```

```text
[FAIL:SAFETY] flush_dispatcher_desktop (no_execution_and_rejection): dispatch() reported failure and the task still ran
  explored: 50 states, 87 transitions, actions=9, 0 terminal, max_depth=5 (0.000s)
  shortest counterexample (5 steps):
    [0] INIT -> q=0 run=0 tid=-1 D=IDLE F=IDLE O=IDLE threw=False
    [1] D:enqueue_task -> q=1 run=0 tid=-1 D=LAUNCH_DRAIN F=IDLE O=IDLE threw=False
    [2] D:host_launch_rejected -> q=1 run=0 tid=-1 D=ROLLBACK_WAIT_LOCK F=IDLE O=IDLE threw=False
    [3] F:pop_and_mark_performing -> q=0 run=0 tid=1 D=ROLLBACK_WAIT_LOCK F=RUNNING_TASK O=IDLE threw=False
    [4] D:rollback_under_lock -> q=0 run=0 tid=1 D=DONE F=RUNNING_TASK O=IDLE threw=True
    [5] F:execute_and_clear_performing -> q=0 run=1 tid=-1 D=DONE F=DONE O=IDLE threw=True
```

</details>

## Can this happen in the real code?

An early version of the Metal example produced a nine-step trace of an old frame overwriting a newer one when a barrier was released early. The [renderer](https://github.com/JetBrains/compose-multiplatform-core/blob/c5d4d5867f93ac3ce6860e22429367695a6d7387/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/window/HybridMetalRedrawer.ios.kt#L308-L314) had one more check than the model did. It also checked the number of GPU command buffers still in flight. Adding that check made the trace disappear.

The [current Metal example](examples/metal_redrawer_barrier.py) asks who closes the context if the wait times out. Suppose the last GPU callback runs just before the UI stashes the context for that callback to close. Who's left to pick it up? The [locked recheck](https://github.com/JetBrains/compose-multiplatform-core/blob/c5d4d5867f93ac3ce6860e22429367695a6d7387/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/window/HybridMetalRecovery.ios.kt#L160-L204) handles exactly this case.

A [separate model](examples/metal_retry_budget.py) came from a failing check called M12 in the original review. The old frame used its last retry. A fresh update arrived before the next draw. When Metal returned no drawable, the new frame gave up on its **first** failure. In the model, raising the limit from three to five only delays the same bug. The [PR resets the counter when the scene changes](https://github.com/JetBrains/compose-multiplatform-core/blob/c5d4d5867f93ac3ce6860e22429367695a6d7387/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/window/MetalRedrawer.ios.kt#L48-L59).

## What turned up in two more reviews

Both failures reproduced on the PR heads and on [`jb-main` at `6296e8b`](https://github.com/JetBrains/compose-multiplatform-core/commit/6296e8bcba1826954ce9c38076c8c540f9598dd6). They predate those PRs. In these two examples `SPEC` models a local fix and the mutant restores the published behavior.

| Model | Local regression test |
| --- | --- |
| [iOS frame listener](examples/frame_listener_restart.py) | Stop and restart a listener between ticks. The next tick called it twice. The real `KeyboardInsetsManager` also ended up registered twice. |
| [Web input](examples/web_input_checkpoint.py) | While committing `a`, a callback synchronously dispatched a synthetic `beforeinput` for `b`. Chrome delivered both events. Compose committed only `a` on JS and Wasm. |

[Reproduction notes](examples/README.md) cover the Kotlin code, the test setup and what each run actually establishes.

## Other checks

The [Web cache model](examples/weak_keys_cache_finalizer.py) checks whether a late finalizer can delete a freshly inserted entry. The following commands run the strict models, the refresh replay and the test suite.

```bash
(
  set -e
  for model in examples/*.py examples/tutorials/0[2-4]_*.py; do
    python3 -I -B skills/state-model-checking/scripts/bfs_check.py "$model"
  done
  python3 -I -B examples/tutorials/replay_refresh.py
  python3 -I -B -m unittest discover -s skills/state-model-checking/scripts -p 'test_*.py'
)
```

[MIT](LICENSE)
