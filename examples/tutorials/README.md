# Three ways to use the checker

These are small, self-contained teaching examples. The first two share one story. The queue and cache models are independent. Commands run from the repository root with Python 3.10+ and the standard library.

| If the question is… | Start here |
| --- | --- |
| Can a callback undo a later action? | [1. Find a bug](#1-find-a-bug) |
| Does the proposed fix work when a different user signs in? | [2. Check a fix](#2-check-a-fix) |
| Can an idle worker miss a message or retry forever? | [3. Check a design](#3-check-a-design) |
| Can invalidated data come back? | [4. Try a cache](#4-try-a-cache) |

## 1. Find a bug

The caller expects storage to stay empty after logout. [The model](01_bug_hunt_token_refresh.py) lets logout happen before, during or after a single successful refresh. Each `if` in `step` offers the checker one possible move.

```bash
python3 -I -B skills/state-model-checking/scripts/bfs_check.py --quick examples/tutorials/01_bug_hunt_token_refresh.py
```

**Expected exit 1.** The checker reports `SAFETY` on `no_token_while_logged_out`.

| Event | Signed in | Stored token |
| --- | --- | --- |
| Start refresh | Yes | Present |
| Log out | No | Empty |
| Save reply | No | **Present** |

This shows a stale write. Whether the old token would still be accepted by a server is outside the model.

## 2. Check a fix

A check for “signed in” handles the three steps above. Add one event before the reply arrives. The user starts a new session B. Now the same check allows A's reply to replace B's token.

```bash
python3 -I -B skills/state-model-checking/scripts/bfs_check.py examples/tutorials/02_fix_verify_token_refresh.py
python3 -I -B examples/tutorials/replay_refresh.py
```

**Expected exit 0 for both commands.** [The fixed model](02_fix_verify_token_refresh.py) remembers which session started the work. Checking it and writing the result are one indivisible step. If storage itself can suspend, that assumption needs revisiting. A and B label separate logins, even for the same account.

A second caller can share the in-flight request. If the refresh fails, that caller must also finish. On success, the model must reach a state where `A.old` has become `A.new` both with and without that second caller. Otherwise a fix that ignores every reply could look safe.

The checker also tries three deliberately broken versions of the transitions, called mutants.

| Change to the fix | First observable failure |
| --- | --- |
| Always save the reply | Logout cleared the token and the reply restored it. |
| Only check whether someone is signed in | A signed out, B signed in, A's reply replaced B's token. |
| Forget the waiting caller on a network error | Nothing can run and request 2 is still waiting. |

The [asyncio replay](replay_refresh.py) isolates the first two changes. A future holds the reply until the test releases it. Each row runs all three save rules. A normal refresh must also replace `A.old` with `A.new`, so discarding every response fails the control.

## 3. Check a design

A worker sees an empty queue. A producer posts a message. The worker goes to sleep. Who wakes it up?

```bash
python3 -I -B skills/state-model-checking/scripts/bfs_check.py examples/tutorials/03_design_verify_queue_worker.py
```

**Expected exit 0.** [This one-slot queue](03_design_verify_queue_worker.py) remembers a wakeup until the worker checks it. An empty queue can accept another message. A full queue with a sleeping worker cannot make another move. That distinction matters because the service should run indefinitely.

| Broken rule | Result |
| --- | --- |
| Sleep without checking the pending wakeup | `observe_empty → enqueue → park`. One message is stuck and the queue is full. |
| Keep the retry count unchanged on failure | `take_item → transient_fail_retry → take_item → …`. The worker runs forever without finishing the item. |

A normal message can be delivered on either attempt. A poison message always fails and goes to the dead-letter queue after its second failure. Both outcomes free the slot and count as progress. The model remembers which happened until the next enqueue. This lets the checker catch a worker that sends every message to the dead-letter queue.

Retrying counts as no progress. The cycle check assumes no fairness. The output lists `[UNCOVERED] attempts_bounded` because neither mutant pushes the counter outside its allowed range.

## 4. Try a cache

A product costs 10. A reader misses the cache and starts fetching that price. The writer changes it to 12 and clears the cache. Then the old read finishes. What will the **next** reader see?

```bash
python3 -I -B skills/state-model-checking/scripts/bfs_check.py examples/tutorials/04_cache_stampede_invalidation.py
```

**Expected exit 0.** The [model](04_cache_stampede_invalidation.py) uses v1 and v2 for those prices. It catches two broken fixes. Writing every result puts 10 back into the cache. Skipping every write also throws away a fresh read of 12.

This is one reader and one writer. The read takes a snapshot at the start. The write and invalidation are atomic here, as are the generation check and cache fill. The first caller may still receive 10. The property is about the cache left behind.

---

[Real examples from Compose Multiplatform](../README.md) · [Modeling guide](../../skills/state-model-checking/SKILL.md)
