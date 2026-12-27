"""
learning/learning_engine.py — Motor de Aprendizado Contínuo v2

Ponto 4: Ciclo completo de aprendizado
  Observação → Registro → Avaliação → Aprendizado → Reutilização

Novo nesta versão:
  - Cache de respostas LLM (economiza tokens e acelera respostas repetidas)
  - Failure patterns (aprende o que falhou e como evitar)
  - Skill composition (combina skills simples em compostas)
  - Detecção automática de padrões por frequência
  - Avoidance strategy gerada automaticamente
"""

from __future__ import annotations
import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional
from utils.logger import get_logger

logger = get_logger("orion.learning")


@dataclass
class Skill:
    id: str
    name: str
    trigger_patterns: list
    steps: list
    success_count: int = 0
    fail_count: int = 0
    last_used: str = ""
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )
    confidence: float = 0.5
    tags: list = field(default_factory=list)
    context_required: dict = field(default_factory=dict)
    parent_skills: list = field(default_factory=list)

    @property
    def success_rate(self) -> float:
        total = self.success_count + self.fail_count
        return self.success_count / total if total > 0 else 0.0

    @property
    def is_reliable(self) -> bool:
        return self.success_rate >= 0.75 and self.success_count >= 3


_SCHEMA = """
CREATE TABLE IF NOT EXISTS skills (
    id TEXT PRIMARY KEY, name TEXT NOT NULL,
    trigger_patterns TEXT DEFAULT '[]', steps TEXT DEFAULT '[]',
    success_count INTEGER DEFAULT 0, fail_count INTEGER DEFAULT 0,
    last_used TEXT DEFAULT '', created_at TEXT NOT NULL,
    confidence REAL DEFAULT 0.5, tags TEXT DEFAULT '[]',
    context_required TEXT DEFAULT '{}', parent_skills TEXT DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_skills_conf ON skills(confidence DESC);

CREATE TABLE IF NOT EXISTS reinforcement_log (
    id TEXT PRIMARY KEY, action TEXT, inputs_hash TEXT,
    success INTEGER, duration_ms REAL, context_tags TEXT, timestamp TEXT
);
CREATE TABLE IF NOT EXISTS action_stats (
    action TEXT PRIMARY KEY, total_calls INTEGER DEFAULT 0,
    success_calls INTEGER DEFAULT 0, avg_duration_ms REAL DEFAULT 0,
    last_failure TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS failure_patterns (
    id TEXT PRIMARY KEY, tool TEXT, error_signature TEXT,
    error_message TEXT, context_tags TEXT DEFAULT '[]',
    occurrences INTEGER DEFAULT 1, last_seen TEXT,
    avoidance_strategy TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_fp_tool ON failure_patterns(tool);
CREATE TABLE IF NOT EXISTS behavioral_patterns (
    id TEXT PRIMARY KEY, pattern_key TEXT UNIQUE NOT NULL,
    pattern_val TEXT NOT NULL, frequency INTEGER DEFAULT 1,
    confidence REAL DEFAULT 0.5, last_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_cache (
    key TEXT PRIMARY KEY, response TEXT NOT NULL,
    model TEXT DEFAULT '', created_at TEXT NOT NULL,
    hit_count INTEGER DEFAULT 0
);
"""


class LearningEngine:
    MIN_REPETITIONS_TO_SKILL = 3
    LLM_CACHE_TTL_HOURS = 24

    def __init__(self, settings, memory=None):
        self.settings = settings
        self.memory = memory
        self._conn: Optional[sqlite3.Connection] = None
        self._pending: dict[str, list] = {}

    async def initialize(self) -> None:
        db_path = self.settings.memory.db_path
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        n = self._conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0]
        logger.info(f"Learning engine initialized | {n} skills")

    def cache_get(self, prompt_hash: str) -> Optional[str]:
        """Retorna resposta cacheada se dentro do TTL."""
        row = self._conn.execute(
            "SELECT response, created_at FROM llm_cache WHERE key=?", (prompt_hash,)
        ).fetchone()
        if not row:
            return None
        created = datetime.fromisoformat(row["created_at"])
        if datetime.now(timezone.utc).replace(tzinfo=None) - created > timedelta(
            hours=self.LLM_CACHE_TTL_HOURS
        ):
            self._conn.execute("DELETE FROM llm_cache WHERE key=?", (prompt_hash,))
            self._conn.commit()
            return None
        self._conn.execute("UPDATE llm_cache SET hit_count=hit_count+1 WHERE key=?", (prompt_hash,))
        self._conn.commit()
        return row["response"]

    def cache_set(self, prompt_hash: str, response: str, model: str = "") -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO llm_cache(key,response,model,created_at) VALUES(?,?,?,?)",
            (
                prompt_hash,
                response,
                model,
                datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            ),
        )
        self._conn.commit()

    def make_cache_key(self, system: str, user: str, model: str) -> str:
        return hashlib.sha256(f"{model}:{system[:200]}:{user[:500]}".encode()).hexdigest()

    async def find_skill(self, user_input: str) -> Optional[Skill]:
        rows = self._conn.execute(
            "SELECT * FROM skills WHERE confidence>0.3 ORDER BY confidence DESC LIMIT 50"
        ).fetchall()
        text_lower = user_input.lower()
        for row in rows:
            patterns = json.loads(row["trigger_patterns"] or "[]")
            if any(p.lower() in text_lower for p in patterns):
                s = self._row_to_skill(row)
                if s.is_reliable:
                    logger.info(f"Skill: '{s.name}' ({s.confidence:.0%})")
                    return s
        return None

    def skill_to_plan_steps(self, skill: Skill) -> list[dict]:
        return skill.steps

    async def record_execution(self, ctx, results: list[dict]) -> None:
        if not results:
            return
        intent = getattr(ctx, "interpreted_intent", {}) or {}
        goal = intent.get("primary_goal", "")
        g_type = intent.get("intent_type", "task")

        for r in results:
            action = r.get("tool", r.get("action", ""))
            success = r.get("success", False)
            dur_ms = r.get("duration_ms", 0.0)
            if not action:
                continue
            rec_id = hashlib.sha256(f"{action}:{time.time()}".encode()).hexdigest()[:16]
            self._conn.execute(
                "INSERT OR IGNORE INTO reinforcement_log"
                "(id,action,inputs_hash,success,duration_ms,context_tags,timestamp)"
                " VALUES(?,?,?,?,?,?,?)",
                (
                    rec_id,
                    action,
                    "0",
                    1 if success else 0,
                    dur_ms,
                    json.dumps([g_type]),
                    datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                ),
            )
            self._conn.execute(
                "INSERT INTO action_stats(action,total_calls,success_calls,avg_duration_ms)"
                " VALUES(?,1,?,?) ON CONFLICT(action) DO UPDATE SET"
                " total_calls=total_calls+1,"
                " success_calls=success_calls+?,"
                " avg_duration_ms=(avg_duration_ms*(total_calls-1)+?)/total_calls",
                (action, 1 if success else 0, dur_ms, 1 if success else 0, dur_ms),
            )
            if not success and r.get("error"):
                await self._record_failure(action, r["error"], [g_type])

        self._conn.commit()
        sr = sum(1 for r in results if r.get("success")) / len(results)
        if sr >= 0.8 and goal:
            await self._maybe_promote(goal, results)

    async def _record_failure(self, tool: str, error: str, tags: list) -> None:
        sig = hashlib.sha256(f"{tool}:{error[:100]}".encode()).hexdigest()[:12]
        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        self._conn.execute(
            "INSERT INTO failure_patterns(id,tool,error_signature,error_message,"
            "context_tags,last_seen) VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(id) DO UPDATE SET occurrences=occurrences+1, last_seen=?",
            (sig, tool, sig, error[:300], json.dumps(tags), now, now),
        )
        self._conn.commit()

    def get_failure_patterns(self, tool: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM failure_patterns WHERE tool=? ORDER BY occurrences DESC LIMIT 3", (tool,)
        ).fetchall()
        return [dict(r) for r in rows]

    async def learn_skill_from_execution(
        self,
        name: str,
        trigger_patterns: list,
        steps: list,
        success: bool = True,
        tags: list = None,
    ) -> Skill:
        sid = hashlib.sha256(name.encode()).hexdigest()[:12]
        skill = Skill(
            id=sid,
            name=name,
            trigger_patterns=trigger_patterns,
            steps=steps,
            success_count=1 if success else 0,
            fail_count=0 if success else 1,
            confidence=0.6 if success else 0.3,
            tags=tags or [],
        )
        self._save(skill)
        logger.info(f"Skill: '{name}' ({len(steps)} passos)")
        if self.memory:
            await self.memory.store_semantic(
                content=f"Skill: {name}. Passos: {', '.join(s.get('name', '?') for s in steps[:5])}",
                tags=["skill", "procedural"] + (tags or []),
            )
        return skill

    async def compose_skills(
        self, skill_ids: list, new_name: str, triggers: list
    ) -> Optional[Skill]:
        """Combina múltiplas skills em uma skill composta."""
        steps = []
        for sid in skill_ids:
            row = self._conn.execute("SELECT steps FROM skills WHERE id=?", (sid,)).fetchone()
            if row:
                steps.extend(json.loads(row["steps"] or "[]"))
        if not steps:
            return None
        return await self.learn_skill_from_execution(
            name=new_name,
            trigger_patterns=triggers,
            steps=steps,
            tags=["composed"],
        )

    async def report_skill_outcome(self, skill_id: str, success: bool) -> None:
        if success:
            self._conn.execute(
                "UPDATE skills SET success_count=success_count+1,"
                "confidence=MIN(1.0,confidence+0.05),last_used=? WHERE id=?",
                (datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), skill_id),
            )
        else:
            self._conn.execute(
                "UPDATE skills SET fail_count=fail_count+1,"
                "confidence=MAX(0.1,confidence-0.1),last_used=? WHERE id=?",
                (datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), skill_id),
            )
        self._conn.commit()

    async def learn_preference(self, key: str, value: str, confidence: float = 0.7) -> None:
        pid = hashlib.sha256(key.encode()).hexdigest()[:12]
        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        self._conn.execute(
            "INSERT INTO behavioral_patterns(id,pattern_key,pattern_val,confidence,last_seen)"
            " VALUES(?,?,?,?,?) ON CONFLICT(pattern_key) DO UPDATE SET"
            " frequency=frequency+1,confidence=MIN(0.99,confidence+0.05),"
            " last_seen=?,pattern_val=?",
            (pid, key, value, confidence, now, now, value),
        )
        self._conn.commit()
        if self.memory:
            self.memory.set_preference(key, value, confidence=confidence, source="learning")

    def get_preference(self, key: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT pattern_val FROM behavioral_patterns WHERE pattern_key=? AND confidence>0.4",
            (key,),
        ).fetchone()
        return row["pattern_val"] if row else None

    def get_action_reliability(self, action: str) -> float:
        row = self._conn.execute(
            "SELECT success_calls, total_calls FROM action_stats WHERE action=?", (action,)
        ).fetchone()
        if not row or row["total_calls"] == 0:
            return 0.75
        return row["success_calls"] / row["total_calls"]

    def get_all_skills_summary(self) -> str:
        rows = self._conn.execute(
            "SELECT * FROM skills WHERE confidence>0.5 ORDER BY confidence DESC LIMIT 15"
        ).fetchall()
        if not rows:
            return "Nenhuma skill aprendida ainda."
        lines = ["Skills disponíveis:"]
        for r in rows:
            pts = json.loads(r["trigger_patterns"] or "[]")
            st = json.loads(r["steps"] or "[]")
            lines.append(
                f"  '{r['name']}': [{', '.join(pts[:3])}] ({len(st)} passos, {r['confidence']:.0%})"
            )
        return "\n".join(lines)

    async def _maybe_promote(self, goal: str, results: list) -> None:
        key = goal[:60].lower().strip()
        self._pending.setdefault(key, []).append(results)
        if len(self._pending[key]) >= self.MIN_REPETITIONS_TO_SKILL:
            steps = [
                {"tool": r.get("tool", ""), "name": r.get("tool", ""), "inputs": {}}
                for r in results
                if r.get("success") and r.get("tool")
            ]
            if steps:
                triggers = self._extract_triggers(goal)
                await self.learn_skill_from_execution(
                    name=f"Auto: {goal[:40]}",
                    trigger_patterns=triggers,
                    steps=steps,
                    tags=["auto_learned"],
                )
                del self._pending[key]

    def _extract_triggers(self, goal: str) -> list:
        import re

        stops = {"o", "a", "os", "as", "e", "de", "do", "da", "para", "no", "na", "em"}
        words = re.findall(r"\b\w{3,}\b", goal.lower())
        return list(set([w for w in words if w not in stops][:5]) | {goal[:40]})

    def _save(self, skill: Skill) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO skills(id,name,trigger_patterns,steps,"
            "success_count,fail_count,last_used,created_at,confidence,tags,"
            "context_required,parent_skills) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                skill.id,
                skill.name,
                json.dumps(skill.trigger_patterns),
                json.dumps(skill.steps),
                skill.success_count,
                skill.fail_count,
                skill.last_used,
                skill.created_at,
                skill.confidence,
                json.dumps(skill.tags),
                json.dumps(skill.context_required),
                json.dumps(skill.parent_skills),
            ),
        )
        self._conn.commit()

    def _row_to_skill(self, row) -> Skill:
        return Skill(
            id=row["id"],
            name=row["name"],
            trigger_patterns=json.loads(row["trigger_patterns"] or "[]"),
            steps=json.loads(row["steps"] or "[]"),
            success_count=row["success_count"],
            fail_count=row["fail_count"],
            last_used=row["last_used"] or "",
            created_at=row["created_at"],
            confidence=row["confidence"],
            tags=json.loads(row["tags"] or "[]"),
        )

    async def shutdown(self) -> None:
        if self._conn:
            self._conn.close()
        logger.info("Learning engine shutdown")

    @property
    def stats(self) -> dict:
        return {
            "total_skills": self._conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0],
            "reliable_skills": self._conn.execute(
                "SELECT COUNT(*) FROM skills WHERE confidence>=0.75 AND success_count>=3"
            ).fetchone()[0],
            "failure_patterns": self._conn.execute(
                "SELECT COUNT(*) FROM failure_patterns"
            ).fetchone()[0],
            "llm_cache_entries": self._conn.execute("SELECT COUNT(*) FROM llm_cache").fetchone()[0],
        }
