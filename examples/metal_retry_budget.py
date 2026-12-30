"""Can a new scene update inherit a previous frame's exhausted retry budget?

Based on M12 in the Hybrid Metal review for Compose Multiplatform PR #3755.
The prototype allowed three retries. The PR revision c5d4d5867f93 allows
five. Both configurations use the PR's reset rule so the same mutation can
test whether increasing the limit alone would have helped.

One visible foreground view. A timer has requested another display pass
after nextDrawable returned nil. A fresh scene update can arrive between
the timer firing and that pass. For the new update, allow as many transient
failures as the configured retry limit. A drawable is then available on the
last permitted attempt. The original, unchanged scene may keep failing.
"""
from dataclasses import dataclass, replace

from bfs_check import Mutant, Spec


@dataclass(frozen=True)
class State:
    limit: int
    phase: str = "FRESH"
    update: int = 1
    retries: int = 0
    new_update_failures: int = 0


def make_step(
    *,
    inherit_retries: bool = False,
    reset_every_draw: bool = False,
    fresh_count: int = 0,
    allow_extra_retry: bool = False,
):
    def step(s: State):
        if s.phase in ("FRESH", "RETRY"):
            # MetalRedrawer.onDraw distinguishes scene damage from a timer-only draw.
            retries = s.retries
            if reset_every_draw:
                retries = 0
            elif s.phase == "FRESH" and s.update == 2 and not inherit_retries:
                retries = fresh_count
            yield "UI:display_layer", replace(s, phase="DRAW", retries=retries)
            if s.phase == "RETRY" and s.update == 1:
                yield "scene:invalidate_v2", replace(s, update=2, phase="FRESH")
        elif s.phase == "DRAW":
            yield "RQ:drawable_available", replace(s, phase="PRESENTED")
            # Metal's failures are independent of the renderer's (possibly wrong) counter.
            if s.update == 1 or s.new_update_failures < s.limit:
                retry = s.retries <= s.limit if allow_extra_retry else s.retries < s.limit
                yield "RQ:nil_drawable", replace(
                    s, phase="TIMER" if retry else "EXHAUSTED",
                    new_update_failures=s.new_update_failures + (1 if s.update == 2 else 0),
                )
        elif s.phase == "TIMER":
            yield "timer:request_display", replace(s, phase="RETRY", retries=s.retries + 1)

    return step


def build_spec(limit: int) -> Spec[State]:
    return Spec(
        name=f"metal_retry_budget_{limit}",
        init=State(limit),
        step=make_step(),
        invariants={
            "retry_limit": lambda s: s.retries <= s.limit,
        },
        quiescence={
            "fresh_update_presented": lambda s: (
                f"New update gave up after {s.new_update_failures} of {s.limit + 1} allowed attempts"
                if s.update == 2 and s.phase == "EXHAUSTED"
                else s.phase in ("PRESENTED", "EXHAUSTED")
            ),
        },
        witnesses={
            "new_update_before_last_retry_draw": lambda s: (
                s.update == 2 and s.phase == "FRESH" and s.retries == s.limit
            ),
            "new_update_uses_last_retry": lambda s: (
                s.update == 2 and s.phase == "PRESENTED" and s.new_update_failures == s.limit
            ),
            "unchanged_scene_can_give_up": lambda s: s.update == 1 and s.phase == "EXHAUSTED",
        },
    )


SPECS = [build_spec(3), build_spec(5)]
MUTANTS = [
    Mutant(
        "inherit_old_retry_count", step=make_step(inherit_retries=True),
        expect_kind=("QUIESCENCE",), expect_check="fresh_update_presented",
    ),
    Mutant(
        "start_one_retry_short", step=make_step(fresh_count=1),
        expect_kind=("QUIESCENCE",), expect_check="fresh_update_presented",
    ),
    Mutant(
        "retry_past_limit", step=make_step(allow_extra_retry=True),
        expect_kind=("SAFETY",), expect_check="retry_limit",
    ),
    Mutant(
        "reset_on_every_retry", step=make_step(reset_every_draw=True),
        expect_kind=("LIVELOCK",), expect_check="non_progress_cycle",
    ),
]
