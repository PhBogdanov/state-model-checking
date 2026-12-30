# Examples by question

| What can go wrong? | Start with a small example | See it in Compose Multiplatform |
| --- | --- | --- |
| A late reply overwrites a newer value | [Logout and refresh](tutorials/README.md#1-find-a-bug) · [Cache invalidation](tutorials/README.md#4-try-a-cache) | [Delayed cache cleanup](weak_keys_cache_finalizer.py) |
| A caller or resource is left waiting | [Shared refresh failure](tutorials/README.md#2-check-a-fix) | [Dispatcher rollback](flush_dispatcher_rollback.py) · [GPU completion](metal_redrawer_barrier.py) |
| Work stalls or retries never stop | [Outbox worker](tutorials/README.md#3-check-a-design) | [Frame retry budget](metal_retry_budget.py) |
| Two callbacks race on one thread | [Logout during a request](tutorials/replay_refresh.py) | [Web input](web_input_checkpoint.py) · [iOS subscriptions](frame_listener_restart.py) |

The [tutorials](tutorials/README.md) are invented examples. They run with Python alone. The following case studies use small models of real code.

## From a trace to a test

I used separate Python checkers while working on [the dispatcher](https://github.com/JetBrains/compose-multiplatform-core/pull/3753) and [Hybrid Metal](https://github.com/JetBrains/compose-multiplatform-core/pull/3755). The original checkers are in the verification kits attached to the PRs. These smaller models use the common engine extracted later. Each example isolates one question, so the state counts and trace lengths differ from the original reports.

## Who spent the new frame's retries?

The first prototype let a frame retry three times when Metal couldn't provide a drawable. Here's a condensed version of a 22-step failure from the original checker, scenario M12.

1. The first update gets three nil drawables. The last retry timer asks for another draw.
2. The scene changes before the display callback runs. That one callback handles both requests.
3. The second update gets its first nil drawable. The counter already says three. The renderer gives up. In an idle scene, nothing schedules the next draw.

The interesting part is step 2. A flag that says “we need a redraw” can describe either request. In the PR, [the scene](https://github.com/JetBrains/compose-multiplatform-core/blob/c5d4d5867f93ac3ce6860e22429367695a6d7387/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/scene/ComposeContainer.ios.kt#L337-L344) tells [the redrawer](https://github.com/JetBrains/compose-multiplatform-core/blob/c5d4d5867f93ac3ce6860e22429367695a6d7387/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/window/MetalRedrawer.ios.kt#L48-L59) whether it has fresh content. Only a fresh update or a synchronous draw resets the counter there.

[The retry model](metal_retry_budget.py) tests limits of three and five. Both catch the same two mistakes. Keeping the old count loses the new frame. Resetting it on every attempt makes an unchanged scene retry forever.

A local iOS Simulator test used the PR's `onDraw` and [retry controller](https://github.com/JetBrains/compose-multiplatform-core/blob/c5d4d5867f93ac3ce6860e22429367695a6d7387/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/window/HybridMetalRecovery.ios.kt#L285-L333). A test redrawer simulated nil drawables and fired each timer manually. After the fifth request, a fresh update got another retry and the unchanged scene stopped. Removing the fresh-update reset broke the first assertion. This tests scheduling without drawing on a GPU.

## What happens after a timeout?

The [teardown model](metal_redrawer_barrier.py) tracks a single command buffer. The UI waits for the render queue and then for GPU completion. Two orderings matter once the wait times out.

| Last completion | Who releases the context? |
| --- | --- |
| Before the UI takes the lock again | The UI sees zero inflight buffers and releases immediately. |
| After the UI has stored the deferred cleanup | The completion handler claims the cleanup once and posts it to the main queue. |

The [two decisions share a lock](https://github.com/JetBrains/compose-multiplatform-core/blob/c5d4d5867f93ac3ce6860e22429367695a6d7387/compose/ui/ui/src/iosMain/kotlin/androidx/compose/ui/window/HybridMetalRecovery.ios.kt#L160-L225). In a local Kotlin/Native test of that lifecycle class, counting doubles stood in for Metal resources. Reusing the pre-wait count left the context open in the first ordering. This was a deliberate mutation.

## Did the dispatcher report failure before the task ran?

[The dispatcher model](flush_dispatcher_rollback.py) shrinks the queue to one task. The first [PR commit](https://github.com/JetBrains/compose-multiplatform-core/commit/ee776eec4f70ff752431fc4cfbe8c47e346a5dff) already batched work. The [next commit](https://github.com/JetBrains/compose-multiplatform-core/commit/502c2f85a48f1523a705a1b40a4b7e04125b46ab) added rollback by sequence number.

For the two-thread replay, a rejecting host makes the launch fail. The catch block signals the flush thread and waits **before** acquiring the queue lock. After removing the task, the flush thread releases the queue lock, signals the catch block and waits **before** calling `task.run()`. The caller records the outcome of `dispatch()` and lets the task run. Both pauses are local test hooks.

| JVM code | Caller saw | Executions | Two reentrant tests from [the PR](https://github.com/JetBrains/compose-multiplatform-core/blob/502c2f85a48f1523a705a1b40a4b7e04125b46ab/compose/ui/ui/src/skikoTest/kotlin/androidx/compose/ui/platform/FlushCoroutineDispatcherTest.kt#L969-L1056) |
| --- | --- | --- | --- |
| First commit | Exception | 1 | Both failed |
| Second commit with unconditional rethrow restored | Exception | 1 | Both failed |
| Second commit | Normal return | 1 | Both passed |

The two reentrant tests ran separately without the latch hooks. The Web thread-ID example is a design check. [Zero is a valid ID](https://github.com/JetBrains/compose-multiplatform-core/blob/502c2f85a48f1523a705a1b40a4b7e04125b46ab/compose/ui/ui/src/webMain/kotlin/androidx/compose/ui/internal/Threading.web.kt#L19). The first commit used a boolean.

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
