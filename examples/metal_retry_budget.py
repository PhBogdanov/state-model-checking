"""Can a new scene update inherit a previous frame's exhausted retry budget?

Based on M12 in the Hybrid Metal review for Compose Multiplatform PR #3755.
The prototype allowed three retries. The PR revision c5d4d5867f93 allows
five. Both configurations use the PR's reset rule so the same mutation can
test whether increasing the limit alone would have helped.

One visible foreground view. A timer has requested another display pass
after nextDrawable returned nil. A fresh scene update can arrive between
the timer firing and that pass. For the new update the drawable is available
no later than the second attempt. An unchanged scene may keep failing.
"""
from dataclasses import dataclass, replace

from bfs_check import Mutant, Spec


@dataclass(frozen=True)
class State:
    limit: int
    phase: str = "FRESH"
    update: int = 1
    retries: int = 0
    second_update_failed_once: bool = False


def make_step(*, inherit_retries: bool = False, reset_every_draw: bool = False):
    def step(s: State):
        if s.phase == "RETRY" and s.update == 1:
            yield "scene:invalidate_v2", replace(s, update=2, phase="FRESH")

        if s.phase in ("FRESH", "RETRY"):
            # MetalRedrawer.onDraw distinguishes scene damage from a timer-only draw.
            reset = reset_every_draw or (s.phase == "FRESH" and not inherit_retries)
            yield "UI:display_layer", replace(s, phase="DRAW", retries=0 if reset else s.retries)
        elif s.phase == "DRAW":
            yield "RQ:drawable_available", replace(s, phase="PRESENTED")
            if not s.second_update_failed_once:
                yield "RQ:nil_drawable", replace(
                    s, phase="TIMER" if s.retries < s.limit else "EXHAUSTED",
                    second_update_failed_once=s.update == 2,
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
                "New update gave up after a single nil drawable"
                if s.update == 2 and s.phase == "EXHAUSTED"
                else s.phase in ("PRESENTED", "EXHAUSTED")
            ),
        },
        witnesses={
            "new_update_before_last_retry_draw": lambda s: (
                s.update == 2 and s.phase == "FRESH" and s.retries == s.limit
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
        "reset_on_every_retry", step=make_step(reset_every_draw=True),
        expect_kind=("LIVELOCK",), expect_check="non_progress_cycle",
    ),
]
