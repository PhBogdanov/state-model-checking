"""Fix verification. Can an old read refill a cache after invalidation?

Run in strict mode (expected exit code 0):
  python3 -I -B skills/state-model-checking/scripts/bfs_check.py \
    examples/tutorials/04_cache_stampede_invalidation.py

One reader takes a snapshot at the start of a miss. One writer commits v2
and invalidates the key atomically. A fresh read must still populate the cache.
The model checks what the next reader finds, not what the first reader returns.
"""
from dataclasses import dataclass, replace

from bfs_check import Mutant, Spec


@dataclass(frozen=True)
class State:
    db_version: int = 1
    cache_gen: int = 1
    cache_value: int | None = None
    reader_pc: str = "IDLE"
    captured_gen: int = 0
    fetched_version: int = 0
    writer_done: bool = False


def make_step(*, check_generation: bool = True, populate: bool = True):
    def step(s: State):
        if s.reader_pc == "IDLE":
            yield "reader:miss_start_db_fetch", replace(
                s,
                reader_pc="DB_FETCH",
                captured_gen=s.cache_gen,
                fetched_version=s.db_version,
            )
        elif s.reader_pc == "DB_FETCH":
            can_populate = populate and (not check_generation or s.captured_gen == s.cache_gen)
            next_cache = s.fetched_version if can_populate else s.cache_value
            yield "reader:finish_fetch", replace(s, cache_value=next_cache, reader_pc="DONE")

        if not s.writer_done:
            yield "writer:commit_v2_and_invalidate", replace(
                s,
                db_version=2,
                cache_value=None,
                cache_gen=s.cache_gen + 1,
                writer_done=True,
            )

    return step


def fresh_reads_fill_cache(s: State):
    if s.reader_pc != "DONE" or not s.writer_done:
        return "reader or writer never finished"
    if s.captured_gen == s.cache_gen and s.cache_value != s.fetched_version:
        return "a fresh read of v2 finished but the cache was not filled"


SPEC = Spec(
    name="read_through_cache_invalidation",
    init=State(),
    step=make_step(),
    invariants={
        "cache_never_holds_stale_db_version": lambda s: (
            "stale DB snapshot repopulated the cache after invalidation"
            if (s.cache_value is not None and s.cache_value < s.db_version) else None
        ),
    },
    quiescence={"fresh_reads_fill_cache": fresh_reads_fill_cache},
    witnesses={
        "invalidation_overlapped_db_fetch": lambda s: (
            s.reader_pc == "DB_FETCH" and s.captured_gen != s.cache_gen
        ),
        "read_after_invalidation": lambda s: s.writer_done and s.reader_pc == "IDLE",
    },
)

MUTANTS = [
    Mutant("populate_cache_without_generation_check",
           step=make_step(check_generation=False),
           expect_kind=("SAFETY",), expect_check="cache_never_holds_stale_db_version"),
    Mutant("skip_all_cache_fills", step=make_step(populate=False),
           expect_kind=("QUIESCENCE",), expect_check="fresh_reads_fill_cache"),
]
