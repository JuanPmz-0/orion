"""Testes de planner, executor, memória e banco de leads."""

from __future__ import annotations

import asyncio
import csv
import tempfile
import time
import unittest
from pathlib import Path

from executor.execution_pipeline import (
    ExecutionPipeline,
    OutputBindingContext,
    RollbackTracker,
)
from memory.memory_manager import EpisodicStore, LongTermStore, ShortTermMemory
from planner.goal_planner import (
    ExecutionPlan,
    GoalPlanner,
    PlanStep,
    RiskLevel,
    _safe_risk,
    _topological_sort,
)
from sales.prospecting import Lead, LeadDatabase


class ShortTermMemoryTests(unittest.TestCase):
    def test_set_get_and_expiry(self) -> None:
        m = ShortTermMemory(ttl=60)
        m.set("a", 1)
        self.assertEqual(m.get("a"), 1)
        m.set("b", 2, ttl=1)
        m._store["b"] = (2, time.time() - 1)
        self.assertIsNone(m.get("b"))
        self.assertNotIn("b", m.get_all())

    def test_capacity_evicts_oldest(self) -> None:
        m = ShortTermMemory(capacity=2)
        m.set("a", 1)
        m.set("b", 2)
        m.set("c", 3)
        self.assertIsNone(m.get("a"))
        self.assertEqual(m.get("c"), 3)

    def test_evict_expired_counts(self) -> None:
        m = ShortTermMemory()
        m.set("a", 1)
        m._store["a"] = (1, time.time() - 5)
        self.assertEqual(m.evict_expired(), 1)


class SqliteMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "m.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_episodic_store_and_search(self) -> None:
        s = EpisodicStore(self.db)
        s.open()
        s.store("1", "task", "compilar o projeto orion", tags=["build"], importance=0.9)
        s.store("2", "task", "comprar pão", importance=0.1)
        self.assertEqual([r["id"] for r in s.search_keyword("orion")], ["1"])
        self.assertEqual(len(s.search_recent()), 2)
        s.touch("1", success=True)
        s.close()

    def test_episodic_search_survives_hostile_fts_query(self) -> None:
        s = EpisodicStore(self.db)
        s.open()
        s.store("1", "task", "relatório de vendas")
        # sintaxe inválida de FTS5 não pode derrubar a busca
        self.assertIsInstance(s.search_fts('"unclosed AND ('), list)
        s.close()

    def test_longterm_preferences_roundtrip(self) -> None:
        s = LongTermStore(self.db)
        s.open()
        s.set_preference("idioma", "pt-BR")
        self.assertEqual(s.get_preference("idioma"), "pt-BR")
        self.assertIsNone(s.get_preference("nada"))
        s.close()


class LeadDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = LeadDatabase(Path(self.tmp.name) / "l.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _lead(self, i: str, **kw) -> Lead:
        base = dict(
            id=i,
            company_name=f"Empresa {i}",
            city="Feira de Santana",
            sector="tech",
            email=f"{i}@ex.com",
        )
        base.update(kw)
        lead = Lead(**base)
        lead.compute_score()
        return lead

    def test_save_new_then_update(self) -> None:
        lead = self._lead("a")
        self.assertTrue(self.db.save(lead))
        self.assertFalse(self.db.save(lead))

    def test_duplicate_detection_is_case_insensitive(self) -> None:
        self.db.save(self._lead("a", company_name="Acme Ltda"))
        self.assertTrue(self.db.is_duplicate("ACME LTDA", "feira"))
        self.assertFalse(self.db.is_duplicate("Outra", "feira"))

    def test_search_filters_and_sql_metacharacters(self) -> None:
        self.db.save(self._lead("a", sector="tech"))
        self.db.save(self._lead("b", sector="saúde"))
        self.assertEqual(len(self.db.search(sector="tech")), 1)
        # aspas e % não podem quebrar a consulta (é parametrizada)
        self.assertEqual(self.db.search(query="x'; DROP TABLE leads;--"), [])
        self.assertEqual(self.db.stats["total"], 2)

    def test_score_reflects_data_completeness(self) -> None:
        self.assertGreater(self._lead("a").score, Lead(id="z").compute_score())

    def test_update_status_and_export_csv(self) -> None:
        self.db.save(self._lead("a"))
        self.db.update_status("a", "contacted", "ligou")
        self.assertEqual(self.db.get("a").status, "contacted")
        out = Path(self.tmp.name) / "o.csv"
        self.assertEqual(self.db.export_csv(out, status="contacted"), 1)
        with open(out, encoding="utf-8") as f:
            self.assertEqual(list(csv.DictReader(f))[0]["status"], "contacted")


def _step(i: str, deps=(), risk=RiskLevel.SAFE) -> PlanStep:
    return PlanStep(id=i, name=i, tool="system.echo", depends_on=list(deps), risk_level=risk)


class PlannerTests(unittest.TestCase):
    def test_topological_order_respects_dependencies(self) -> None:
        order = [
            s.id for s in _topological_sort([_step("c", ["b"]), _step("b", ["a"]), _step("a")])
        ]
        self.assertEqual(order, ["a", "b", "c"])

    def test_cycle_is_detected(self) -> None:
        with self.assertRaises(ValueError):
            _topological_sort([_step("a", ["b"]), _step("b", ["a"])])

    def test_duplicate_dependency_is_not_a_cycle(self) -> None:
        order = _topological_sort([_step("a"), _step("b", ["a", "a"])])
        self.assertEqual([s.id for s in order], ["a", "b"])

    def test_unknown_risk_from_llm_becomes_high(self) -> None:
        self.assertEqual(_safe_risk("banana"), RiskLevel.HIGH)
        self.assertEqual(_safe_risk("LOW"), RiskLevel.LOW)

    def test_parse_plan_survives_bad_risk_and_computes_max(self) -> None:
        planner = GoalPlanner.__new__(GoalPlanner)
        plan = planner._parse_plan(
            {
                "steps": [
                    {"id": "a", "tool": "system.echo", "risk_level": "low"},
                    {"id": "b", "tool": "system.echo", "risk_level": "???", "depends_on": ["a"]},
                ]
            },
            "meta",
        )
        self.assertEqual(plan.max_risk, RiskLevel.HIGH)
        self.assertEqual(plan.step_count, 2)

    def test_validate_flags_unknown_dependency_and_long_timeout(self) -> None:
        planner = GoalPlanner.__new__(GoalPlanner)
        long = _step("a", ["zzz"])
        long.timeout_seconds = 999
        warnings = asyncio.run(planner._validate(ExecutionPlan(steps=[long])))
        self.assertTrue(any("unknown step" in w for w in warnings))
        self.assertTrue(any("timeout" in w for w in warnings))
        self.assertEqual(asyncio.run(planner._validate(ExecutionPlan())), ["Plan has no steps."])


class ExecutorTests(unittest.TestCase):
    def test_output_binding_resolution(self) -> None:
        b = OutputBindingContext()
        b.register("s1", {"x": 1})
        b.register("s2", "texto")
        self.assertEqual(b.resolve("${s1.output}"), {"x": 1})
        self.assertEqual(b.resolve("valor: ${s2.output}!"), "valor: texto!")
        self.assertEqual(b.resolve({"k": ["${s2.output}"]}), {"k": ["texto"]})
        self.assertIn("no output", b.resolve("a ${nope.output} b"))

    def test_batches_group_parallel_steps(self) -> None:
        pipe = ExecutionPipeline.__new__(ExecutionPipeline)
        batches = pipe._build_execution_batches([_step("a"), _step("b"), _step("c", ["a", "b"])])
        self.assertEqual([[s.id for s in b] for b in batches], [["a", "b"], ["c"]])

    def test_batches_do_not_loop_forever_on_cycle(self) -> None:
        pipe = ExecutionPipeline.__new__(ExecutionPipeline)
        batches = pipe._build_execution_batches([_step("a", ["b"]), _step("b", ["a"])])
        self.assertEqual(sum(len(b) for b in batches), 2)

    def test_high_risk_failure_blocks_plan(self) -> None:
        from executor.execution_pipeline import StepResult

        pipe = ExecutionPipeline.__new__(ExecutionPipeline)
        batch = [_step("a", risk=RiskLevel.HIGH), _step("b")]
        fail = lambda i: StepResult(step_id=i, tool="t", success=False)  # noqa: E731
        self.assertTrue(pipe._is_blocking_failure([fail("a")], batch))
        self.assertFalse(pipe._is_blocking_failure([fail("b")], batch))

    def test_rollback_only_uses_tools_that_exist(self) -> None:
        from tools.tool_registry import ToolRegistry

        ToolRegistry._instance = None
        reg = ToolRegistry.instance()
        asyncio.run(reg.initialize())
        from tools.desktop_tools import register_desktop_tools

        register_desktop_tools(reg)  # o boot registra estas junto das tools base
        try:
            for tool, (undo, _fn) in RollbackTracker.ROLLBACK_MAP.items():
                self.assertIsNotNone(reg.get(undo), f"{tool} → {undo} não existe")
            self.assertIsNotNone(reg.get("files.delete"))
        finally:
            ToolRegistry._instance = None

    def test_rollback_restores_overwritten_file_instead_of_deleting_it(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "x.txt"
            f.write_text("original", encoding="utf-8")
            t = RollbackTracker()
            snap = RollbackTracker.snapshot("files.write", {"path": str(f)})
            t.record("s", "files.write", {"path": str(f), "content": "novo"}, snap)
            self.assertEqual(
                t.get_rollback_steps(), [("files.write", {"path": str(f), "content": "original"})]
            )

    def test_rollback_deletes_file_that_did_not_exist(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "novo.txt"
            t = RollbackTracker()
            snap = RollbackTracker.snapshot("files.write", {"path": str(f)})
            t.record("s", "files.write", {"path": str(f)}, snap)
            self.assertEqual(t.get_rollback_steps(), [("files.delete", {"path": str(f)})])

    def test_rollback_without_snapshot_does_nothing_destructive(self) -> None:
        t = RollbackTracker()
        t.record("s", "files.write", {"path": "/tmp/x"}, None)
        self.assertEqual(t.get_rollback_steps(), [])


if __name__ == "__main__":
    unittest.main()
