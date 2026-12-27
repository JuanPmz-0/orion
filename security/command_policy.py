"""
Política e execução restrita de comandos de shell.

O que isto FAZ:
  - Só executa executáveis de uma allowlist (sem `shell=True`, sem metacaracteres).
  - Exige que o diretório de trabalho esteja dentro do workspace configurado.
  - Remove segredos (chaves de API, tokens, senhas) do ambiente do subprocesso.
  - Aplica limites de CPU, memória, tamanho de arquivo e nº de processos (POSIX).
  - Mata o grupo de processos inteiro no timeout e limita o tamanho da saída.

O que NÃO faz: isolamento de SO. `python`/`node` na allowlist ainda executam código
arbitrário com as permissões do usuário. Para isolamento real use container/VM.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

DEFAULT_ALLOWED_COMMANDS: tuple[str, ...] = (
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
)

_SHELL_META = re.compile(r"[;&|<>`$\n\r]|\$\(|\(|\)")
_SECRET_ENV = re.compile(
    r"(API[_-]?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE[_-]?KEY|AUTH|COOKIE|SESSION)",
    re.IGNORECASE,
)


class CommandNotAllowed(PermissionError):
    """Comando recusado pela política."""


def scrub_env(env: Optional[dict] = None) -> dict:
    """Cópia do ambiente sem variáveis com cara de segredo."""
    source = os.environ if env is None else env
    return {k: v for k, v in source.items() if not _SECRET_ENV.search(k)}


def is_secret_name(name: str) -> bool:
    return bool(_SECRET_ENV.search(name))


@dataclass
class CommandPolicy:
    allowed_commands: Iterable[str] = DEFAULT_ALLOWED_COMMANDS
    workspace: Optional[Path] = None
    allow_unrestricted_shell: bool = False
    max_output_bytes: int = 65_536
    max_memory_mb: int = 1024
    max_cpu_seconds: int = 60

    @classmethod
    def from_settings(cls, security_cfg) -> "CommandPolicy":
        return cls(
            allowed_commands=tuple(
                getattr(security_cfg, "allowed_commands", DEFAULT_ALLOWED_COMMANDS)
            ),
            workspace=Path(security_cfg.workspace_dir)
            if getattr(security_cfg, "workspace_dir", None)
            else None,
            allow_unrestricted_shell=getattr(security_cfg, "allow_unrestricted_shell", False),
            max_output_bytes=getattr(security_cfg, "command_max_output_bytes", 65_536),
            max_memory_mb=getattr(security_cfg, "command_max_memory_mb", 1024),
        )

    # ── validação ────────────────────────────────────────────────────────────
    def check_cwd(self, cwd: Optional[str | Path]) -> Optional[Path]:
        if self.allow_unrestricted_shell or self.workspace is None:
            return Path(cwd) if cwd else None
        root = Path(self.workspace).resolve()
        root.mkdir(parents=True, exist_ok=True)
        target = (Path(cwd) if cwd else root).resolve()
        if target != root and root not in target.parents:
            raise CommandNotAllowed(f"Diretório fora do workspace: {target}")
        return target

    def parse(self, command: str) -> list[str]:
        """Converte a string em argv, recusando shell e executáveis fora da allowlist."""
        if self.allow_unrestricted_shell:
            raise ValueError("modo irrestrito usa shell; não passa por parse()")
        if not command or not command.strip():
            raise CommandNotAllowed("Comando vazio")
        if _SHELL_META.search(command):
            raise CommandNotAllowed(
                "Metacaracteres de shell não são permitidos (; | & < > ` $ ( ))"
            )
        try:
            argv = shlex.split(command, posix=(os.name != "nt"))
        except ValueError as exc:
            raise CommandNotAllowed(f"Comando malformado: {exc}") from exc
        if not argv:
            raise CommandNotAllowed("Comando vazio")
        exe = os.path.basename(argv[0]).lower()
        exe = re.sub(r"\.(exe|cmd|bat)$", "", exe)
        allowed = {c.lower() for c in self.allowed_commands}
        if exe not in allowed:
            raise CommandNotAllowed(f"Executável não permitido: {argv[0]!r}")
        if os.path.dirname(argv[0]):
            raise CommandNotAllowed("Use o nome do executável, sem caminho")
        return argv

    # ── execução ─────────────────────────────────────────────────────────────
    def _preexec(self):
        if os.name != "posix":
            return None
        import resource

        mem = self.max_memory_mb * 1024 * 1024

        def limits() -> None:
            os.setsid()
            for res, val in (
                (resource.RLIMIT_CPU, self.max_cpu_seconds),
                (resource.RLIMIT_AS, mem),
                (resource.RLIMIT_FSIZE, 100 * 1024 * 1024),
                (resource.RLIMIT_NPROC, 256),
            ):
                try:
                    resource.setrlimit(res, (val, val))
                except (ValueError, OSError):
                    pass

        return limits

    async def run(
        self,
        command: str,
        cwd: Optional[str | Path] = None,
        timeout: float = 30,
        env: Optional[dict] = None,
    ) -> dict:
        """Executa `command` sob a política. Retorna dict com stdout/stderr/returncode."""
        t0 = time.monotonic()
        safe_env = scrub_env()
        if env:
            safe_env.update(scrub_env(env))
        workdir = self.check_cwd(cwd)

        if self.allow_unrestricted_shell:
            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=workdir,
                env=safe_env,
                preexec_fn=self._preexec(),
            )
        else:
            argv = self.parse(command)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=workdir,
                env=safe_env,
                preexec_fn=self._preexec(),
            )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            self._kill(proc)
            await proc.wait()
            return {
                "stdout": "",
                "stderr": f"Timeout após {timeout}s",
                "returncode": -1,
                "success": False,
                "timed_out": True,
                "duration_ms": (time.monotonic() - t0) * 1000,
            }

        cap = self.max_output_bytes
        return {
            "stdout": out[:cap].decode(errors="replace").strip(),
            "stderr": err[:cap].decode(errors="replace").strip(),
            "returncode": proc.returncode,
            "success": proc.returncode == 0,
            "truncated": len(out) > cap or len(err) > cap,
            "duration_ms": (time.monotonic() - t0) * 1000,
        }

    @staticmethod
    def _kill(proc) -> None:
        try:
            if os.name == "posix":
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        except (ProcessLookupError, PermissionError):
            pass
