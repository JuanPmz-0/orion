# ÓRION — Cognitive Operating System

> **An autonomous AGI framework built for real, persistent, local operation.**  
> Not a chatbot. Not a script runner. A cognitive system that observes, plans, executes, and learns.

---

## Architecture Overview

```
┌─────────────────────────────────────────────────────────────────────────┐
│                        HUMAN INPUT (CLI / API)                          │
└─────────────────────────────────┬───────────────────────────────────────┘
                                  │
┌─────────────────────────────────▼───────────────────────────────────────┐
│                      COGNITIVE ENGINE (core/)                           │
│                                                                         │
│  INPUT → INTERPRET → PLAN → [CONFIRM?] → EXECUTE → REFLECT → STORE    │
│                                                                         │
│  ┌──────────┐  ┌──────────┐  ┌──────────┐  ┌──────────┐              │
│  │ LLM      │  │ Intent   │  │ Context  │  │Reflection│              │
│  │ Adapter  │  │ Parser   │  │ Tracker  │  │ Engine   │              │
│  └──────────┘  └──────────┘  └──────────┘  └──────────┘              │
└──────┬──────────────┬─────────────┬────────────────┬───────────────────┘
       │              │             │                │
┌──────▼──────┐ ┌─────▼──────┐ ┌──▼────────┐ ┌────▼──────────────────────┐
│   MEMORY    │ │  OBSERVER  │ │ SECURITY  │ │    EXECUTION PIPELINE     │
│  MANAGER   │ │            │ │ MANAGER   │ │                           │
│             │ │            │ │           │ │  Plan → Gate → Dispatch  │
│ Short-term  │ │ OS Snapshot│ │ Autonomy  │ │  → Retry → Rollback      │
│ Episodic    │ │ Processes  │ │ Levels    │ │                           │
│ Semantic    │ │ Screenshot │ │ Audit Log │ │  ┌────────────────────┐  │
│ Long-term   │ │ OCR        │ │ Circuit   │ │  │   TOOL REGISTRY    │  │
│             │ │ Filesystem │ │ Breaker   │ │  │                    │  │
│ SQLite      │ │ Clipboard  │ │ Sandbox   │ │  │ system.* files.*  │  │
│ ChromaDB    │ │ Network    │ │           │ │  │ browser.* input.* │  │
│ In-memory   │ │            │ │           │ │  │ network.* apps.*  │  │
└─────────────┘ └────────────┘ └───────────┘ │  └────────────────────┘  │
                                              └───────────────────────────┘
```

---

## Module Reference

| Module | File | Responsibility |
|--------|------|----------------|
| **CognitiveEngine** | `core/cognition/cognitive_engine.py` | Orchestrates the full reasoning loop |
| **LLMAdapter** | `core/cognition/llm_adapter.py` | Abstracts over all LLM providers |
| **MemoryManager** | `memory/memory_manager.py` | Multi-tier memory (short/episodic/semantic/long) |
| **SystemObserver** | `observer/system_observer.py` | Environmental awareness & event stream |
| **GoalPlanner** | `planner/goal_planner.py` | Goal decomposition & plan generation |
| **SecurityManager** | `security/security_manager.py` | Autonomy control, audit, circuit breaker |
| **ExecutionPipeline** | `executor/execution_pipeline.py` | Plan execution with retry & rollback |
| **ToolRegistry** | `tools/tool_registry.py` | All tool definitions & dispatcher |
| **CLIInterface** | `api/cli/interface.py` | Human entry point & REPL |
| **OrionSettings** | `config/settings.py` | Centralized, typed configuration |

---

## Quick Start

### 1. Install

```bash
git clone <repo> && cd orion

# Minimum install
pip install -e ".[recommended]"

# Full install (includes UI automation, OCR, browser control)
pip install -e ".[all]"

# Development
pip install -e ".[dev]"
```

### 2. Configure

```bash
cp config/orion.example.yaml config/orion.yaml
# Edit config/orion.yaml

# Set your API key
export ANTHROPIC_API_KEY="sk-ant-..."

# Or use a local model (zero cost, offline)
# Set provider: ollama in orion.yaml, then:
# ollama pull llama3.1:8b
```

### 3. Run

```bash
python main.py

# Or with environment overrides:
ORION_AUTONOMY_LEVEL=supervised python main.py
ORION_LOG_LEVEL=DEBUG python main.py
```

---

## Autonomy Levels

| Level | Description | Auto-approves |
|-------|-------------|---------------|
| `assisted` | Every action confirmed by human | Nothing |
| `semi_autonomous` | Low-risk auto, medium/high confirm | safe, low |
| `supervised` | Most actions auto, destructive confirm | safe, low, medium |
| `advanced` | Near-full autonomy, critical confirm | safe, low, medium, high |

Change at runtime:
```
▶ /level supervised
```

---

## Tool Categories

| Category | Risk | Examples |
|----------|------|---------|
| `system.*` | safe–high | info, echo, run_command, env |
| `files.*` | safe–high | read, write, list, search, copy, move, delete |
| `browser.*` | safe–low | search, fetch, open |
| `input.*` | medium | type, hotkey, click |
| `apps.*` | medium | open, list_running |
| `network.*` | medium–high | request, download |
| `memory.*` | safe | recall, store, search |
| `observer.*` | safe | snapshot, processes |

---

## Adding Custom Tools

```python
from tools.tool_registry import ToolRegistry, ToolDefinition

registry = ToolRegistry.instance()


async def my_tool(param: str) -> dict:
    # Your implementation
    return {"result": param.upper()}


registry.register(
    ToolDefinition(
        name="custom.my_tool",
        description="Does something useful",
        handler=my_tool,
        risk_level="safe",
    )
)
```

---

## Directory Structure

```
orion/
├── main.py                          # Bootstrap & entry point
├── pyproject.toml                   # Dependencies & build config
├── config/
│   ├── settings.py                  # Typed configuration (Pydantic)
│   └── orion.example.yaml           # Default config template
├── core/
│   └── cognition/
│       ├── cognitive_engine.py      # Main reasoning loop
│       └── llm_adapter.py           # Multi-provider LLM abstraction
├── memory/
│   └── memory_manager.py            # Short/episodic/semantic/long-term
├── observer/
│   └── system_observer.py           # Environmental awareness
├── planner/
│   └── goal_planner.py              # Goal decomposition & planning
├── security/
│   └── security_manager.py          # Autonomy control & audit
├── executor/
│   └── execution_pipeline.py        # Plan execution engine
├── tools/
│   └── tool_registry.py             # All tools + dispatcher
├── api/
│   └── cli/
│       └── interface.py             # CLI / REPL interface
├── utils/
│   └── logger.py                    # Structured logging
├── data/                            # Runtime data (gitignored)
│   ├── memory.db                    # SQLite memory store
│   └── vectors/                     # ChromaDB vector store
└── logs/
    ├── orion.jsonl                  # Structured application log
    └── audit.jsonl                  # Security audit trail
```

---

## Roadmap

- [ ] **v0.1** — Core cognitive loop + CLI (current)
- [ ] **v0.2** — Playwright browser automation + full web agent
- [ ] **v0.3** — REST API + WebSocket streaming interface
- [ ] **v0.4** — Self-hosted embedding model + full offline mode
- [ ] **v0.5** — Multi-agent orchestration (Orion spawning sub-agents)
- [ ] **v0.6** — GUI dashboard (Tauri/Electron)
- [ ] **v1.0** — Production-hardened, plugin ecosystem

---

## Security Notes

- **Audit log** is append-only at `logs/audit.jsonl`. Every tool call is recorded.
- **Sandbox mode** (default: on) redirects all filesystem writes to `/tmp/orion_sandbox/` during development.
- **Circuit breaker** forces confirmation after N consecutive autonomous actions.
- **Critical actions** (format, delete_recursive, reboot) require confirmation at ALL autonomy levels.
- Never commit `config/orion.yaml` — it may contain API keys.
- **Privacy defaults:** process monitoring, OCR and filesystem watching are disabled until explicitly enabled in `orion.yaml`. Never add a broad path such as the home directory unless that monitoring is intended.

> Status: this is an experimental local agent. Review its configuration and keep
> sandbox mode enabled before granting it access to personal files or accounts.
