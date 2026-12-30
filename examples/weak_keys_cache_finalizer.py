"""Web WeakKeysCache delayed FinalizationRegistry race model (JetBrains CMP).

Upstream reference (JetBrains/compose-multiplatform-core, PR #3773 / CMP-11319):
  - PR revision: 0de1e2e216b3014ffdf2d2fbef825a304cdc75a3 (`Cache.web.kt`).
  - Design check for delayed cleanup while refactoring `WeakKeysCache`.

On JS/Wasm, `WeakRef.deref()` can already return `undefined` after GC while the
corresponding `FinalizationRegistry` cleanup callback is still queued as a later
macrotask. If `getOrPut` inserts a fresh `WeakKey` entry into the map for an equal
key before the delayed cleanup runs, the finalizer must remove only the exact dead
`WeakKey` wrapper instance (`tok`) rather than evicting by plain key or hash slot.

Model assumptions:
  - Abstracts a single map slot across at most 2 insertions (`puts_done < 2`) and
    1 GC collection (`gcs_done < 1`) on the single-threaded JS/Wasm event loop.
  - `tok` models the unique `WeakKey` wrapper identity registered as the
    `FinalizationRegistry` held value (`WeakKey.equals` returns `False` once its
    `WeakRef` is cleared unless `this === other`); the mutant models a cleanup
    callback that deletes the current slot entry without matching wrapper identity.
"""
from dataclasses import dataclass, replace
from bfs_check import Mutant, Spec


@dataclass(frozen=True)
class State:
    slot_token: int | None = None
    slot_alive: bool = False
    pending_finalizers: tuple[int, ...] = ()
    next_token: int = 1
    puts_done: int = 0
    gcs_done: int = 0
    live_entry_evicted: bool = False


def make_step(*, check_token_in_finalizer: bool = True):
    def step(s: State):
        if s.puts_done < 2 and (s.slot_token is None or not s.slot_alive):
            tok = s.next_token
            yield f"APP:put_slot(tok={tok})", replace(
                s,
                slot_token=tok,
                slot_alive=True,
                next_token=tok + 1,
                puts_done=s.puts_done + 1,
            )

        if s.slot_token is not None and s.slot_alive and s.gcs_done < 1:
            yield f"GC:collect_key(tok={s.slot_token})", replace(
                s,
                slot_alive=False,
                pending_finalizers=s.pending_finalizers + (s.slot_token,),
                gcs_done=s.gcs_done + 1,
            )

        if s.pending_finalizers:
            fin_tok = s.pending_finalizers[0]
            rest = s.pending_finalizers[1:]
            should_delete = (
                (s.slot_token == fin_tok)
                if check_token_in_finalizer
                else (s.slot_token is not None)
            )
            if should_delete:
                evicted_live = s.slot_alive
                yield f"FIN:evict(tok={fin_tok})", replace(
                    s,
                    slot_token=None,
                    slot_alive=False,
                    pending_finalizers=rest,
                    live_entry_evicted=s.live_entry_evicted or evicted_live,
                )
            else:
                yield f"FIN:ignore_stale(tok={fin_tok})", replace(
                    s, pending_finalizers=rest
                )

    return step


SPEC = Spec(
    name="weak_keys_cache_finalizer",
    init=State(),
    step=make_step(),
    invariants={
        "never_evict_live_entry": lambda s: not s.live_entry_evicted,
    },
    quiescence={
        "finalizers_drained_and_second_entry_retained": lambda s: (
            not s.pending_finalizers
            and s.puts_done == 2
            and s.slot_alive
            and s.slot_token == 2
        ),
    },
    witnesses={
        "overwrite_before_delayed_finalizer": lambda s: (
            s.slot_alive and s.slot_token == 2 and s.pending_finalizers == (1,)
        ),
    },
)

MUTANTS = [
    Mutant(
        name="evict_slot_without_matching_token",
        step=make_step(check_token_in_finalizer=False),
        expect_kind=("SAFETY",),
        expect_check="never_evict_live_entry",
    ),
]
