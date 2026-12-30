#!/usr/bin/env python3
"""Exhaustive BFS state-space model checker with livelock, witness, and mutation gates."""
from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass, replace
import importlib.util
from pathlib import Path
import sys
import time
from typing import Any, Generic, Literal, TypeVar

S = TypeVar("S")
ResultKind = Literal["PASS", "SAFETY", "QUIESCENCE", "LIVELOCK", "UNREACHED_WITNESS", "STATE_LIMIT"]
TerminalPolicy = Literal["required", "optional", "forbidden"]
ErrorSource = Literal["none", "check", "step_exception", "engine"]
VALID_MUTANT_KINDS: tuple[str, ...] = ("SAFETY", "QUIESCENCE", "LIVELOCK")
VALID_TERMINAL_POLICIES: tuple[str, ...] = ("required", "optional", "forbidden")
# Engine failures that can legitimately satisfy a strict mutant's expect_check.
_ENGINE_CHECKS = frozenset({"non_progress_cycle", "no_terminal_states", "unexpected_terminal_state"})
CheckOutcome = bool | str | None
CheckFn = Callable[[S], CheckOutcome]

_ROOT = object()


def _state_fields(state: Any) -> dict[str, Any] | None:
    if is_dataclass(state) and not isinstance(state, type):
        return {f.name: getattr(state, f.name) for f in fields(state)}
    if isinstance(state, tuple) and hasattr(state, "_asdict"):
        return dict(state._asdict())
    return None


def _format_trace_state(
    state: S,
    prev_state: Any,
    custom_fmt: Callable[[S], str] | None,
) -> str:
    if custom_fmt is not None:
        return custom_fmt(state)
    cur = _state_fields(state)
    if prev_state is _ROOT or type(state) is not type(prev_state):
        if cur is not None:
            return f"{type(state).__name__}(" + ", ".join(f"{k}={v!r}" for k, v in cur.items()) + ")"
        return repr(state)
    prev = _state_fields(prev_state) if cur is not None else None
    if cur is None or prev is None:
        return repr(state)
    changed = [
        f"{k}={v!r}"
        for k, v in cur.items()
        if prev[k] != v or type(prev[k]) is not type(v)
    ]
    return "{" + ", ".join(changed) + "}" if changed else "{unchanged}"


@dataclass(frozen=True)
class Spec(Generic[S]):
    init: S
    step: Callable[[S], Iterable[tuple[str, S]]]
    invariants: Mapping[str, CheckFn[S]] = field(default_factory=dict)
    quiescence: Mapping[str, CheckFn[S]] = field(default_factory=dict)
    witnesses: Mapping[str, Callable[[S], bool]] = field(default_factory=dict)
    max_states: int = 200_000
    max_transitions_per_state: int = 10_000
    terminal_policy: TerminalPolicy = "required"
    check_livelock: bool = True
    is_progress: Callable[[S, str, S], bool] | None = None
    state_formatter: Callable[[S], str] | None = None
    name: str = "model"


@dataclass(frozen=True)
class CheckResult(Generic[S]):
    name: str
    ok: bool
    kind: ResultKind
    failed_check: str | None
    message: str
    states: int
    transitions: int
    terminal_states: int
    max_depth: int
    elapsed_sec: float
    trace: tuple[tuple[str, S], ...] = ()
    cycle_start: int | None = None
    unreached_witnesses: tuple[str, ...] = ()
    actions_seen: tuple[str, ...] = ()
    witness_depths: Mapping[str, int] = field(default_factory=dict)
    error_source: ErrorSource = "none"
    _state_formatter: Callable[[S], str] | None = field(default=None, repr=False, compare=False)

    def format(self, show_states: bool = True) -> str:
        stats = (
            f"{self.states} states, {self.transitions} transitions, "
            f"actions={len(self.actions_seen)}, {self.terminal_states} terminal, "
            f"max_depth={self.max_depth} ({self.elapsed_sec:.3f}s)"
        )
        if self.ok:
            return f"[PASS] {self.name}: {stats}"
        lines = [
            f"[FAIL:{self.kind}] {self.name} ({self.failed_check}): {self.message}",
            f"  explored: {stats}",
        ]
        if self.trace:
            steps = len(self.trace) - 1
            if self.cycle_start is not None:
                cycle_len = steps - self.cycle_start
                lines.append(f"  lasso counterexample ({self.cycle_start} stem + {cycle_len} cycle steps):")
            elif self.kind in ("SAFETY", "QUIESCENCE"):
                lines.append(f"  shortest counterexample ({steps} steps):")
            else:
                lines.append(f"  counterexample trace ({steps} steps):")
            last_idx = len(self.trace) - 1
            prev_st: Any = _ROOT
            for idx, (act, st) in enumerate(self.trace):
                if show_states:
                    rendered = _format_trace_state(st, prev_st, self._state_formatter)
                    body = f"{act} -> {rendered}"
                else:
                    body = act
                prev_st = st
                marker = ""
                if self.cycle_start is not None:
                    if idx == self.cycle_start:
                        marker = "  <-- cycle_start"
                    elif idx == last_idx:
                        marker = f"  <-- repeats [{self.cycle_start}]"
                lines.append(f"    [{idx}] {body}{marker}")
        return "\n".join(lines)


@dataclass(frozen=True)
class Mutant(Generic[S]):
    name: str
    step: Callable[[S], Iterable[tuple[str, S]]]
    expect_check: str | None = None
    expect_kind: tuple[str, ...] = ("SAFETY", "QUIESCENCE", "LIVELOCK")
    target: str | None = None


@dataclass(frozen=True)
class MutationResult(Generic[S]):
    ok: bool
    base_result: CheckResult[S]
    mutant_results: dict[str, CheckResult[S]]
    failures: tuple[str, ...]
    base_results: tuple[CheckResult[S], ...] = ()
    uncovered_checks: tuple[str, ...] = ()
    weak_notes: tuple[str, ...] = ()

    def format(self, show_states: bool = True) -> str:
        bases = self.base_results or (self.base_result,)
        lines = [b.format(show_states=show_states and not b.ok) for b in bases]
        caught = 0
        for name, res in self.mutant_results.items():
            steps = max(0, len(res.trace) - 1)
            if any(f.startswith(f"mutant {name!r} ") for f in self.failures):
                lines.append(f"  [MISSED] {name} -> {res.kind} ({res.failed_check}): {res.message}")
            else:
                caught += 1
                lines.append(f"  [CAUGHT] {name} -> {res.kind} ({res.failed_check}) in {steps} steps: {res.message}")
        if self.uncovered_checks:
            lines.append(f"  [UNCOVERED] checks: {', '.join(self.uncovered_checks)}")
        for note in self.weak_notes:
            lines.append(f"  [WEAK] {note}")
        total = len(self.mutant_results)
        if self.ok:
            lines.append(f"[MUTATIONS PASS] {caught}/{total} mutants caught")
        else:
            lines.append(f"[MUTATIONS FAIL] {len(self.failures)} issue(s): {'; '.join(self.failures)}")
        return "\n".join(lines)


def _run_check(fn: CheckFn[S], state: S) -> str | None:
    try:
        outcome = fn(state)
    except AssertionError as err:
        return str(err) or "assertion failed"
    if outcome is None or outcome is True:
        return None
    if outcome is False:
        return "check returned False"
    if isinstance(outcome, str):
        return outcome if outcome else None
    raise TypeError(f"Check must return bool, str, or None; got {type(outcome).__name__}")


def _reconstruct_trace(
    parent: Mapping[S, tuple[Any, str, int]],
    target: S,
) -> tuple[tuple[str, S], ...]:
    out: list[tuple[str, S]] = []
    cur: Any = target
    while cur is not _ROOT:
        prev, act, _ = parent[cur]
        out.append((act, cur))
        cur = prev
    out.reverse()
    return tuple(out)


def _shortest_cycle_in_scc(
    entry: S,
    comp_set: set[S],
    np_adj: Mapping[S, Sequence[tuple[str, S]]],
) -> tuple[tuple[str, S], ...]:
    queue: deque[S] = deque()
    back: dict[S, tuple[S, str]] = {}
    for act, nxt in np_adj.get(entry, ()):
        if nxt not in comp_set:
            continue
        if nxt == entry:
            return ((act, entry),)
        if nxt not in back:
            back[nxt] = (entry, act)
            queue.append(nxt)
    while queue:
        u = queue.popleft()
        for act, nxt in np_adj.get(u, ()):
            if nxt not in comp_set:
                continue
            if nxt == entry:
                steps: list[tuple[str, S]] = [(act, entry)]
                cur = u
                while cur != entry:
                    prev, prev_act = back[cur]
                    steps.append((prev_act, cur))
                    cur = prev
                steps.reverse()
                return tuple(steps)
            if nxt not in back:
                back[nxt] = (u, act)
                queue.append(nxt)
    raise AssertionError("Cyclic SCC must contain a cycle through entry")


def _find_livelock_lasso(
    parent: Mapping[S, tuple[Any, str, int]],
    np_adj: Mapping[S, Sequence[tuple[str, S]]],
) -> tuple[tuple[tuple[str, S], ...], int] | None:
    index_counter = 0
    index: dict[S, int] = {}
    lowlink: dict[S, int] = {}
    on_stack: set[S] = set()
    tarjan_stack: list[S] = []
    call_stack: list[tuple[S, int]] = []
    best: tuple[tuple[int, int], S, tuple[tuple[str, S], ...], int] | None = None

    for start in parent:
        if start in index or start not in np_adj:
            continue
        index[start] = lowlink[start] = index_counter
        index_counter += 1
        tarjan_stack.append(start)
        on_stack.add(start)
        call_stack.append((start, 0))

        while call_stack:
            u, edge_idx = call_stack[-1]
            edges = np_adj.get(u, ())
            if edge_idx < len(edges):
                call_stack[-1] = (u, edge_idx + 1)
                _, w = edges[edge_idx]
                if w not in index:
                    index[w] = lowlink[w] = index_counter
                    index_counter += 1
                    tarjan_stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack and index[w] < lowlink[u]:
                    lowlink[u] = index[w]
            else:
                call_stack.pop()
                if call_stack:
                    up = call_stack[-1][0]
                    if lowlink[u] < lowlink[up]:
                        lowlink[up] = lowlink[u]
                if lowlink[u] == index[u]:
                    comp: list[S] = []
                    while True:
                        w = tarjan_stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == u:
                            break
                    if len(comp) > 1 or any(nxt == u for _, nxt in edges):
                        entry = min(comp, key=lambda s: parent[s][2])
                        stem_len = parent[entry][2]
                        if best is not None and (stem_len + 1, 1) >= best[0]:
                            continue
                        cycle = _shortest_cycle_in_scc(entry, set(comp), np_adj)
                        rank = (stem_len + len(cycle), len(cycle))
                        if best is None or rank < best[0]:
                            best = (rank, entry, cycle, stem_len)

    if best is None:
        return None
    _, best_entry, best_cycle, best_stem_len = best
    stem = _reconstruct_trace(parent, best_entry)
    return (stem + best_cycle, best_stem_len)


def bfs_check(spec: Spec[S] | None = None, **kwargs: Any) -> CheckResult[S]:
    if spec is None:
        spec = Spec(**kwargs)
    elif kwargs:
        spec = replace(spec, **kwargs)
    if not callable(spec.step):
        raise TypeError(f"Spec.step must be callable; got {type(spec.step).__name__}")
    if spec.max_states < 1:
        raise ValueError(f"max_states must be >= 1; got {spec.max_states}")
    if spec.max_transitions_per_state < 1:
        raise ValueError(f"max_transitions_per_state must be >= 1; got {spec.max_transitions_per_state}")
    if spec.terminal_policy not in VALID_TERMINAL_POLICIES:
        raise ValueError(f"terminal_policy must be one of {VALID_TERMINAL_POLICIES}; got {spec.terminal_policy!r}")
    if spec.terminal_policy == "forbidden" and spec.quiescence:
        raise ValueError(
            "quiescence checks cannot be combined with terminal_policy='forbidden' "
            "(check idle conditions in invariants instead)"
        )
    dup_checks = set(spec.invariants) & set(spec.quiescence)
    if dup_checks:
        raise ValueError(
            f"Check names must be distinct across invariants and quiescence; duplicate(s): {sorted(dup_checks)}"
        )
    reserved = _ENGINE_CHECKS.intersection(spec.invariants.keys() | spec.quiescence.keys())
    if reserved:
        raise ValueError(f"Check names reserved for the engine: {sorted(reserved)}")

    started = time.perf_counter()
    try:
        parent: dict[S, tuple[Any, str, int]] = {spec.init: (_ROOT, "INIT", 0)}
    except TypeError as err:
        raise TypeError(f"Initial state is unhashable (use tuple/frozenset): {err}") from err

    queue: deque[S] = deque([spec.init])
    np_adj: dict[S, list[tuple[str, S]]] = {}
    unreached = set(spec.witnesses)
    witness_depths: dict[str, int] = {}
    seen_actions: dict[str, None] = {}
    transitions = 0
    terminal_states = 0
    max_depth = 0

    def result(
        ok: bool,
        kind: ResultKind,
        failed_check: str | None,
        message: str,
        trace: tuple[tuple[str, S], ...] = (),
        cycle_start: int | None = None,
        unreached_witnesses: tuple[str, ...] = (),
        depth_override: int | None = None,
        error_source: ErrorSource = "none",
    ) -> CheckResult[S]:
        return CheckResult(
            name=spec.name,
            ok=ok,
            kind=kind,
            failed_check=failed_check,
            message=message,
            states=len(parent),
            transitions=transitions,
            terminal_states=terminal_states,
            max_depth=max_depth if depth_override is None else depth_override,
            elapsed_sec=time.perf_counter() - started,
            trace=trace,
            cycle_start=cycle_start,
            unreached_witnesses=unreached_witnesses,
            actions_seen=tuple(seen_actions),
            witness_depths=dict(witness_depths),
            error_source=error_source,
            _state_formatter=spec.state_formatter,
        )

    while queue:
        state = queue.popleft()
        _, _, depth = parent[state]
        if depth > max_depth:
            max_depth = depth

        if unreached:
            for w_name in list(unreached):
                matched = spec.witnesses[w_name](state)
                if not isinstance(matched, bool):
                    raise TypeError(f"Witness {w_name!r} must return bool; got {type(matched).__name__}")
                if matched:
                    unreached.remove(w_name)
                    witness_depths[w_name] = depth

        for inv_name, inv_fn in spec.invariants.items():
            err = _run_check(inv_fn, state)
            if err is not None:
                return result(
                    False,
                    "SAFETY",
                    inv_name,
                    err,
                    trace=_reconstruct_trace(parent, state),
                    error_source="check",
                )

        seen_np: set[S] | None = set() if spec.check_livelock else None
        np_edges: list[tuple[str, S]] | None = [] if spec.check_livelock else None
        step_count = 0

        try:
            step_iter = iter(spec.step(state))
            while True:
                try:
                    item = next(step_iter)
                except StopIteration:
                    break
                if not (isinstance(item, tuple) and len(item) == 2):
                    raise TypeError(f"step() must yield (action_label, next_state) pairs; got {item!r}")
                act, nxt = item
                if not isinstance(act, str):
                    raise TypeError(f"Action label must be str; got {type(act).__name__}")
                step_count += 1
                transitions += 1
                if step_count > spec.max_transitions_per_state:
                    exceed_trace = _reconstruct_trace(parent, state) + ((act, nxt),)
                    return result(
                        False,
                        "STATE_LIMIT",
                        "max_transitions_per_state",
                        f"State exceeded max_transitions_per_state={spec.max_transitions_per_state} on action {act!r}",
                        trace=exceed_trace,
                        depth_override=max(max_depth, depth + 1),
                        error_source="engine",
                    )
                seen_actions.setdefault(act, None)
                try:
                    already_seen = nxt in parent
                except TypeError as err:
                    raise TypeError(f"State from action {act!r} is unhashable (use tuple/frozenset): {err}") from err
                if seen_np is not None and np_edges is not None:
                    if spec.is_progress is not None:
                        prog = spec.is_progress(state, act, nxt)
                        if not isinstance(prog, bool):
                            raise TypeError(f"is_progress must return bool; got {type(prog).__name__}")
                    else:
                        prog = False
                    if not prog and nxt not in seen_np:
                        seen_np.add(nxt)
                        np_edges.append((act, nxt))
                if not already_seen:
                    if len(parent) >= spec.max_states:
                        exceed_trace = _reconstruct_trace(parent, state) + ((act, nxt),)
                        return result(
                            False,
                            "STATE_LIMIT",
                            "max_states",
                            f"State space exceeded max_states={spec.max_states} on action {act!r}",
                            trace=exceed_trace,
                            depth_override=max(max_depth, depth + 1),
                            error_source="engine",
                        )
                    parent[nxt] = (state, act, depth + 1)
                    queue.append(nxt)
        except AssertionError as err:
            msg = str(err) or "assertion failed in step()"
            return result(
                False,
                "SAFETY",
                "step_assert",
                msg,
                trace=_reconstruct_trace(parent, state),
                error_source="step_exception",
            )

        if step_count == 0:
            terminal_states += 1
            if spec.terminal_policy == "forbidden":
                return result(
                    False,
                    "QUIESCENCE",
                    "unexpected_terminal_state",
                    "Reached terminal state with 0 outgoing transitions under terminal_policy='forbidden'",
                    trace=_reconstruct_trace(parent, state),
                    error_source="engine",
                )
            for q_name, q_fn in spec.quiescence.items():
                err = _run_check(q_fn, state)
                if err is not None:
                    return result(
                        False,
                        "QUIESCENCE",
                        q_name,
                        err,
                        trace=_reconstruct_trace(parent, state),
                        error_source="check",
                    )
            continue

        if np_edges:
            np_adj[state] = np_edges

    if spec.check_livelock and np_adj:
        found = _find_livelock_lasso(parent, np_adj)
        if found is not None:
            lasso, cycle_start = found
            cycle_acts = " -> ".join(act for act, _ in lasso[cycle_start + 1 :])
            cycle_len = len(lasso) - 1 - cycle_start
            return result(
                False,
                "LIVELOCK",
                "non_progress_cycle",
                f"Non-progress cycle ({cycle_len} steps): {cycle_acts}",
                trace=lasso,
                cycle_start=cycle_start,
                error_source="engine",
            )

    if spec.terminal_policy == "required" and terminal_states == 0:
        return result(
            False,
            "LIVELOCK",
            "no_terminal_states",
            "Reached 0 terminal states under terminal_policy='required' "
            "(set terminal_policy='forbidden' or 'optional' for perpetual models)",
            trace=(),
            error_source="engine",
        )

    if unreached:
        missing = tuple(w for w in spec.witnesses if w in unreached)
        return result(
            False,
            "UNREACHED_WITNESS",
            missing[0],
            f"Unreached witnesses: {', '.join(missing)}",
            unreached_witnesses=missing,
            error_source="engine",
        )

    return result(True, "PASS", None, "OK", error_source="none")


def _normalize_bases(
    base: Spec[S] | Sequence[Spec[S]] | Mapping[str, Spec[S]],
) -> tuple[tuple[Spec[S], ...], dict[str, Spec[S]]]:
    alias_map: dict[str, Spec[S]] = {}
    if isinstance(base, Spec):
        return (base,), {base.name: base}
    if isinstance(base, Mapping):
        resolved: list[Spec[S]] = []
        alias_owner: dict[str, int] = {}
        for idx, (k, sp) in enumerate(base.items()):
            if not isinstance(sp, Spec):
                raise TypeError(f"SPECS[{k!r}] must be a Spec; got {type(sp).__name__}")
            key_str = str(k)
            named = replace(sp, name=key_str) if sp.name == "model" else sp
            entry_aliases = (key_str,) if named.name == key_str else (key_str, named.name)
            for alias in entry_aliases:
                prev_idx = alias_owner.get(alias)
                if prev_idx is not None and prev_idx != idx:
                    raise ValueError(f"Ambiguous spec identifier {alias!r} shared across multiple SPECS entries")
                alias_owner[alias] = idx
                alias_map[alias] = named
            resolved.append(named)
        if not resolved:
            raise ValueError("base specs cannot be empty")
        return tuple(resolved), alias_map
    if isinstance(base, (str, bytes)):
        raise TypeError("base must be a Spec, Sequence[Spec], or Mapping[str, Spec]")
    items = tuple(base)
    if not items:
        raise ValueError("base specs cannot be empty")
    seen: set[str] = set()
    for sp in items:
        if not isinstance(sp, Spec):
            raise TypeError(f"Each item in base specs must be a Spec; got {type(sp).__name__}")
        if len(items) > 1 and sp.name in seen:
            raise ValueError(f"Duplicate base spec name in SPECS: {sp.name!r} (give each topology a unique name)")
        seen.add(sp.name)
        alias_map[sp.name] = sp
    return items, alias_map


def _normalize_mutants(
    mutants: Sequence[Mutant[S]] | Mapping[str, Callable[[S], Iterable[tuple[str, S]]] | Mutant[S]],
) -> list[Mutant[S]]:
    if isinstance(mutants, Mapping):
        raw = [
            v if isinstance(v, Mutant) else Mutant(name=str(k), step=v)
            for k, v in mutants.items()
        ]
    elif isinstance(mutants, (str, bytes)):
        raise TypeError("mutants must be a Sequence[Mutant] or Mapping[str, step_fn]")
    else:
        raw = list(mutants)

    seen_names: set[str] = set()
    for m in raw:
        if not isinstance(m, Mutant):
            raise TypeError(
                f"Each mutant must be a Mutant(name, step=..., expect_check=...); got {type(m).__name__}"
            )
        if isinstance(m.step, Spec) or not callable(m.step):
            raise TypeError(
                f"Mutant {m.name!r} step must be a step(state) callable, not {type(m.step).__name__}"
            )
        if m.name in seen_names:
            raise ValueError(f"Duplicate mutant name: {m.name!r}")
        seen_names.add(m.name)
    return raw


def check_mutations(
    base: Spec[S] | Sequence[Spec[S]] | Mapping[str, Spec[S]],
    mutants: Sequence[Mutant[S]] | Mapping[str, Callable[[S], Iterable[tuple[str, S]]] | Mutant[S]],
    *,
    strict: bool = True,
) -> MutationResult[S]:
    bases, alias_map = _normalize_bases(base)
    mutant_list = _normalize_mutants(mutants)
    multi_base = len(bases) > 1

    base_results = tuple(bfs_check(b) for b in bases)
    base_res_map = {b.name: r for b, r in zip(bases, base_results)}
    failures: list[str] = []

    for b, b_res in zip(bases, base_results):
        if not b_res.ok:
            failures.append(
                f"base model {b.name!r} failed with {b_res.kind} ({b_res.failed_check}): {b_res.message}"
            )
        elif strict:
            if not b.check_livelock:
                failures.append(
                    f"base model {b.name!r} has check_livelock=False (forbidden in strict mode)"
                )
            if not b.witnesses:
                failures.append(
                    f"base model {b.name!r} has no witnesses defined (add at least one reachability witness)"
                )
            if (b.terminal_policy == "required" or b_res.terminal_states > 0) and not b.quiescence:
                failures.append(
                    f"base model {b.name!r} reached {b_res.terminal_states} terminal state(s) with empty quiescence "
                    "(deadlocks/hangs would pass silently)"
                )
            for w_name, w_depth in b_res.witness_depths.items():
                if w_depth == 0:
                    failures.append(
                        f"vacuous witness {w_name!r} in {b.name!r} is already true at INIT (depth 0)"
                    )

    if not mutant_list:
        failures.append("no mutants provided")

    mutant_results: dict[str, CheckResult[S]] = {}
    caught_pairs: set[tuple[str, str]] = set()

    for m in mutant_list:
        raw_allowed = (m.expect_kind,) if isinstance(m.expect_kind, str) else tuple(m.expect_kind)
        allowed = tuple(k for k in raw_allowed if k in VALID_MUTANT_KINDS) if strict else raw_allowed

        if m.target is not None:
            target_spec = alias_map.get(m.target)
            if target_spec is None:
                failures.append(
                    f"mutant {m.name!r} target {m.target!r} not found in base specs {[b.name for b in bases]}"
                )
                continue
            target_bases: tuple[Spec[S], ...] = (target_spec,)
        else:
            target_bases = bases

        bad_config = False
        if strict and (not isinstance(m.expect_check, str) or not m.expect_check.strip()):
            failures.append(f"mutant {m.name!r} must specify a non-empty expect_check in strict mode")
            bad_config = True
        elif strict and (not raw_allowed or any(k not in VALID_MUTANT_KINDS for k in raw_allowed)):
            failures.append(
                f"mutant {m.name!r} expect_kind {raw_allowed} must be a non-empty subset of {VALID_MUTANT_KINDS}"
            )
            bad_config = True

        chosen_result: CheckResult[S] | None = None
        for tb in target_bases:
            b_res = base_res_map[tb.name]
            run_name = f"{m.name}@{tb.name}" if (multi_base and len(target_bases) > 1) else m.name
            res = bfs_check(replace(tb, step=m.step, name=run_name))
            if chosen_result is None:
                chosen_result = res
            if bad_config:
                continue

            suffix = f" on {tb.name!r}" if multi_base else ""
            is_valid_no_term_catch = (
                res.kind == "LIVELOCK"
                and res.failed_check == "no_terminal_states"
                and b_res.terminal_states > 0
            )
            if res.ok:
                chosen_result = res
                failures.append(f"mutant {m.name!r} survived{suffix} (PASS across {res.states} states)")
            elif res.kind not in allowed:
                chosen_result = res
                failures.append(
                    f"mutant {m.name!r} failed{suffix} with {res.kind} ({res.failed_check}), expected kind in {allowed}"
                )
            elif strict and (
                res.error_source == "step_exception"
                or (len(res.trace) <= 1 and not is_valid_no_term_catch)
            ):
                chosen_result = res
                failures.append(
                    f"mutant {m.name!r} caught vacuously{suffix} "
                    f"({res.kind} on {res.failed_check!r} in {max(0, len(res.trace) - 1)} steps)"
                )
            elif m.expect_check is not None and res.failed_check != m.expect_check:
                chosen_result = res
                failures.append(
                    f"mutant {m.name!r} failed{suffix} check {res.failed_check!r} ({res.kind}), "
                    f"expected {m.expect_check!r}"
                )
            elif res.error_source == "check" and res.failed_check is not None:
                caught_pairs.add((tb.name, res.failed_check))

        if chosen_result is not None:
            mutant_results[m.name] = chosen_result

    if multi_base:
        uncovered = tuple(
            f"{b.name}.{c}"
            for b in bases
            for c in (*b.invariants.keys(), *b.quiescence.keys())
            if (b.name, c) not in caught_pairs
        )
    else:
        b0 = bases[0]
        all_checks = list(dict.fromkeys((*b0.invariants.keys(), *b0.quiescence.keys())))
        uncovered = tuple(c for c in all_checks if (b0.name, c) not in caught_pairs)

    no_livelock = [b.name for b in bases if not b.check_livelock]
    weak_notes = (f"check_livelock=False on {', '.join(no_livelock)}",) if no_livelock else ()

    primary_base = next((r for r in base_results if not r.ok), base_results[0])
    return MutationResult(
        ok=not failures,
        base_result=primary_base,
        mutant_results=mutant_results,
        failures=tuple(failures),
        base_results=base_results,
        uncovered_checks=uncovered,
        weak_notes=weak_notes,
    )


def _run_cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", help="Path to a declarative Python model file defining SPEC or SPECS (+ MUTANTS)")
    parser.add_argument("--hide-states", action="store_true", help="Omit formatted states from counterexample traces")
    parser.add_argument("--quick", action="store_true", help="Allow exploratory runs without MUTANTS")
    args = parser.parse_args(argv)

    model_path = Path(args.model).resolve()
    if not model_path.is_file():
        print(f"Model file not found: {args.model}", file=sys.stderr)
        return 2
    try:
        return _run_model(model_path, args)
    except SystemExit:
        print(f"{model_path.name}: SystemExit is not allowed in model callbacks", file=sys.stderr)
        return 2
    except (TypeError, ValueError, SyntaxError, ImportError, OSError, UnicodeDecodeError) as err:
        print(f"{model_path.name}: {err}", file=sys.stderr)
        return 2


def _run_model(model_path: Path, args: argparse.Namespace) -> int:
    sys.dont_write_bytecode = True
    sys.modules.setdefault("bfs_check", sys.modules[__name__])
    module_spec = importlib.util.spec_from_file_location("user_bfs_model", model_path)
    if module_spec is None or module_spec.loader is None:
        print(f"Cannot load Python module from {model_path}", file=sys.stderr)
        return 2

    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    try:
        code = compile(model_path.read_bytes(), str(model_path), "exec", dont_inherit=True)
        exec(code, module.__dict__)
    except SystemExit:
        print(f"{model_path.name}: top-level SystemExit is not allowed in declarative models", file=sys.stderr)
        return 2

    has_spec = hasattr(module, "SPEC")
    has_specs = hasattr(module, "SPECS")
    if has_spec and has_specs:
        print(f"{model_path.name}: define either SPEC or SPECS, not both", file=sys.stderr)
        return 2
    if not has_spec and not has_specs:
        print(f"{model_path.name}: declarative model must define SPEC or SPECS", file=sys.stderr)
        return 2

    base_obj = module.SPEC if has_spec else module.SPECS
    if hasattr(module, "MUTANTS"):
        m_res = check_mutations(base_obj, module.MUTANTS, strict=not args.quick)
        print(m_res.format(show_states=not args.hide_states))
        if args.quick:
            print("[WEAK] --quick: strict mutation contract checks relaxed")
        return 0 if m_res.ok else 1

    bases, _ = _normalize_bases(base_obj)
    all_ok = True
    for item in bases:
        c_res = bfs_check(item)
        print(c_res.format(show_states=not args.hide_states))
        all_ok = all_ok and c_res.ok
    if not all_ok:
        return 1
    if args.quick:
        print("[WEAK] --quick: mutation self-check skipped")
        return 0
    print("[WEAK] MUTANTS required (pass --quick for exploratory runs)", file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(_run_cli())
