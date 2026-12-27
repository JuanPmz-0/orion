"""
config/settings.py — Órion Global Configuration

Pydantic removido: usa dataclasses + validação nativa (sem dependência externa).
Compatibilidade total com a API pública existente — .llm, .memory, .security, etc.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

ROOT_DIR = Path(__file__).parent.parent


class AutonomyLevel(str, Enum):
    ASSISTED = "assisted"
    SEMI_AUTONOMOUS = "semi_autonomous"
    SUPERVISED = "supervised"
    ADVANCED = "advanced"


class LLMProvider(str, Enum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    OLLAMA = "ollama"
    LMSTUDIO = "lmstudio"
    GROQ = "groq"


class MemoryBackend(str, Enum):
    SQLITE = "sqlite"
    CHROMA = "chroma"
    HYBRID = "hybrid"


@dataclass
class LLMConfig:
    provider: LLMProvider = LLMProvider.ANTHROPIC
    model: str = "claude-opus-4-5"
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    temperature: float = 0.2
    max_tokens: int = 8192
    timeout_seconds: int = 60
    max_retries: int = 3
    reasoning_model: str = "claude-opus-4-5"
    fast_model: str = "claude-haiku-4-5"
    fallback_provider: Optional[LLMProvider] = None
    fallback_model: Optional[str] = None
    local_provider: LLMProvider = LLMProvider.OLLAMA
    local_model: str = "llama3.1:8b"


@dataclass
class MemoryConfig:
    backend: MemoryBackend = MemoryBackend.HYBRID
    db_path: Path = field(default_factory=lambda: ROOT_DIR / "data" / "memory.db")
    vector_db_path: Path = field(default_factory=lambda: ROOT_DIR / "data" / "vectors")
    short_term_ttl_seconds: int = 3600
    episodic_max_entries: int = 10_000
    semantic_embedding_model: str = "all-MiniLM-L6-v2"
    enable_auto_consolidation: bool = True
    consolidation_interval_minutes: int = 30


@dataclass
class SecurityConfig:
    autonomy_level: AutonomyLevel = AutonomyLevel.SUPERVISED
    require_confirmation_for: list = field(
        default_factory=lambda: [
            "sales.send_batch",
            "sales.followups",
            "system.format",
            "system.run_command",
            "code.run_command",
            "files.delete",
        ]
    )
    # ── Execução de comandos (ver security/command_policy.py) ────────────────
    allowed_commands: list = field(
        default_factory=lambda: [
            "python",
            "python3",
            "pytest",
            "pip",
            "git",
            "ls",
            "dir",
            "cat",
            "type",
            "echo",
            "pwd",
            "grep",
            "find",
            "head",
            "tail",
            "wc",
            "sort",
            "mkdir",
            "touch",
            "node",
            "npm",
            "npx",
            "cargo",
            "go",
            "dotnet",
            "javac",
            "java",
            "gcc",
            "g++",
            "make",
        ]
    )
    workspace_dir: Path = field(default_factory=lambda: ROOT_DIR / "workspace")
    allow_unrestricted_shell: bool = False  # True = volta ao shell livre (modo admin)
    command_max_output_bytes: int = 65_536
    command_max_memory_mb: int = 1024
    sandbox_enabled: bool = True
    audit_log_path: Path = field(default_factory=lambda: ROOT_DIR / "logs" / "audit.jsonl")
    max_consecutive_auto_actions: int = 10
    allow_internet_access: bool = True
    blocked_domains: list = field(default_factory=list)


@dataclass
class ObserverConfig:
    screenshot_interval_seconds: float = 0.0
    enable_ocr: bool = False
    enable_process_monitoring: bool = False
    enable_filesystem_watching: bool = False
    watched_paths: list = field(default_factory=list)
    screenshot_retention_count: int = 10


@dataclass
class ReasoningConfig:
    confidence_threshold: float = 0.5
    max_interpretation_retries: int = 2
    enable_uncertainty_detection: bool = True
    enable_bias_check: bool = False
    internal_trace_enabled: bool = True


@dataclass
class PlanningConfig:
    max_plan_depth: int = 5
    max_steps_per_plan: int = 20
    max_tool_calls_per_session: int = 50
    enable_parallel_steps: bool = True
    goal_persistence_enabled: bool = True
    goals_db_path: Path = field(default_factory=lambda: ROOT_DIR / "data" / "goals.json")
    replan_on_failure: bool = True
    max_replan_attempts: int = 2


@dataclass
class ReflectionConfig:
    reflection_enabled: bool = True
    reflect_on_every_cycle: bool = False
    reflect_on_failure: bool = True
    hallucination_check_enabled: bool = False
    min_confidence_to_skip_reflection: float = 0.9
    lesson_importance_threshold: float = 0.6


@dataclass
class ExecutionConfig:
    retry_failed_actions: bool = True
    max_action_retries: int = 2
    action_timeout_seconds: int = 30
    rollback_on_partial_failure: bool = True
    sandbox_filesystem_writes: bool = True
    circuit_breaker_threshold: int = 3
    parallel_batch_size: int = 5


@dataclass
class MemoryRankingConfig:
    decay_rate_per_day: float = 0.02
    recurrence_boost: float = 0.1
    success_correlation_boost: float = 0.15
    emotional_weight: float = 0.1
    min_importance_to_keep: float = 0.05
    compression_enabled: bool = True
    compression_threshold: int = 5
    hybrid_retrieval_enabled: bool = True


@dataclass
class ConnectorPlatformConfig:
    """Config de uma plataforma de mensagens."""

    enabled: bool = False
    token: str = ""
    phone_number_id: str = ""
    ig_account_id: str = ""
    verify_token: str = "orion-verify"
    webhook_port: int = 7075
    allowed_users: list = field(default_factory=list)
    parse_mode: str = ""
    polling_timeout: int = 30


@dataclass
class ConnectorsConfig:
    """Configuração de conectores externos (WhatsApp/Telegram/Instagram)."""

    telegram: ConnectorPlatformConfig = field(default_factory=ConnectorPlatformConfig)
    whatsapp: ConnectorPlatformConfig = field(default_factory=ConnectorPlatformConfig)
    instagram: ConnectorPlatformConfig = field(default_factory=ConnectorPlatformConfig)


@dataclass
class ApiConfig:
    """Ponto 9: configuração dos servidores REST/WS para acesso mobile/remoto."""

    enable_rest: bool = True
    enable_ws: bool = True
    host: str = "127.0.0.1"
    rest_port: int = 7070
    ws_port: int = 7071
    token: Optional[str] = None
    cors_origins: list = field(default_factory=list)  # [] = sem CORS; ["*"] só se quiser
    max_body_bytes: int = 1_000_000
    rate_limit_per_minute: int = 120
    auth_failures_per_minute: int = 10
    tls_cert: Optional[str] = None
    tls_key: Optional[str] = None


@dataclass
class OrionSettings:
    version: str = "0.3.0"
    environment: str = "development"
    debug: bool = False

    llm: LLMConfig = field(default_factory=LLMConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    observer: ObserverConfig = field(default_factory=ObserverConfig)
    reasoning: ReasoningConfig = field(default_factory=ReasoningConfig)
    planning: PlanningConfig = field(default_factory=PlanningConfig)
    reflection: ReflectionConfig = field(default_factory=ReflectionConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    memory_ranking: MemoryRankingConfig = field(default_factory=MemoryRankingConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    connectors: ConnectorsConfig = field(default_factory=ConnectorsConfig)

    @property
    def autonomy_level(self) -> AutonomyLevel:
        return self.security.autonomy_level

    @classmethod
    def load(cls, config_path: Optional[Path] = None) -> "OrionSettings":
        """
        Load with priority: orion.yaml → env vars → defaults.
        Backward-compatible: returns same attribute structure as before.
        """
        import yaml

        base = cls()

        yaml_path = config_path or ROOT_DIR / "config" / "orion.yaml"
        if yaml_path.exists():
            with open(yaml_path) as f:
                overrides = yaml.safe_load(f) or {}
            _apply_overrides(base, overrides)

        if key := os.getenv("ANTHROPIC_API_KEY"):
            base.llm.api_key = key
        if key := os.getenv("OPENAI_API_KEY"):
            if base.llm.provider == LLMProvider.OPENAI:
                base.llm.api_key = key
        if level := os.getenv("ORION_AUTONOMY_LEVEL"):
            base.security.autonomy_level = AutonomyLevel(level)
        if debug := os.getenv("ORION_DEBUG"):
            base.debug = debug.lower() in ("1", "true", "yes")

        base.memory.db_path.parent.mkdir(parents=True, exist_ok=True)
        base.memory.vector_db_path.mkdir(parents=True, exist_ok=True)
        base.security.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        base.planning.goals_db_path.parent.mkdir(parents=True, exist_ok=True)

        return base

    def model_dump(self) -> dict:
        """Compatibility shim for code that called .model_dump()"""
        import dataclasses

        return dataclasses.asdict(self)


def _apply_overrides(settings: OrionSettings, overrides: dict) -> None:
    """Recursively apply YAML overrides to settings dataclass."""
    section_map = {
        "llm": ("llm", LLMConfig),
        "memory": ("memory", MemoryConfig),
        "security": ("security", SecurityConfig),
        "observer": ("observer", ObserverConfig),
        "reasoning": ("reasoning", ReasoningConfig),
        "planning": ("planning", PlanningConfig),
        "reflection": ("reflection", ReflectionConfig),
        "execution": ("execution", ExecutionConfig),
        "memory_ranking": ("memory_ranking", MemoryRankingConfig),
        "api": ("api", ApiConfig),
        "connectors": ("connectors", ConnectorsConfig),
    }
    for key, value in overrides.items():
        if key in section_map:
            attr_name, cls = section_map[key]
            sub = getattr(settings, attr_name)
            if isinstance(value, dict):
                for k, v in value.items():
                    if hasattr(sub, k):
                        current = getattr(sub, k)
                        if isinstance(current, Enum):
                            setattr(sub, k, type(current)(v))
                        elif isinstance(current, Path):
                            p = Path(v).expanduser()
                            if not p.is_absolute():
                                p = ROOT_DIR / p
                            setattr(sub, k, p)
                        elif (
                            isinstance(current, list) and all(isinstance(x, Path) for x in current)
                            if current
                            else k == "watched_paths"
                        ):
                            paths = []
                            for item in v:
                                p = Path(str(item)).expanduser()
                                if not p.is_absolute():
                                    p = ROOT_DIR / p
                                paths.append(p)
                            setattr(sub, k, paths)
                        else:
                            setattr(sub, k, v)
        elif hasattr(settings, key):
            setattr(settings, key, value)
