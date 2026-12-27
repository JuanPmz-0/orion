"""
autonomy/scheduler.py — Agendador de Tarefas Recorrentes

Ponto 10: Autonomia de Longo Prazo — Scheduler

Permite que o Orion execute goals automaticamente:
  - Em intervalos fixos ("a cada 30 minutos")
  - Em horários específicos ("toda manhã às 8h")
  - Recorrência por dia da semana ("segundas e quartas às 9h")
  - Tarefas adiadas ("em 2 horas, verificar X")

Persistência: agenda salva em JSON, sobrevive a reinícios.
Integração: cada tarefa disparada chama engine.process(goal)
e o resultado é registrado no LearningEngine + memória.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from utils.logger import get_logger

logger = get_logger("orion.autonomy.scheduler")


@dataclass
class ScheduledTask:
    id: str
    goal: str
    schedule_type: str
    every_seconds: Optional[int] = None
    at_time: Optional[str] = None
    weekdays: list = field(default_factory=list)
    run_at: Optional[str] = None
    enabled: bool = True
    last_run: Optional[str] = None
    next_run: Optional[str] = None
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )
    run_count: int = 0
    tags: list = field(default_factory=list)

    def compute_next_run(self) -> datetime:
        now = datetime.now(timezone.utc).replace(tzinfo=None)

        if self.schedule_type == "interval":
            base = datetime.fromisoformat(self.last_run) if self.last_run else now
            return base + timedelta(seconds=self.every_seconds or 3600)

        if self.schedule_type == "once":
            return datetime.fromisoformat(self.run_at) if self.run_at else now

        if self.schedule_type in ("daily", "weekly"):
            hour, minute = map(int, (self.at_time or "08:00").split(":"))
            candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= now:
                candidate += timedelta(days=1)

            if self.schedule_type == "weekly" and self.weekdays:
                while candidate.weekday() not in self.weekdays:
                    candidate += timedelta(days=1)

            return candidate

        return now + timedelta(hours=1)


class TaskScheduler:
    """
    Agendador de tarefas recorrentes do Orion.

    Uso:
        scheduler = TaskScheduler(settings, engine)
        await scheduler.initialize()

        # Agendar tarefa recorrente
        scheduler.add_task(
            goal="verificar emails importantes",
            schedule_type="interval", every_seconds=1800,
        )

        # Agendar tarefa diária
        scheduler.add_task(
            goal="organizar downloads", schedule_type="daily", at_time="08:00",
        )

        scheduler.start()   # roda em background
    """

    def __init__(self, settings, engine, learning=None):
        self.settings = settings
        self.engine = engine
        self.learning = learning
        self._tasks: dict[str, ScheduledTask] = {}
        self._path = settings.memory.db_path.parent / "schedule.json"
        self._loop_task: Optional[asyncio.Task] = None
        self._running = False
        self._on_task_complete: Optional[Callable] = None

    async def initialize(self) -> None:
        await self._load()
        for task in self._tasks.values():
            if task.next_run is None:
                task.next_run = task.compute_next_run().isoformat()
        await self._save()
        logger.info(f"Scheduler: {len(self._tasks)} tarefa(s) carregada(s)")

    def add_task(
        self,
        goal: str,
        schedule_type: str = "interval",
        every_seconds: Optional[int] = None,
        at_time: Optional[str] = None,
        weekdays: Optional[list] = None,
        run_at: Optional[str] = None,
        tags: Optional[list] = None,
    ) -> str:
        import hashlib

        task_id = hashlib.sha256(
            f"{goal}:{schedule_type}:{datetime.now(timezone.utc).replace(tzinfo=None)}".encode()
        ).hexdigest()[:10]
        task = ScheduledTask(
            id=task_id,
            goal=goal,
            schedule_type=schedule_type,
            every_seconds=every_seconds,
            at_time=at_time,
            weekdays=weekdays or [],
            run_at=run_at,
            tags=tags or [],
        )
        task.next_run = task.compute_next_run().isoformat()
        self._tasks[task_id] = task
        asyncio.create_task(self._save())
        logger.info(f"Tarefa agendada: '{goal[:50]}' ({schedule_type}) → próxima: {task.next_run}")
        return task_id

    def remove_task(self, task_id: str) -> bool:
        if task_id in self._tasks:
            del self._tasks[task_id]
            asyncio.create_task(self._save())
            return True
        return False

    def enable_task(self, task_id: str, enabled: bool = True) -> bool:
        if task_id in self._tasks:
            self._tasks[task_id].enabled = enabled
            asyncio.create_task(self._save())
            return True
        return False

    def list_tasks(self) -> list[dict]:
        from dataclasses import asdict

        return [asdict(t) for t in self._tasks.values()]

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._loop_task = asyncio.create_task(self._run_loop(), name="orion.scheduler")
        logger.info("Scheduler iniciado")

    def stop(self) -> None:
        self._running = False
        if self._loop_task:
            self._loop_task.cancel()

    async def _run_loop(self) -> None:
        """Verifica tarefas pendentes a cada 30 segundos."""
        while self._running:
            try:
                await self._check_and_run()
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Scheduler loop: {e}")
                await asyncio.sleep(30)

    async def _check_and_run(self) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        to_run = []

        for task in self._tasks.values():
            if not task.enabled:
                continue
            if not task.next_run:
                continue
            try:
                next_run = datetime.fromisoformat(task.next_run)
            except Exception:
                continue
            if now >= next_run:
                to_run.append(task)

        for task in to_run:
            await self._execute_task(task)

    async def _execute_task(self, task: ScheduledTask) -> None:
        logger.info(f"Executando tarefa agendada: '{task.goal[:60]}'")
        try:
            ctx = await self.engine.process(task.goal)

            task.last_run = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            task.run_count += 1

            if task.schedule_type == "once":
                task.enabled = False
            else:
                task.next_run = task.compute_next_run().isoformat()

            if self.learning:
                results = getattr(ctx, "execution_results", [])
                await self.learning.record_execution(ctx, results)

            if self._on_task_complete:
                await self._on_task_complete(task, ctx)

            logger.info(
                f"Tarefa '{task.goal[:40]}' concluída "
                f"({'OK' if ctx.completed else 'falhou'}) "
                f"| próxima: {task.next_run or 'única'}"
            )

        except Exception as e:
            logger.error(f"Erro ao executar tarefa agendada '{task.goal[:40]}': {e}")
            task.next_run = task.compute_next_run().isoformat()

        await self._save()

    def set_on_complete_callback(self, callback: Callable) -> None:
        """Callback chamado após cada tarefa: async def cb(task, ctx)"""
        self._on_task_complete = callback

    async def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text())
            for d in data:
                task = ScheduledTask(**d)
                self._tasks[task.id] = task
        except Exception as e:
            logger.warning(f"Scheduler load: {e}")

    async def _save(self) -> None:
        from dataclasses import asdict

        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(
                json.dumps([asdict(t) for t in self._tasks.values()], indent=2, default=str)
            )
        except Exception as e:
            logger.warning(f"Scheduler save: {e}")

    async def shutdown(self) -> None:
        self.stop()
        await self._save()
        logger.info("Scheduler encerrado")
