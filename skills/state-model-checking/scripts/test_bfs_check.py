from dataclasses import dataclass, replace
from functools import partial
from operator import ge
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import time
import unittest

import bfs_check
from bfs_check import Mutant, Spec, check_mutations


class BfsCheckCoreTest(unittest.TestCase):
    def test_bfs_returns_shortest_safety_counterexample(self):
        graph = {
            "S0": [("long_1", "L1"), ("short_1", "B1")],
            "L1": [("long_2", "L2")],
            "L2": [("long_3", "BAD")],
            "B1": [("short_2", "BAD")],
            "BAD": [],
        }
        res = bfs_check.bfs_check(
            init="S0",
            step=graph.__getitem__,
            invariants={"not_bad": lambda s: "reached BAD" if s == "BAD" else None},
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "SAFETY")
        self.assertEqual(res.failed_check, "not_bad")
        self.assertEqual(res.error_source, "check")
        self.assertEqual(res.message, "reached BAD")
        self.assertEqual(res.trace, (("INIT", "S0"), ("short_1", "B1"), ("short_2", "BAD")))
        self.assertIn("shortest counterexample (2 steps):", res.format())

    def test_check_return_contracts_and_step_assertion_error_source(self):
        graph = {"S0": [("go", "BAD")], "BAD": []}

        bool_res = bfs_check.bfs_check(init="S0", step=graph.__getitem__, invariants={"inv": lambda s: s != "BAD"})
        self.assertEqual((bool_res.kind, bool_res.message, bool_res.error_source), ("SAFETY", "check returned False", "check"))

        def assert_inv(s: str) -> None:
            assert s != "BAD", "boom"

        assert_res = bfs_check.bfs_check(init="S0", step=graph.__getitem__, invariants={"inv": assert_inv})
        self.assertEqual((assert_res.kind, assert_res.message, assert_res.error_source), ("SAFETY", "boom", "check"))

        def step_with_assert(s: str):
            assert s != "BAD", "step_boom"
            return graph[s]

        step_err = bfs_check.bfs_check(init="S0", step=step_with_assert)
        self.assertEqual(step_err.kind, "SAFETY")
        self.assertEqual(step_err.failed_check, "step_assert")
        self.assertEqual(step_err.error_source, "step_exception")
        self.assertEqual(step_err.trace, (("INIT", "S0"), ("go", "BAD")))

        with self.assertRaises(TypeError):
            bfs_check.bfs_check(init="S0", step=graph.__getitem__, invariants={"bad_type": lambda _s: 123})  # type: ignore[arg-type]

        with self.assertRaisesRegex(ValueError, "Check names must be distinct across invariants and quiescence"):
            bfs_check.bfs_check(
                init="S0",
                step=graph.__getitem__,
                invariants={"done": lambda _s: True},
                quiescence={"done": lambda _s: True},
            )

    def test_user_invariant_named_step_assert_is_not_rejected_as_step_exception(self):
        base = Spec(
            init=0,
            step=lambda n: [("ok", 1)] if n == 0 else [],
            invariants={"step_assert": lambda n: n <= 1},
            quiescence={"done": lambda n: n >= 1},
            witnesses={"end": lambda n: n == 1},
        )
        m_res = check_mutations(
            base,
            [Mutant("over", step=lambda n: [("over", 2)] if n == 0 else [], expect_check="step_assert")],
        )
        self.assertTrue(m_res.ok, m_res.format())

        def faulty_step(n):
            if n == 1:
                raise AssertionError("broken transition")
            return base.step(n)

        exploratory = check_mutations(base, [Mutant("faulty", faulty_step)], strict=False)
        self.assertIn("step_assert", exploratory.uncovered_checks)

    def test_engine_failures_cannot_impersonate_model_checks(self):
        base = Spec(
            init=0,
            step=lambda n: [("finish", 1)] if n == 0 else [],
            quiescence={"done": bool},
            witnesses={"finished": bool},
        )
        spin = Mutant("spin", lambda n: [("retry", n)], expect_check="non_progress_cycle")
        for name in ("non_progress_cycle", "no_terminal_states", "unexpected_terminal_state"):
            for field in ("invariants", "quiescence"):
                with self.subTest(name=name, field=field):
                    ambiguous = replace(base, **{field: {name: lambda _s: True}})
                    with self.assertRaisesRegex(ValueError, name):
                        check_mutations(ambiguous, [spin])

        result = check_mutations(base, [spin])
        self.assertTrue(result.ok, result.format())
        self.assertEqual(result.uncovered_checks, ("done",))

    def test_none_is_supported_as_valid_state_in_traces_and_livelocks(self):
        base = Spec(
            init="START",
            step=lambda s: [("finish", "DONE")] if s == "START" else [],
            quiescence={"finished": lambda s: s == "DONE"},
            witnesses={"done": lambda s: s == "DONE"},
        )
        m_res = check_mutations(
            base,
            [Mutant("null_drop", step=lambda s: [("drop", None)] if s == "START" else [], expect_check="finished")],
        )
        self.assertTrue(m_res.ok, m_res.format())
        self.assertEqual(m_res.mutant_results["null_drop"].trace, (("INIT", "START"), ("drop", None)))

        lasso = bfs_check.bfs_check(
            init="START",
            step=lambda s: [("drop", None)] if s == "START" else [("spin", None)],
        )
        self.assertEqual(lasso.kind, "LIVELOCK")
        self.assertEqual(lasso.cycle_start, 1)
        self.assertEqual(lasso.trace, (("INIT", "START"), ("drop", None), ("spin", None)))
        self.assertIn("lasso counterexample (1 stem + 1 cycle steps):", lasso.format())
        self.assertNotIn("shortest counterexample", lasso.format())

        init_none = bfs_check.bfs_check(
            init=None,
            step=lambda s: [("wake", "BAD")] if s is None else [],
            invariants={"stay_none": lambda s: s is None},
        )
        self.assertEqual(init_none.trace, (("INIT", None), ("wake", "BAD")))

    def test_dataclass_trace_formats_initial_state_and_subsequent_field_diffs(self):
        @dataclass(frozen=True)
        class Node:
            phase: str = "IDLE"
            queue: int = 0
            unchanged_field: str = "const"

        res = bfs_check.bfs_check(
            init=Node(),
            step=lambda s: (
                [("enqueue", replace(s, phase="BUSY", queue=1))]
                if s.phase == "IDLE"
                else [("bad_commit", replace(s, queue=2))]
            ),
            invariants={"cap": lambda s: s.queue <= 1},
        )
        rendered = res.format()
        self.assertIn("[0] INIT -> Node(phase='IDLE', queue=0, unchanged_field='const')", rendered)
        self.assertIn("[1] enqueue -> {phase='BUSY', queue=1}", rendered)
        self.assertIn("[2] bad_commit -> {queue=2}", rendered)
        self.assertNotIn("unchanged_field", rendered.splitlines()[-1])

    def test_terminal_policies_required_optional_and_forbidden(self):
        endless_req = Spec(
            init=0,
            step=lambda s: [("tick", 1 - s)],
            is_progress=lambda _u, _a, _v: True,
            terminal_policy="required",
        )
        req_res = bfs_check.bfs_check(endless_req)
        self.assertFalse(req_res.ok)
        self.assertEqual((req_res.kind, req_res.failed_check), ("LIVELOCK", "no_terminal_states"))

        opt_res = bfs_check.bfs_check(replace(endless_req, terminal_policy="optional"))
        self.assertTrue(opt_res.ok)

        def perpetual_step(s: str):
            return [("start", "BUSY")] if s == "IDLE" else [("done", "IDLE")]

        perpetual = Spec(
            init="IDLE",
            step=perpetual_step,
            terminal_policy="forbidden",
            is_progress=lambda _u, act, _v: act == "done",
            witnesses={"pending": lambda s: s == "BUSY"},
        )
        perp_mut = check_mutations(
            perpetual,
            [
                Mutant(
                    name="lost_wakeup",
                    step=lambda s: perpetual_step(s) if s == "IDLE" else [],
                    expect_check="unexpected_terminal_state",
                )
            ],
        )
        self.assertTrue(perp_mut.ok, perp_mut.format())
        self.assertEqual(
            perp_mut.mutant_results["lost_wakeup"].trace,
            (("INIT", "IDLE"), ("start", "BUSY")),
        )

        with self.assertRaises(ValueError):
            bfs_check.bfs_check(replace(perpetual, quiescence={"bad": lambda _s: True}))

    def test_valid_no_terminal_states_mutant_is_caught_when_base_terminates(self):
        def step(s: str):
            if s == "IDLE":
                return [("start", "BUSY"), ("shutdown", "CLOSED")]
            if s == "BUSY":
                return [("done", "IDLE")]
            return []

        base = Spec(
            init="IDLE",
            step=step,
            quiescence={"clean": lambda s: s == "CLOSED"},
            is_progress=lambda _u, a, _v: a == "done",
            witnesses={"pending": lambda s: s == "BUSY"},
        )
        m_res = check_mutations(
            base,
            [
                Mutant(
                    name="lost_shutdown",
                    step=lambda s: [e for e in step(s) if e[0] != "shutdown"],
                    expect_check="no_terminal_states",
                )
            ],
        )
        self.assertTrue(m_res.ok, m_res.format())

    def test_tarjan_livelock_lasso_and_linear_time_benchmark(self):
        graph = {
            "IDLE": [("request", "WORK"), ("shutdown", "DONE")],
            "WORK": [("complete", "IDLE"), ("transient_err", "R1")],
            "R1": [("retry", "R2")],
            "R2": [("stale_cursor", "R1"), ("recover", "IDLE")],
            "DONE": [],
        }
        res = bfs_check.bfs_check(
            init="IDLE",
            step=graph.__getitem__,
            is_progress=lambda _u, act, _v: act in ("complete", "recover", "shutdown"),
        )
        self.assertEqual((res.kind, res.failed_check, res.cycle_start), ("LIVELOCK", "non_progress_cycle", 2))
        self.assertEqual(res.trace[res.cycle_start][1], res.trace[-1][1])
        self.assertIn("lasso counterexample (2 stem + 2 cycle steps):", res.format())

        n = 16_000

        def chain_of_cycles(v: int):
            if v % 2:
                yield "back", v - 1
            if v + 1 < n:
                yield "forward", v + 1

        t0 = time.perf_counter()
        bench_res = bfs_check.bfs_check(init=0, step=chain_of_cycles, terminal_policy="optional")
        elapsed = time.perf_counter() - t0
        self.assertEqual(bench_res.kind, "LIVELOCK")
        self.assertEqual(len(bench_res.trace) - 1, 2)
        self.assertLess(elapsed, 2.0, f"16k SCC chain took {elapsed:.3f}s (expected linear < 2.0s)")

    def test_callbacks_enforce_strict_bool_return_type(self):
        with self.assertRaises(TypeError):
            bfs_check.bfs_check(
                init=0,
                step=lambda n: [("retry", 1 - n)],
                is_progress=lambda _u, _a, _v: "no",  # type: ignore[return-value]
            )
        with self.assertRaises(TypeError):
            bfs_check.bfs_check(
                init=0,
                step=lambda n: [("inc", 1)] if n == 0 else [],
                witnesses={"tuple_truthy": lambda n: (n == 2,) if n else False},  # type: ignore[return-value]
            )

    def test_streaming_step_stops_at_max_states_and_max_transitions_per_state(self):
        def state_overflow_gen(_n: int):
            yield "overflow", 1
            raise AssertionError("generator advanced past max_states")

        res_states = bfs_check.bfs_check(Spec(init=0, step=state_overflow_gen, max_states=1))
        self.assertEqual((res_states.kind, res_states.failed_check), ("STATE_LIMIT", "max_states"))
        self.assertEqual(res_states.trace, (("INIT", 0), ("overflow", 1)))
        self.assertIn("counterexample trace (1 steps):", res_states.format())

        def fanout_overflow_gen(_n: int):
            yield "a", 0
            yield "b", 0
            yield "c", 0
            raise AssertionError("generator advanced past max_transitions_per_state")

        res_fanout = bfs_check.bfs_check(
            Spec(init=0, step=fanout_overflow_gen, max_transitions_per_state=2)
        )
        self.assertEqual(
            (res_fanout.kind, res_fanout.failed_check),
            ("STATE_LIMIT", "max_transitions_per_state"),
        )


class MutationAndCliGateTest(unittest.TestCase):
    def _base_spec(self) -> Spec[tuple[int, int, str, int]]:
        def make_step(check_epoch: bool = True, allow_reset: bool = True):
            def step(state):
                epoch, committed_epoch, pc, captured = state
                if pc == "START":
                    yield "worker_begin", (epoch, committed_epoch, "IN_FLIGHT", epoch)
                elif pc == "IN_FLIGHT":
                    nxt = captured if (not check_epoch or captured == epoch) else committed_epoch
                    yield "worker_commit", (epoch, nxt, "DONE", captured)
                if epoch == 1 and allow_reset:
                    yield "pool_reset", (2, 2, pc, captured)

            return step

        self._make_step = make_step
        return Spec(
            name="pool_epoch",
            init=(1, 1, "START", 0),
            step=make_step(check_epoch=True),
            invariants={
                "no_stale_commit": lambda s: s[1] == s[0],
                "extra_guard": lambda s: s[0] >= 1,
            },
            quiescence={"all_done": lambda s: s[2] == "DONE"},
            witnesses={"reset_during_flight": lambda s: s[2] == "IN_FLIGHT" and s[3] != s[0]},
        )

    def test_mutant_hitting_state_limit_with_default_expect_kind_is_rejected(self):
        base = Spec(
            init=0,
            step=lambda n: [("inc", 1)] if n == 0 else [],
            quiescence={"done": lambda n: n == 1},
            witnesses={"started": lambda n: n == 1},
            max_states=2,
        )
        leaking = check_mutations(
            base,
            [Mutant("leak", step=lambda n: [("inc", n + 1)], expect_check="done")],
        )
        self.assertFalse(leaking.ok)
        self.assertTrue(any("STATE_LIMIT" in f for f in leaking.failures), leaking.failures)

    def test_mutant_accepts_only_step_callable_blocking_spec_replacement(self):
        base = self._base_spec()
        for bogus in (
            replace(base, invariants={"no_stale_commit": lambda _s: False}),
            replace(base, invariants={"no_stale_commit": partial(ge, 0)}),
        ):
            with self.assertRaises(TypeError):
                check_mutations(base, [Mutant("tampered", step=bogus, expect_check="no_stale_commit")])  # type: ignore[arg-type]
            with self.assertRaises(TypeError):
                check_mutations(base, {"tampered": bogus})  # type: ignore[dict-item]

    def test_strict_gates_require_expect_check_livelock_and_non_vacuous_kills(self):
        base = self._base_spec()
        good = check_mutations(
            base,
            [Mutant("drop_epoch_guard", step=self._make_step(check_epoch=False), expect_check="no_stale_commit")],
        )
        self.assertTrue(good.ok, good.format())
        self.assertEqual(good.uncovered_checks, ("extra_guard", "all_done"))

        missing_expect = check_mutations(base, [Mutant("no_target_check", step=self._make_step(check_epoch=False))])
        self.assertFalse(missing_expect.ok)
        self.assertTrue(any("expect_check" in f for f in missing_expect.failures))

        wrong_check = check_mutations(
            base,
            [Mutant("wrong_expect", step=self._make_step(check_epoch=False), expect_check="all_done")],
        )
        self.assertFalse(wrong_check.ok)
        self.assertTrue(any("expected 'all_done'" in f for f in wrong_check.failures))

        disabled_livelock = check_mutations(
            replace(base, check_livelock=False),
            [Mutant("drop", step=self._make_step(check_epoch=False), expect_check="no_stale_commit")],
        )
        self.assertFalse(disabled_livelock.ok)
        self.assertTrue(any("check_livelock=False" in f for f in disabled_livelock.failures))

        empty_step = check_mutations(
            base,
            [Mutant("empty", step=lambda _s: [], expect_check="all_done")],
        )
        self.assertFalse(empty_step.ok)
        self.assertTrue(any("caught vacuously" in f for f in empty_step.failures))

        def step_raising(s):
            assert s[0] != 2, "boom"
            return self._make_step(check_epoch=True)(s)

        step_exc = check_mutations(
            base,
            [Mutant("step_exc", step=step_raising, expect_check="step_assert")],
        )
        self.assertFalse(step_exc.ok)
        self.assertTrue(any("caught vacuously" in f for f in step_exc.failures))

    def test_specs_mapping_preserves_keys_enforces_per_topology_witnesses_and_supports_target(self):
        web = Spec(
            init=0,
            step=lambda n: [("ok", 1)] if n == 0 else [],
            invariants={"web_cap": lambda n: n <= 1},
            quiescence={"done": lambda n: n == 1},
            witnesses={"reached": lambda n: n == 1},
        )
        desktop = Spec(
            init=0,
            step=lambda n: [("ok", 1)] if n == 0 else [],
            invariants={"desk_cap": lambda n: n <= 1},
            quiescence={"done": lambda n: n == 1},
            witnesses={"reached": lambda n: n == 1},
        )
        missing_web_witness = check_mutations(
            {"web": replace(web, witnesses={}), "desktop": desktop},
            [Mutant("over", step=lambda n: [("bad", 2)] if n == 0 else [], expect_check="desk_cap", target="desktop")],
        )
        self.assertFalse(missing_web_witness.ok)
        self.assertTrue(any("'web' has no witnesses" in f for f in missing_web_witness.failures))

        targeted = check_mutations(
            {"web": web, "desktop": desktop},
            [
                Mutant("web_bug", step=lambda n: [("bad", 2)] if n == 0 else [], expect_check="web_cap", target="web"),
                Mutant("shared_q", step=lambda n: [("bad", 0)] if n == 1 else [("ok", 1)], expect_check="non_progress_cycle"),
            ],
        )
        self.assertTrue(targeted.ok, targeted.format())
        self.assertEqual(targeted.uncovered_checks, ("web.done", "desktop.desk_cap", "desktop.done"))

        survived_on_second = check_mutations(
            {"web": web, "desktop": replace(desktop, invariants={"web_cap": lambda n: n <= 5})},
            [Mutant("only_breaks_web", step=lambda n: [("bad", 2)] if n == 0 else [], expect_check="web_cap")],
        )
        self.assertFalse(survived_on_second.ok)
        self.assertTrue(any("on 'desktop'" in f for f in survived_on_second.failures), survived_on_second.failures)

        distinct_named = check_mutations(
            {"web": replace(web, name="flush_web"), "desktop": replace(desktop, name="flush_desktop")},
            [
                Mutant("by_key", step=lambda n: [("bad", 2)] if n == 0 else [], expect_check="web_cap", target="web"),
                Mutant("by_name", step=lambda n: [("bad", 2)] if n == 0 else [], expect_check="desk_cap", target="flush_desktop"),
            ],
        )
        self.assertTrue(distinct_named.ok, distinct_named.format())

        colliding = {"web": replace(web, name="browser"), "desktop": replace(desktop, name="web")}
        for specs_map in (colliding, dict(reversed(list(colliding.items())))):
            for target_alias in ("web", "browser"):
                with self.assertRaisesRegex(ValueError, "Ambiguous spec identifier 'web'"):
                    check_mutations(
                        specs_map,
                        [Mutant("m", step=lambda n: [("bad", 2)] if n == 0 else [], expect_check="web_cap", target=target_alias)],
                    )

    def test_declarative_cli_ignores_main_and_distinguishes_fail_weak_and_invalid(self):
        script = Path(bfs_check.__file__).resolve()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            ok_file = tmp_dir / "ok.py"
            ok_file.write_text(
                "from bfs_check import Mutant, Spec\n"
                "SPEC = Spec(\n"
                "    init=0,\n"
                "    step=lambda s: [('inc', 1)] if s == 0 else [],\n"
                "    invariants={'bounded': lambda s: s <= 1},\n"
                "    quiescence={'done': lambda s: s == 1},\n"
                "    witnesses={'one': lambda s: s == 1},\n"
                ")\n"
                "MUTANTS = [Mutant('overflow', step=lambda s: [('inc', s + 1)] if s < 2 else [], expect_check='bounded')]\n",
                encoding="utf-8",
            )
            p_ok = subprocess.run([sys.executable, "-I", "-B", str(script), str(ok_file)], capture_output=True, text=True)
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)

            exit_main = tmp_dir / "exit_main.py"
            exit_main.write_text("def main():\n    raise SystemExit(0)\n", encoding="utf-8")
            p_exit = subprocess.run([sys.executable, "-I", "-B", str(script), str(exit_main)], capture_output=True, text=True)
            self.assertEqual(p_exit.returncode, 2)

            exit_top = tmp_dir / "exit_top.py"
            exit_top.write_text("raise SystemExit(0)\n", encoding="utf-8")
            p_exit_top = subprocess.run([sys.executable, "-I", "-B", str(script), str(exit_top)], capture_output=True, text=True)
            self.assertEqual(p_exit_top.returncode, 2)
            self.assertIn("top-level SystemExit is not allowed", p_exit_top.stderr)

            main_ignores = tmp_dir / "main_ignores_spec.py"
            main_ignores.write_text(
                "from bfs_check import Spec\n"
                "SPEC = Spec(init=0, step=lambda _: [], invariants={'never': lambda _: False})\n"
                "def main():\n    return 0\n",
                encoding="utf-8",
            )
            p_ign = subprocess.run([sys.executable, "-I", "-B", str(script), str(main_ignores)], capture_output=True, text=True)
            self.assertEqual(p_ign.returncode, 1)
            self.assertIn("[FAIL:SAFETY]", p_ign.stdout)

            no_mut_pass = tmp_dir / "no_mut_pass.py"
            no_mut_pass.write_text(
                "from bfs_check import Spec\n"
                "SPEC = Spec(init=0, step=lambda s: [('inc', 1)] if s == 0 else [], quiescence={'d': lambda s: s == 1})\n",
                encoding="utf-8",
            )
            p_weak = subprocess.run([sys.executable, "-I", "-B", str(script), str(no_mut_pass)], capture_output=True, text=True)
            self.assertEqual(p_weak.returncode, 3)
            self.assertIn("[WEAK] MUTANTS required", p_weak.stderr)

            p_quick = subprocess.run(
                [sys.executable, "-I", "-B", str(script), "--quick", str(no_mut_pass)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_quick.returncode, 0)

            syntax_bad = tmp_dir / "syntax_bad.py"
            syntax_bad.write_text("SPEC = Spec(\n", encoding="utf-8")
            p_syn = subprocess.run([sys.executable, "-I", "-B", str(script), "--quick", str(syntax_bad)], capture_output=True, text=True)
            self.assertEqual(p_syn.returncode, 2, p_syn.stdout + p_syn.stderr)
            self.assertIn("syntax_bad.py:", p_syn.stderr)

            import_bad = tmp_dir / "import_bad.py"
            import_bad.write_text("from nonexistent_model_helper_xyz import helper\n", encoding="utf-8")
            p_imp = subprocess.run([sys.executable, "-I", "-B", str(script), "--quick", str(import_bad)], capture_output=True, text=True)
            self.assertEqual(p_imp.returncode, 2, p_imp.stdout + p_imp.stderr)
            self.assertIn("import_bad.py:", p_imp.stderr)

            cached_dir = tmp_dir / "cached"
            cached_dir.mkdir()
            cached_model = cached_dir / "same_len.py"
            pass_src = (
                "from bfs_check import Spec\n"
                "SPEC = Spec(0, lambda _: [], invariants={'ok': lambda _: 1 == 1}, quiescence={'q': lambda _: True})\n"
            )
            fail_src = pass_src.replace("1 == 1", "1 == 0")
            self.assertEqual(len(pass_src), len(fail_src))
            cached_model.write_text(pass_src, encoding="utf-8")
            subprocess.run([sys.executable, "-m", "py_compile", str(cached_model)], check=True)
            st = cached_model.stat()
            cached_model.write_text(fail_src, encoding="utf-8")
            os.utime(cached_model, ns=(st.st_atime_ns, st.st_mtime_ns))
            p_stale = subprocess.run(
                [sys.executable, "-I", "-B", str(script), "--quick", str(cached_model)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_stale.returncode, 1, p_stale.stdout + p_stale.stderr)
            self.assertIn("[FAIL:SAFETY]", p_stale.stdout)

    def test_cli_rejects_system_exit_during_model_execution_but_allows_help(self):
        cli = [sys.executable, "-I", "-B", str(Path(bfs_check.__file__).resolve())]
        help_result = subprocess.run([*cli, "--help"], capture_output=True, text=True)
        self.assertEqual(help_result.returncode, 0)
        self.assertIn("--quick", help_result.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            model = Path(tmp) / "exit_callback.py"
            for flags, body in (
                ([], "MUTANTS = [Mutant('m', stop, expect_check='done')]"),
                (["--quick"], "SPEC = replace(SPEC, witnesses={'started': stop})"),
                (["--quick"], "SPEC = replace(SPEC, step=lambda s: [], state_formatter=stop)"),
            ):
                with self.subTest(body=body):
                    model.write_text(
                        "from dataclasses import replace\n"
                        "from bfs_check import Spec, Mutant\n"
                        "def stop(s): raise SystemExit(0)\n"
                        "SPEC = Spec(0, lambda s: [('finish', 1)] if not s else [],\n"
                        "            quiescence={'done': bool}, witnesses={'finished': bool})\n"
                        + body + "\n",
                        encoding="utf-8",
                    )
                    proc = subprocess.run([*cli, *flags, str(model)], capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertIn("SystemExit", proc.stderr)
                    self.assertIn(model.name, proc.stderr)

    def test_claude_link_replacement_preserves_previous_installation_on_failure(self):
        installer = Path(bfs_check.__file__).resolve().parents[3] / "scripts" / "install.sh"
        if not installer.is_file():
            self.skipTest("Installer is only available in a repository checkout")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "example project"
            dest = project / ".claude" / "skills" / "state-model-checking"
            dest.mkdir(parents=True)
            marker = dest / "old.txt"
            marker.write_text("keep", encoding="utf-8")
            command = ["sh", str(installer), "--project", str(project), "--with-claude", "--force"]
            bin_dir = root / "bin"
            bin_dir.mkdir()
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")

            for tool, stub in (
                ("ln", "exit 9\n"),
                ("mv", 'case "$*" in *".claude/"*".smc-stage."*) exit 9 ;; esac\nexec /bin/mv "$@"\n'),
            ):
                with self.subTest(failure=tool):
                    fake = bin_dir / tool
                    fake.write_text("#!/bin/sh\n" + stub, encoding="utf-8")
                    fake.chmod(0o755)
                    failed = subprocess.run(command, env=env, capture_output=True, text=True)
                    fake.unlink()
                    self.assertNotEqual(failed.returncode, 0, failed.stdout)
                    self.assertFalse(dest.is_symlink())
                    self.assertEqual(marker.read_text(encoding="utf-8"), "keep")
                    self.assertEqual(list(dest.parent.glob(".smc-*")), [])

            installed = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(installed.returncode, 0, installed.stderr)
            self.assertTrue(dest.is_symlink())
            self.assertTrue((dest / "SKILL.md").is_file())
            self.assertTrue(dest.samefile(project / ".agents" / "skills" / dest.name))

    def test_starter_requires_both_overlapping_reset_and_fresh_commit(self):
        script = Path(bfs_check.__file__).resolve()
        examples_md = (script.parent.parent / "references" / "examples.md").read_text(encoding="utf-8")
        starter_code = re.search(r"```python\n(.*?)\n```", examples_md, re.S)
        self.assertIsNotNone(starter_code)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            starter_file = tmp_dir / "starter.py"
            starter_file.write_text(starter_code.group(1), encoding="utf-8")
            p_starter = subprocess.run(
                [sys.executable, "-I", "-B", str(script), str(starter_file)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_starter.returncode, 0, p_starter.stdout + p_starter.stderr)

            model = runpy.run_path(str(starter_file))
            base = model["SPEC"]

            def no_overlap(state):
                for action, target in base.step(state):
                    if action == "C:reset" and state.worker_pc == "IO_CALL":
                        continue
                    yield action, target

            # The original mutant can still fail after the race disappears from the base.
            restricted = check_mutations(replace(base, step=no_overlap), model["MUTANTS"])
            self.assertFalse(restricted.ok)
            self.assertEqual(restricted.base_result.kind, "UNREACHED_WITNESS")
            self.assertEqual(restricted.base_result.unreached_witnesses, ("reset_overlapped_inflight_io",))

            def discard_result(state):
                for action, target in base.step(state):
                    if action == "W:commit":
                        target = replace(target, committed_epoch=state.committed_epoch)
                    yield action, target

            discarded = check_mutations(replace(base, step=discard_result), model["MUTANTS"])
            self.assertFalse(discarded.ok)
            self.assertEqual(discarded.base_result.unreached_witnesses, ("fresh_commit",))

    def test_installer_safety(self):
        repo_root = Path(bfs_check.__file__).resolve().parents[3]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            installer = repo_root / "scripts" / "install.sh"
            if installer.is_file():
                plain = tmp_dir / "plain"
                plain.mkdir()
                p_plain = subprocess.run(
                    ["sh", str(installer), "--project", str(plain)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_plain.returncode, 0, p_plain.stderr)
                self.assertTrue((plain / ".agents" / "skills" / "state-model-checking" / "SKILL.md").is_file())

                home_default = tmp_dir / "home_default"
                env_no_codex = {k: v for k, v in os.environ.items() if k != "CODEX_HOME"}
                env_no_codex["HOME"] = str(home_default)
                p_codex_def = subprocess.run(
                    ["sh", str(installer), "--codex"],
                    env=env_no_codex,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_codex_def.returncode, 0, p_codex_def.stderr)
                self.assertTrue((home_default / ".agents" / "skills" / "state-model-checking" / "SKILL.md").is_file())
                self.assertFalse((home_default / ".codex" / "skills" / "state-model-checking").exists())

                home_custom = tmp_dir / "home_custom"
                env_with_codex = dict(env_no_codex, HOME=str(home_custom), CODEX_HOME=str(home_custom / ".codex"))
                p_codex_custom = subprocess.run(
                    ["sh", str(installer), "--codex"],
                    env=env_with_codex,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_codex_custom.returncode, 0, p_codex_custom.stderr)
                self.assertTrue((home_custom / ".codex" / "skills" / "state-model-checking" / "SKILL.md").is_file())
                self.assertFalse((home_custom / ".agents" / "skills" / "state-model-checking").exists())

                proj = tmp_dir / "proj"
                proj.mkdir()
                p_inst1 = subprocess.run(
                    ["sh", str(installer), "--project", str(proj), "--with-claude"],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_inst1.returncode, 0, p_inst1.stderr)
                marker = proj / ".agents" / "skills" / "state-model-checking" / "local.md"
                marker.write_text("keep", encoding="utf-8")

                p_refuse = subprocess.run(
                    ["sh", str(installer), "--project", str(proj)],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(p_refuse.returncode, 0)
                self.assertTrue(marker.is_file(), "Existing file overwritten without --force")

                preexisting = tmp_dir / "preexisting"
                pre_claude = preexisting / ".claude" / "skills" / "state-model-checking"
                pre_claude.mkdir(parents=True)
                (pre_claude / "SKILL.md").write_text("previous skill", encoding="utf-8")
                p_pre = subprocess.run(
                    ["sh", str(installer), "--project", str(preexisting), "--with-claude"],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(p_pre.returncode, 0)
                self.assertFalse((preexisting / ".agents").exists(), "Partial install wrote .agents before failing on .claude")
                self.assertEqual((pre_claude / "SKILL.md").read_text(encoding="utf-8"), "previous skill")

                shared = tmp_dir / "shared"
                (shared / ".agents" / "skills").mkdir(parents=True)
                (shared / ".claude").mkdir(parents=True)
                (shared / ".claude" / "skills").symlink_to("../.agents/skills")
                p_shared = subprocess.run(
                    ["sh", str(installer), "--project", str(shared), "--force", "--with-claude"],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_shared.returncode, 0, p_shared.stderr)
                self.assertTrue((shared / ".agents" / "skills" / "state-model-checking" / "SKILL.md").is_file())

                fail_mv = tmp_dir / "fail_mv"
                old_file = fail_mv / ".agents" / "skills" / "state-model-checking" / "old.txt"
                old_file.parent.mkdir(parents=True)
                old_file.write_text("keep", encoding="utf-8")
                bin_dir = tmp_dir / "bin"
                bin_dir.mkdir()
                mark_file = tmp_dir / "mv_once"
                mv_stub = bin_dir / "mv"
                mv_stub.write_text(
                    "#!/bin/sh\n"
                    f"if [ ! -f '{mark_file}' ]; then touch '{mark_file}'; exec /bin/mv \"$@\"; fi\n"
                    "exit 9\n",
                    encoding="utf-8",
                )
                mv_stub.chmod(0o755)
                env_fail_mv = dict(os.environ, PATH=f"{bin_dir}:{os.environ.get('PATH', '')}")
                p_fail_mv = subprocess.run(
                    ["sh", str(installer), "--force", "--project", str(fail_mv), "--with-claude"],
                    env=env_fail_mv,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(p_fail_mv.returncode, 0)
                preserved = list(fail_mv.rglob("old.txt"))
                self.assertEqual(len(preserved), 1, f"Expected preserved backup of old.txt, got {preserved}")
                self.assertEqual(preserved[0].read_text(encoding="utf-8"), "keep")

                collision = tmp_dir / "collision"
                (collision / ".agents").mkdir(parents=True)
                subprocess.run(["cp", "-R", str(repo_root / "scripts"), str(repo_root / "skills"), str(collision)], check=True)
                (collision / ".agents" / "skills").symlink_to("../skills")
                p_col = subprocess.run(
                    ["sh", str(collision / "scripts" / "install.sh"), "--project", str(collision), "--force"],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(p_col.returncode, 0)
                self.assertTrue((collision / "skills" / "state-model-checking" / "SKILL.md").is_file())

    def load_example(self, filename):
        examples = Path(bfs_check.__file__).resolve().parents[3] / "examples"
        if not examples.is_dir():
            self.skipTest("Examples are only available in a repository checkout")
        return runpy.run_path(str(examples / filename))

    def test_dispatcher_rejects_failure_and_execution_in_either_order(self):
        model = self.load_example("flush_dispatcher_rollback.py")
        broken_step = model["make_step"](unconditional_rethrow_on_reject=True)
        pop, run = "F:pop_and_mark_performing", "F:execute_and_clear_performing"
        reject, rollback = "D:host_launch_rejected", "D:rollback_under_lock"
        for spec, schedule in (
            (model["DESKTOP_SPEC"], (reject, pop, rollback, run)),
            (model["WEB_SPEC"], (pop, run, reject, rollback)),
        ):
            for step, should_throw in ((spec.step, False), (broken_step, True)):
                with self.subTest(topology=spec.name, broken=should_throw):
                    state = spec.init
                    for action in ("D:enqueue_task", *schedule):
                        state = dict(step(state))[action]
                    self.assertEqual((state.executed_count, state.dispatch_threw), (1, should_throw))
                    result = bfs_check.bfs_check(init=state, step=lambda _: [], invariants=spec.invariants)
                    self.assertEqual(result.failed_check, "no_execution_and_rejection" if should_throw else None)

    def test_new_scene_gets_its_full_retry_budget(self):
        model = self.load_example("metal_retry_budget.py")
        draw, fail, timer = "UI:display_layer", "RQ:nil_drawable", "timer:request_display"
        for limit in (3, 5):
            with self.subTest(limit=limit):
                spec = model["build_spec"](limit)
                state = spec.init
                for action in (draw, fail, timer) * limit:
                    state = dict(spec.step(state))[action]

                # With no new content, one more failure must stop the timer.
                unchanged = dict(spec.step(state))[draw]
                stopped = dict(spec.step(unchanged))[fail]
                self.assertEqual(stopped.phase, "EXHAUSTED")
                self.assertFalse(list(spec.step(stopped)))

                fresh = dict(spec.step(state))["scene:invalidate_v2"]
                for action in (draw, fail, timer) * limit:
                    fresh = dict(spec.step(fresh))[action]
                last = dict(spec.step(fresh))[draw]
                shown = dict(spec.step(last))["RQ:drawable_available"]
                self.assertEqual((shown.update, shown.phase), (2, "PRESENTED"))
                self.assertTrue(spec.witnesses["new_update_uses_last_retry"](shown))

    def test_retry_model_rejects_losing_even_one_attempt(self):
        model = self.load_example("metal_retry_budget.py")
        for spec in model["SPECS"]:
            with self.subTest(limit=spec.init.limit):
                broken = replace(spec, step=model["make_step"](fresh_count=1))
                result = bfs_check.bfs_check(broken)
                self.assertEqual((result.kind, result.failed_check), ("QUIESCENCE", "fresh_update_presented"))
                last = result.trace[-1][1]
                self.assertEqual((last.update, last.new_update_failures), (2, spec.init.limit))

    def test_repository_examples_pass_cli(self):
        script = Path(bfs_check.__file__).resolve()
        examples_dir = script.parents[3] / "examples"
        if not examples_dir.is_dir():
            return
        for ex_file in sorted(examples_dir.glob("*.py")):
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(script), str(ex_file)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, f"{ex_file.name}:\n{proc.stdout}\n{proc.stderr}")

        tutorials_dir = examples_dir / "tutorials"
        if not tutorials_dir.is_dir():
            return

        bug_hunt = tutorials_dir / "01_bug_hunt_token_refresh.py"
        p_bug = subprocess.run(
            [sys.executable, "-I", "-B", str(script), "--quick", str(bug_hunt)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(p_bug.returncode, 1, p_bug.stdout + p_bug.stderr)
        self.assertIn("[FAIL:SAFETY] token_refresh_bug_hunt (no_token_while_logged_out)", p_bug.stdout)
        self.assertIn("shortest counterexample (3 steps)", p_bug.stdout)

        for name in (
            "02_fix_verify_token_refresh.py",
            "03_design_verify_queue_worker.py",
            "04_cache_stampede_invalidation.py",
        ):
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(script), str(tutorials_dir / name)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, f"{name}:\n{proc.stdout}\n{proc.stderr}")

        replay_proc = subprocess.run(
            [sys.executable, "-I", "-B", str(tutorials_dir / "replay_refresh.py")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(replay_proc.returncode, 0, replay_proc.stdout + replay_proc.stderr)

    def load_tutorial(self, filename):
        return self.load_example(Path("tutorials") / filename)

    def test_refresh_succeeds_with_or_without_a_waiting_caller(self):
        model = self.load_tutorial("02_fix_verify_token_refresh.py")
        spec = model["SPEC"]
        solo = dict(spec.step(spec.init))["req1:on_401_start_refresh"]
        shared = dict(spec.step(solo))["req2:join_inflight_refresh"]
        for pending, waiter, witness in (
            (solo, "IDLE", "solo_refresh_saved"),
            (shared, "DONE_OK", "shared_refresh_saved"),
        ):
            with self.subTest(witness=witness):
                fresh = dict(spec.step(pending))["net:refresh_ok"]
                self.assertEqual((fresh.session, fresh.token_for), ("A", "A.new"))
                self.assertEqual((fresh.leader_pc, fresh.waiter_pc), ("DONE_OK", waiter))
                broken = model["make_step"](accept_reply=lambda s: (
                    s.session == s.captured and s.waiter_pc != pending.waiter_pc
                ))
                result = check_mutations(replace(spec, step=broken), model["MUTANTS"])
                self.assertFalse(result.ok)
                self.assertEqual(result.base_result.unreached_witnesses, (witness,))

    def test_refresh_reply_belongs_to_the_session_that_started_it(self):
        model = self.load_tutorial("02_fix_verify_token_refresh.py")
        spec = model["SPEC"]
        pending = spec.init
        for action in ("req1:on_401_start_refresh", "req2:join_inflight_refresh"):
            pending = dict(spec.step(pending))[action]

        for action in ("auth:logout", "auth:sign_in_B"):
            pending = dict(spec.step(pending))[action]

        for reply in ("net:refresh_ok", "net:refresh_err"):
            with self.subTest(reply=reply):
                result = dict(spec.step(pending))[reply]
                self.assertEqual((result.session, result.token_for), ("B", "B.current"))
                self.assertEqual((result.leader_pc, result.waiter_pc), ("DONE_FAIL", "DONE_FAIL"))

        bad_step = model["make_step"](accept_reply=lambda s: s.session is not None)
        overwritten = dict(bad_step(pending))["net:refresh_ok"]
        self.assertEqual((overwritten.session, overwritten.token_for), ("B", "A.new"))

        def lose_save(s):
            for act, nxt in spec.step(s):
                if act == "net:refresh_ok":
                    nxt = replace(nxt, token_for=s.token_for)
                yield act, nxt

        lost_res = bfs_check.bfs_check(replace(spec, step=lose_save))
        self.assertFalse(lost_res.ok)
        self.assertEqual((lost_res.kind, lost_res.failed_check), ("QUIESCENCE", "all_callers_settled"))

    def test_worker_delivers_a_regular_message_and_dead_letters_a_poison_message(self):
        spec = self.load_tutorial("03_design_verify_queue_worker.py")["SPEC"]
        for enqueue in ("producer:enqueue", "producer:enqueue_poison"):
            with self.subTest(enqueue=enqueue):
                state = dict(spec.step(spec.init))[enqueue]
                first = dict(spec.step(state))["worker:take_item"]
                first_choices = dict(spec.step(first))
                self.assertNotIn("worker:move_to_dlq", first_choices)
                retry = first_choices["worker:transient_fail_retry"]
                self.assertTrue(retry.queued)
                self.assertIsNone(retry.outcome)
                second = dict(spec.step(retry))["worker:take_item"]
                second_choices = dict(spec.step(second))
                self.assertNotIn("worker:transient_fail_retry", second_choices)
                failed = second_choices["worker:move_to_dlq"]
                self.assertEqual((failed.queued, failed.outcome), (False, "DEAD_LETTERED"))
                self.assertIsNone(dict(spec.step(failed))["producer:enqueue"].outcome)
                for choices in (first_choices, second_choices):
                    if enqueue == "producer:enqueue_poison":
                        self.assertNotIn("worker:deliver_ok", choices)
                    else:
                        self.assertIn("worker:deliver_ok", choices)
                        sent = choices["worker:deliver_ok"]
                        self.assertEqual((sent.queued, sent.outcome), (False, "DELIVERED"))

    def test_worker_requires_reachable_delivery(self):
        model = self.load_tutorial("03_design_verify_queue_worker.py")
        spec = model["SPEC"]

        def never_deliver(s):
            for action, nxt in spec.step(s):
                if action != "worker:deliver_ok":
                    yield action, nxt

        result = check_mutations(replace(spec, step=never_deliver), model["MUTANTS"])
        self.assertFalse(result.ok)
        self.assertEqual(result.base_result.unreached_witnesses, ("ordinary_item_delivered",))

    def test_worker_cannot_abandon_a_poison_message(self):
        spec = self.load_tutorial("03_design_verify_queue_worker.py")["SPEC"]

        def drop_dlq(s):
            for act, nxt in spec.step(s):
                if act == "worker:move_to_dlq":
                    continue
                yield act, nxt

        no_dlq_res = bfs_check.bfs_check(replace(spec, step=drop_dlq))
        self.assertFalse(no_dlq_res.ok)
        self.assertEqual((no_dlq_res.kind, no_dlq_res.failed_check), ("QUIESCENCE", "unexpected_terminal_state"))

    def test_tutorial_witnesses_require_concurrent_overlap(self):
        cases = (
            (
                "02_fix_verify_token_refresh.py",
                "logout_during_inflight_refresh",
                lambda s, act: act == "auth:logout" and s.leader_pc == "IN_FLIGHT",
            ),
            (
                "02_fix_verify_token_refresh.py",
                "new_login_before_reply",
                lambda _s, act: act == "auth:sign_in_B",
            ),
            (
                "02_fix_verify_token_refresh.py",
                "second_caller_coalesced",
                lambda _s, act: act == "req2:join_inflight_refresh",
            ),
            (
                "03_design_verify_queue_worker.py",
                "enqueue_after_empty_check",
                lambda s, act: act.startswith("producer:enqueue") and s.worker_pc == "CHECKED_EMPTY",
            ),
            (
                "03_design_verify_queue_worker.py",
                "poison_item_retried",
                lambda _s, act: act == "producer:enqueue_poison",
            ),
            (
                "04_cache_stampede_invalidation.py",
                "invalidation_overlapped_db_fetch",
                lambda s, act: act == "writer:commit_v2_and_invalidate" and s.reader_pc == "DB_FETCH",
            ),
            (
                "04_cache_stampede_invalidation.py",
                "read_after_invalidation",
                lambda s, act: act == "writer:commit_v2_and_invalidate" and s.reader_pc == "IDLE",
            ),
        )
        for filename, expected_witness, drop_pred in cases:
            with self.subTest(file=filename, witness=expected_witness):
                mod = self.load_tutorial(filename)
                base = mod["SPEC"]

                def filtered_step(state, orig=base.step, pred=drop_pred):
                    for act, nxt in orig(state):
                        if pred(state, act):
                            continue
                        yield act, nxt

                res = bfs_check.bfs_check(replace(base, step=filtered_step))
                self.assertFalse(res.ok)
                self.assertEqual(res.kind, "UNREACHED_WITNESS")
                self.assertIn(expected_witness, res.unreached_witnesses)


if __name__ == "__main__":
    unittest.main()
