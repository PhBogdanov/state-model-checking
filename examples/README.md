# Examples by question

| What can go wrong? | Start with a small example | See it in Compose Multiplatform |
| --- | --- | --- |
| A late reply overwrites a newer value | [Logout and refresh](tutorials/README.md#1-find-a-bug) · [Cache invalidation](tutorials/README.md#4-try-a-cache) | [Delayed cache cleanup](weak_keys_cache_finalizer.py) |
| A caller or resource is left waiting | [Shared refresh failure](tutorials/README.md#2-check-a-fix) | [Dispatcher rollback](flush_dispatcher_rollback.py) · [GPU completion](metal_redrawer_barrier.py) |
| Work stalls or retries never stop | [Outbox worker](tutorials/README.md#3-check-a-design) | [Frame retry budget](metal_retry_budget.py) |
| Two callbacks race on one thread | [Logout during a request](tutorials/replay_refresh.py) | [Web input](web_input_checkpoint.py) · [iOS subscriptions](frame_listener_restart.py) |

The [tutorials](tutorials/README.md) are invented examples. They run with Python alone. The following case studies use small models of real code.

## From a trace to a test

I used separate Python checkers while working on [the dispatcher](https://github.com/JetBrains/compose-multiplatform-core/pull/3753) and [Hybrid Metal](https://github.com/JetBrains/compose-multiplatform-core/pull/3755). The verification kits attached to the PRs contain later versions of those checkers. These smaller examples use the common engine extracted afterwards. Each isolates one question, so the state counts and trace lengths differ from the original reports.

## Who spent the new frame's retries?

The first prototype let a frame retry three times when Metal couldn't provide a drawable. Here's a condensed version of a 22-step failure from the original checker, scenario M12.

1. The first update gets three nil drawables. The last retry timer asks for another draw.
2. The scene changes before the display callback runs. That one callback handles both requests.
3. The second update gets its first nil drawable. The counter already says three. The renderer gives up. In an idle scene, nothing schedules the next draw.

The two events that shared a display callback were adjacent in the original trace.

```text
16. TIMER:retry(fid=3,rc=3)->container.setNeedsDisplay(bounds=1)
17. EXT:invalidateDraw(v=2,fg=True)
```

A flag that says “we need a redraw” can describe either request. In the PR, [the scene](https://github.com/JetBrains/compose-multiplatform-core/blob/c5d4d5867f93ac3ce6860e22429367695a6d7387/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/scene/ComposeContainer.ios.kt#L337-L344) tells [the redrawer](https://github.com/JetBrains/compose-multiplatform-core/blob/c5d4d5867f93ac3ce6860e22429367695a6d7387/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/window/MetalRedrawer.ios.kt#L48-L59) whether it has fresh content. Only a fresh update or a synchronous draw resets the counter there.

A local iOS Simulator test used the PR's `onDraw` and [retry controller](https://github.com/JetBrains/compose-multiplatform-core/blob/c5d4d5867f93ac3ce6860e22429367695a6d7387/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/window/HybridMetalRecovery.ios.kt#L285-L333). A test redrawer simulated nil drawables and fired each timer manually. After the fifth request, a fresh update got another retry and the unchanged scene stopped. Removing the fresh-update reset broke the first assertion. This tests scheduling without drawing on a GPU.

### What if the counter resets to one?

The [first version of this example](https://github.com/PhBogdanov/state-model-checking/blob/v0.1.0/examples/metal_retry_budget.py) always gave the new frame a drawable by its second attempt. I deliberately started its counter at one. Both configurations passed, even though the frame had lost a retry.

The [updated model](metal_retry_budget.py) counts failures on the new content separately from the renderer's retry counter. With three retries, it must be possible to fail three draws and present on the fourth. With five, the sixth draw must be reachable. For unchanged content, Metal may keep failing indefinitely and the renderer must eventually stop.

```bash
python3 -I -B skills/state-model-checking/scripts/bfs_check.py examples/metal_retry_budget.py
```

Both limits catch four mistakes. Inheriting the old count or starting one short can lose the new frame. Scheduling one extra retry exceeds the limit. Resetting on every draw can keep an unchanged scene retrying forever.

<details>
<summary>Print the two failing schedules from the repository root</summary>

```bash
python3 -I -B - <<'PY'
import sys
sys.path[:0] = ["skills/state-model-checking/scripts", "examples"]
from bfs_check import bfs_check
from metal_retry_budget import build_spec, make_step

for step in (make_step(inherit_retries=True), make_step(fresh_count=1)):
    print(bfs_check(build_spec(3), step=step).format())
PY
```

Both traces take 12 steps in the small model. The first stops after one failed draw of the new content, the second after three. In both cases the next attempt could have succeeded.

</details>

## What happens after a timeout?

My first model of the Metal barrier produced a nine-step trace of an old frame overwriting a newer one. The [renderer](https://github.com/JetBrains/compose-multiplatform-core/blob/c5d4d5867f93ac3ce6860e22429367695a6d7387/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/window/HybridMetalRedrawer.ios.kt#L308-L314) had one more check than the model did. It also checked the number of GPU command buffers still in flight. Adding that check made the trace disappear.

The [teardown model](metal_redrawer_barrier.py) tracks a single command buffer. The UI waits for the render queue and then for GPU completion. Two orderings matter once the wait times out.

| Last completion | Who releases the context? |
| --- | --- |
| Before the UI takes the lock again | The UI sees zero inflight buffers and releases immediately. |
| After the UI has stored the deferred cleanup | The completion handler claims the cleanup once and posts it to the main queue. |

The [two decisions share a lock](https://github.com/JetBrains/compose-multiplatform-core/blob/c5d4d5867f93ac3ce6860e22429367695a6d7387/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/window/HybridMetalRecovery.ios.kt#L160-L225). In a local Kotlin/Native test of that lifecycle class, counting doubles stood in for Metal resources. Reusing the pre-wait count left the context open in the first ordering. This was a deliberate mutation.

## Did the dispatcher report failure before the task ran?

In the failing Desktop run, `dispatch()` threw while another thread already held the task. That thread ran it a moment later.

The [model of Compose Multiplatform's `FlushCoroutineDispatcher`](flush_dispatcher_rollback.py) shrinks the queue to one task. This trace restores an old bug. If the host rejects a request to start draining the queue, `dispatch()` throws even when rollback couldn't remove the task.

| Step | `dispatch()` | `flush()` on another thread |
| --- | --- | --- |
| 1 | Adds a task to the queue and releases the lock. | |
| 2 | The host rejects the request to start a drain. | |
| 3 | | Takes the task off the queue. |
| 4 | Tries to remove the task, finds nothing and throws anyway. | |
| 5 | | Runs the task. |

On single-threaded Web, a synchronous call to `flush()` inside the host dispatcher can run the task **before** the host throws. Same [broken contract](https://kotlinlang.org/api/kotlinx.coroutines/kotlinx-coroutines-core/kotlinx.coroutines/-coroutine-dispatcher/dispatch.html), opposite order.

Once those five steps are on paper, writing the test is fairly straightforward. The part worth automating is coming up with step 3.

The [first version](https://github.com/JetBrains/compose-multiplatform-core/blob/ee776eec4f70ff752431fc4cfbe8c47e346a5dff/compose/ui/ui/src/skikoMain/kotlin/androidx/compose/ui/platform/FlushCoroutineDispatcher.skiko.kt#L150-L155) already batched work. The [next commit](https://github.com/JetBrains/compose-multiplatform-core/commit/502c2f85a48f1523a705a1b40a4b7e04125b46ab) added rollback by sequence number.

I replayed those five steps on two JVM threads using a temporary copy of the dispatcher. Latches paused the [catch block](https://github.com/JetBrains/compose-multiplatform-core/blob/502c2f85a48f1523a705a1b40a4b7e04125b46ab/compose/ui/ui/src/skikoMain/kotlin/androidx/compose/ui/platform/FlushCoroutineDispatcher.skiko.kt#L157-L177) before rollback and [`flush()`](https://github.com/JetBrains/compose-multiplatform-core/blob/502c2f85a48f1523a705a1b40a4b7e04125b46ab/compose/ui/ui/src/skikoMain/kotlin/androidx/compose/ui/platform/FlushCoroutineDispatcher.skiko.kt#L338-L351) just before `task.run()`. The caller recorded the outcome of `dispatch()` and let the task run. Both pauses used local test hooks.

| JVM code | Caller saw | Executions | Two reentrant tests from [the PR](https://github.com/JetBrains/compose-multiplatform-core/blob/502c2f85a48f1523a705a1b40a4b7e04125b46ab/compose/ui/ui/src/skikoTest/kotlin/androidx/compose/ui/platform/FlushCoroutineDispatcherTest.kt#L969-L1056) |
| --- | --- | --- | --- |
| First commit | Exception | 1 | Both failed |
| Second commit with unconditional rethrow restored | Exception | 1 | Both failed |
| Second commit | Normal return | 1 | Both passed |

The two reentrant tests ran separately without the latch hooks. One dispatches the same `Runnable` again. The other checks that a coroutine which already started can still finish normally.

### Run the dispatcher example

From the repository root, one command checks the fixed model and two deliberately broken versions (mutants).

```bash
python3 -I -B skills/state-model-checking/scripts/bfs_check.py examples/flush_dispatcher_rollback.py
```

The fixed model visits 48 states on Desktop and 38 on Web. Both pass. The first mutant restores the unconditional throw. The second tests a design idea. What if `0` meant the dispatcher was idle? On Web, [zero is the ID of the running thread](https://github.com/JetBrains/compose-multiplatform-core/blob/502c2f85a48f1523a705a1b40a4b7e04125b46ab/compose/ui/ui/src/webMain/kotlin/androidx/compose/ui/internal/Threading.web.kt#L19). The first commit used a boolean.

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

## Two failures that also occur on the base branch

These came up during a later review. The same tests failed on [the base revision](https://github.com/JetBrains/compose-multiplatform-core/commit/6296e8bcba1826954ce9c38076c8c540f9598dd6). Each model uses a proposed local fix as its base and the published behavior as its mutant.

### [iOS listener restart](frame_listener_restart.py) · [PR #3771](https://github.com/JetBrains/compose-multiplatform-core/pull/3771)

1. Start a listener and drive one [display-link tick](https://github.com/JetBrains/compose-multiplatform-core/blob/425e78eb68d09e6e842f85e632f92e16e63593e7/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/platform/FrameChoreographer.ios.kt#L376-L425).
2. Stop and restart it before the pending removal runs. [Adding the listener](https://github.com/JetBrains/compose-multiplatform-core/blob/425e78eb68d09e6e842f85e632f92e16e63593e7/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/platform/FrameChoreographer.ios.kt#L215-L225) cancels the removal and queues a second registration.
3. Drive one more tick. A counting listener got two calls. A separate test with [KeyboardInsetsManager](https://github.com/JetBrains/compose-multiplatform-core/blob/425e78eb68d09e6e842f85e632f92e16e63593e7/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/window/KeyboardInsetsManager.ios.kt#L66-L90) found two registrations for the same object.

The local fix applies pending removals before additions and deduplicates adds. Both tests passed on iOS Simulator. The test drives ticks directly and makes no claim about visible keyboard movement.

### [Web input checkpoint](web_input_checkpoint.py) · [PR #3766](https://github.com/JetBrains/compose-multiplatform-core/pull/3766)

1. Dispatch a synthetic [DOM input event](https://github.com/JetBrains/compose-multiplatform-core/blob/c7613f76b819a751d2c4ecc1104bbb5b647dee05/compose/ui/ui/src/webMain/kotlin/androidx/compose/ui/platform/DomInputStrategy.kt#L133-L155) for `a`.
2. From the synchronous edit callback, dispatch another `beforeinput` for `b`. [The processor](https://github.com/JetBrains/compose-multiplatform-core/blob/c7613f76b819a751d2c4ecc1104bbb5b647dee05/compose/ui/ui/src/webMain/kotlin/androidx/compose/ui/platform/NativeInputEventsProcessor.kt#L74-L127) schedules another frame. The first loop [uses the original indices](https://github.com/JetBrains/compose-multiplatform-core/blob/c7613f76b819a751d2c4ecc1104bbb5b647dee05/compose/ui/ui-util/src/commonMain/kotlin/androidx/compose/ui/util/ListUtils.kt#L33-L38) and clears the whole list on exit.
3. Check committed text over three frames. On Kotlin/JS and Wasm in Chrome, the second frame still had only `a`. Removing only the processed prefix yielded `a → ab → ab`.

The test uses a real DOM element and a test edit callback. It demonstrates synchronous reentry. Ordinary typing would need its own reproduction.

## One more design check

The [weak-key cache](weak_keys_cache_finalizer.py) covers delayed cleanup after a logically equal key has been reinserted, based on [PR #3773](https://github.com/JetBrains/compose-multiplatform-core/pull/3773). It checks what happens if the finalizer runs. It cannot guarantee that a browser will schedule one.

## Run all checks

From the repository root, this runs the strict models, the refresh replay and the test suite. The suite also checks the intentional failure in the first tutorial.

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
