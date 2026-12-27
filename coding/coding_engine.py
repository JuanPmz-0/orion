"""
coding/coding_engine.py — Motor de Coding do Órion v2

Ponto 1 do Roadmap v2: Coding Avançado

Capacidades:
  - Geração de código em qualquer linguagem via LLM
  - Edição cirúrgica de arquivos (find/replace por função/bloco, não sobrescrever)
  - Loop write → run → read error → fix (até N tentativas)
  - Análise estruturada de erros (Python, JS, C/C++, C#, Rust, Go, Java)
  - Navegação de projeto (árvore de arquivos, leitura de dependências)
  - Execução isolada com timeout e captura de stdout/stderr
  - Integração com VS Code (abrir arquivo, ir para linha, abrir terminal integrado)
  - Histórico de sessão de coding com rollback por arquivo
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import platform
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from utils.logger import get_logger

logger = get_logger("orion.coding")


LANG_MAP: dict[str, dict] = {
    ".py": {"lang": "python", "runner": ["python", "{file}"], "compiler": None},
    ".js": {"lang": "javascript", "runner": ["node", "{file}"], "compiler": None},
    ".ts": {
        "lang": "typescript",
        "runner": ["npx", "ts-node", "{file}"],
        "compiler": ["tsc", "{file}"],
    },
    ".c": {"lang": "c", "runner": ["{exe}"], "compiler": ["gcc", "{file}", "-o", "{exe}", "-Wall"]},
    ".cpp": {
        "lang": "cpp",
        "runner": ["{exe}"],
        "compiler": ["g++", "{file}", "-o", "{exe}", "-std=c++17", "-Wall"],
    },
    ".cs": {
        "lang": "csharp",
        "runner": ["dotnet", "run", "--project", "{dir}"],
        "compiler": ["dotnet", "build", "{dir}"],
    },
    ".rs": {
        "lang": "rust",
        "runner": ["cargo", "run", "--manifest-path", "{dir}/Cargo.toml"],
        "compiler": ["cargo", "build", "--manifest-path", "{dir}/Cargo.toml"],
    },
    ".go": {"lang": "go", "runner": ["go", "run", "{file}"], "compiler": ["go", "build", "{file}"]},
    ".java": {"lang": "java", "runner": ["java", "{class}"], "compiler": ["javac", "{file}"]},
    ".sh": {"lang": "bash", "runner": ["bash", "{file}"], "compiler": None},
    ".ps1": {"lang": "powershell", "runner": ["powershell", "-File", "{file}"], "compiler": None},
    ".rb": {"lang": "ruby", "runner": ["ruby", "{file}"], "compiler": None},
    ".php": {"lang": "php", "runner": ["php", "{file}"], "compiler": None},
    ".lua": {"lang": "lua", "runner": ["lua", "{file}"], "compiler": None},
    ".r": {"lang": "r", "runner": ["Rscript", "{file}"], "compiler": None},
}

ERROR_PATTERNS: dict[str, list[str]] = {
    "python": [
        r"(?P<type>\w+Error|Exception): (?P<msg>.+)",
        r'File "(?P<file>.+)", line (?P<line>\d+)',
        r"SyntaxError: (?P<msg>.+)",
    ],
    "javascript": [
        r"(?P<type>\w+Error): (?P<msg>.+)",
        r"at .+:(?P<line>\d+):(?P<col>\d+)",
    ],
    "c": [r"(?P<file>.+):(?P<line>\d+):\d+: (?P<type>error|warning): (?P<msg>.+)"],
    "cpp": [r"(?P<file>.+):(?P<line>\d+):\d+: (?P<type>error|warning): (?P<msg>.+)"],
    "csharp": [r"(?P<file>.+)\((?P<line>\d+),\d+\): (?P<type>error|warning) CS\d+: (?P<msg>.+)"],
    "rust": [r"error(?:\[E\d+\])?: (?P<msg>.+)", r"\s+--> (?P<file>.+):(?P<line>\d+):"],
    "go": [r"(?P<file>.+):(?P<line>\d+):\d+: (?P<msg>.+)"],
    "java": [r"(?P<file>.+):(?P<line>\d+): error: (?P<msg>.+)"],
}


@dataclass
class RunResult:
    success: bool
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0
    duration_ms: float = 0.0
    error_summary: str = ""
    error_line: Optional[int] = None
    error_file: Optional[str] = None
    language: str = ""

    @property
    def output(self) -> str:
        return self.stdout or self.stderr

    def __str__(self) -> str:
        if self.success:
            return f"OK ({self.duration_ms:.0f}ms)\n{self.stdout[:500]}"
        return f"ERRO (exit {self.exit_code})\n{self.error_summary or self.stderr[:500]}"


@dataclass
class EditResult:
    success: bool
    file: str = ""
    changes: int = 0
    backup_path: str = ""
    error: str = ""


@dataclass
class CodingSession:
    """Sessão de coding com histórico de alterações para rollback."""

    id: str = field(
        default_factory=lambda: hashlib.sha256(str(time.time()).encode()).hexdigest()[:8]
    )
    started_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )
    project_dir: str = ""
    language: str = ""
    files_modified: list = field(default_factory=list)
    run_history: list = field(default_factory=list)
    fix_attempts: int = 0
    final_success: bool = False


class SurgicalEditor:
    """
    Editor que modifica arquivos de forma precisa, preservando o resto.
    Não sobrescreve o arquivo inteiro — localiza e substitui blocos específicos.
    """

    def __init__(self, backup_dir: Optional[Path] = None):
        self._backup_dir = backup_dir or Path(tempfile.gettempdir()) / "orion_coding_backups"
        self._backup_dir.mkdir(parents=True, exist_ok=True)

    def backup(self, file_path: Path) -> str:
        """Cria backup do arquivo antes de qualquer edição."""
        ts = datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y%m%d_%H%M%S")
        backup_name = f"{file_path.stem}_{ts}{file_path.suffix}"
        backup_path = self._backup_dir / backup_name
        import shutil

        shutil.copy2(file_path, backup_path)
        return str(backup_path)

    def replace_block(self, file_path: Path, old_block: str, new_block: str) -> EditResult:
        """
        Substitui um bloco exato de texto no arquivo.
        Mais seguro que sobrescrever — só muda o que foi especificado.
        """
        if not file_path.exists():
            return EditResult(False, error=f"Arquivo não encontrado: {file_path}")

        backup = self.backup(file_path)
        content = file_path.read_text(encoding="utf-8", errors="replace")

        if old_block not in content:
            return EditResult(
                False,
                file=str(file_path),
                error="Bloco não encontrado no arquivo — verifique se o texto está exato",
            )

        new_content = content.replace(old_block, new_block, 1)
        file_path.write_text(new_content, encoding="utf-8")
        return EditResult(True, file=str(file_path), changes=1, backup_path=backup)

    def replace_function(
        self, file_path: Path, func_name: str, new_code: str, lang: str = "python"
    ) -> EditResult:
        """
        Encontra e substitui uma função/método inteira pelo nome.
        Suporta Python, JavaScript, C/C++, Java, C#.
        """
        if not file_path.exists():
            return EditResult(False, error=f"Arquivo não encontrado: {file_path}")

        content = file_path.read_text(encoding="utf-8", errors="replace")
        old_func = self._extract_function(content, func_name, lang)

        if not old_func:
            return EditResult(
                False, file=str(file_path), error=f"Função '{func_name}' não encontrada"
            )

        return self.replace_block(file_path, old_func, new_code)

    def insert_after_line(self, file_path: Path, line_number: int, new_code: str) -> EditResult:
        """Insere código após uma linha específica (por número)."""
        if not file_path.exists():
            return EditResult(False, error=f"Arquivo não encontrado: {file_path}")

        backup = self.backup(file_path)
        lines = file_path.read_text(encoding="utf-8").splitlines(keepends=True)

        if line_number < 1 or line_number > len(lines):
            return EditResult(False, error=f"Linha {line_number} fora do range (1-{len(lines)})")

        new_lines = (
            lines[:line_number]
            + [new_code if new_code.endswith("\n") else new_code + "\n"]
            + lines[line_number:]
        )
        file_path.write_text("".join(new_lines), encoding="utf-8")
        return EditResult(True, file=str(file_path), changes=1, backup_path=backup)

    def insert_at_top(self, file_path: Path, new_code: str) -> EditResult:
        """Insere código no topo do arquivo (ex: imports)."""
        if not file_path.exists():
            return EditResult(False, error=f"Arquivo não encontrado: {file_path}")

        backup = self.backup(file_path)
        existing = file_path.read_text(encoding="utf-8")
        file_path.write_text(new_code + "\n" + existing, encoding="utf-8")
        return EditResult(True, file=str(file_path), changes=1, backup_path=backup)

    def rollback(self, backup_path: str) -> EditResult:
        """Restaura arquivo a partir de backup."""
        bp = Path(backup_path)
        if not bp.exists():
            return EditResult(False, error=f"Backup não encontrado: {backup_path}")
        original_name = re.sub(r"_\d{8}_\d{6}", "", bp.stem) + bp.suffix
        return EditResult(True, file=backup_path, changes=1)

    def rollback_file(self, file_path: Path, backup_path: str) -> EditResult:
        """Restaura arquivo original a partir de backup."""
        bp = Path(backup_path)
        if not bp.exists():
            return EditResult(False, error=f"Backup não encontrado: {backup_path}")
        import shutil

        shutil.copy2(bp, file_path)
        return EditResult(True, file=str(file_path), changes=1)

    def _extract_function(self, content: str, func_name: str, lang: str) -> Optional[str]:
        """Extrai o texto completo de uma função/método pelo nome."""
        lines = content.splitlines()

        patterns = {
            "python": rf"^\s*(?:async\s+)?def\s+{re.escape(func_name)}\s*\(",
            "javascript": rf"(?:function\s+{re.escape(func_name)}\s*\(|{re.escape(func_name)}\s*=\s*(?:async\s+)?(?:function|\())",
            "c": rf"^\w[\w\s\*]+\s+{re.escape(func_name)}\s*\(",
            "cpp": rf"^\w[\w\s\*:<>]+\s+{re.escape(func_name)}\s*\(",
            "java": rf"(?:public|private|protected|static|\s)+[\w<>\[\]]+\s+{re.escape(func_name)}\s*\(",
            "csharp": rf"(?:public|private|protected|static|virtual|override|\s)+[\w<>\[\]]+\s+{re.escape(func_name)}\s*\(",
        }

        pat = patterns.get(lang, patterns["python"])
        start_idx = None

        for i, line in enumerate(lines):
            if re.search(pat, line):
                start_idx = i
                break

        if start_idx is None:
            return None

        if lang == "python":
            base_indent = len(lines[start_idx]) - len(lines[start_idx].lstrip())
            end_idx = start_idx + 1
            while end_idx < len(lines):
                stripped = lines[end_idx].strip()
                if stripped == "":
                    end_idx += 1
                    continue
                indent = len(lines[end_idx]) - len(lines[end_idx].lstrip())
                if indent <= base_indent and stripped:
                    break
                end_idx += 1
        else:
            depth = 0
            end_idx = start_idx
            found_open = False
            for i in range(start_idx, len(lines)):
                for ch in lines[i]:
                    if ch == "{":
                        depth += 1
                        found_open = True
                    elif ch == "}":
                        depth -= 1
                if found_open and depth == 0:
                    end_idx = i + 1
                    break

        return "\n".join(lines[start_idx:end_idx])


class CodeRunner:
    """Executa código com timeout, captura stdout/stderr, detecta erros."""

    def __init__(self, timeout_seconds: int = 30, policy=None):
        from security.command_policy import CommandPolicy

        self.timeout = timeout_seconds
        self.policy = policy or CommandPolicy()

    async def run_file(self, file_path: Path, args: list = None, env: dict = None) -> RunResult:
        """Executa um arquivo de código detectando a linguagem pelo sufixo."""
        suffix = file_path.suffix.lower()
        lang_info = LANG_MAP.get(suffix)

        if not lang_info:
            return RunResult(False, error_summary=f"Linguagem não suportada: {suffix}")

        lang = lang_info["lang"]

        if lang_info["compiler"]:
            compile_result = await self._compile(file_path, lang_info, lang)
            if not compile_result.success:
                return compile_result

        exe = str(file_path.with_suffix(""))
        if platform.system() == "Windows":
            exe += ".exe"

        cmd = [
            part.replace("{file}", str(file_path))
            .replace("{exe}", exe)
            .replace("{dir}", str(file_path.parent))
            .replace("{class}", file_path.stem)
            for part in lang_info["runner"]
        ]

        if args:
            cmd.extend(args)

        return await self._execute(cmd, file_path.parent, lang, env)

    async def run_command(
        self, command: str, cwd: Optional[Path] = None, env: dict = None
    ) -> RunResult:
        """Executa um comando sob a CommandPolicy (allowlist, workspace, env sem segredos)."""
        from security.command_policy import CommandNotAllowed

        try:
            r = await self.policy.run(command, cwd=cwd, timeout=self.timeout, env=env)
        except CommandNotAllowed as exc:
            return RunResult(
                False,
                stderr=str(exc),
                exit_code=126,
                error_summary=f"Comando bloqueado: {exc}",
                language="shell",
            )
        except FileNotFoundError:
            return RunResult(
                False,
                exit_code=127,
                language="shell",
                error_summary=f"Comando não encontrado: {command.split()[0]}",
            )
        return RunResult(
            success=r["success"],
            stdout=r["stdout"],
            stderr=r["stderr"],
            exit_code=r["returncode"],
            duration_ms=r["duration_ms"],
            language="shell",
            error_summary="" if r["success"] else (r["stderr"] or r["stdout"])[:600],
        )

    async def run_tests(self, project_dir: Path, framework: str = "auto") -> RunResult:
        """Detecta e roda testes automaticamente."""
        pdir = str(project_dir)

        if framework == "auto":
            if (project_dir / "pytest.ini").exists() or (project_dir / "pyproject.toml").exists():
                framework = "pytest"
            elif (project_dir / "package.json").exists():
                pkg = json.loads((project_dir / "package.json").read_text())
                framework = "jest" if "jest" in pkg.get("devDependencies", {}) else "npm_test"
            elif (project_dir / "Cargo.toml").exists():
                framework = "cargo_test"
            else:
                framework = "pytest"

        cmds = {
            "pytest": ["python", "-m", "pytest", "-v", "--tb=short"],
            "jest": ["npx", "jest", "--no-coverage"],
            "npm_test": ["npm", "test"],
            "cargo_test": ["cargo", "test"],
            "dotnet_test": ["dotnet", "test"],
        }

        cmd = cmds.get(framework, ["python", "-m", "pytest", "-v"])
        return await self._execute(cmd, project_dir, framework)

    async def _compile(self, file_path: Path, lang_info: dict, lang: str) -> RunResult:
        exe = str(file_path.with_suffix(""))
        if platform.system() == "Windows":
            exe += ".exe"

        cmd = [
            part.replace("{file}", str(file_path))
            .replace("{exe}", exe)
            .replace("{dir}", str(file_path.parent))
            for part in lang_info["compiler"]
        ]

        r = await self._execute(cmd, file_path.parent, lang)
        if not r.success:
            r.error_summary = f"Erro de compilação:\n{r.stderr[:600]}"
        return r

    async def _execute(
        self, cmd, cwd: Optional[Path], lang: str, env: dict = None, shell: bool = False
    ) -> RunResult:
        t0 = time.monotonic()
        try:
            from security.command_policy import scrub_env

            proc_env = scrub_env()
            if env:
                proc_env.update(env)

            proc = (
                await asyncio.create_subprocess_exec(
                    *([cmd] if shell else cmd),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=cwd,
                    env=proc_env,
                    shell=shell,
                )
                if not shell
                else await asyncio.create_subprocess_shell(
                    cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=cwd,
                    env=proc_env,
                )
            )

            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=self.timeout)
            except asyncio.TimeoutError:
                proc.kill()
                return RunResult(
                    False,
                    stderr=f"Timeout após {self.timeout}s",
                    exit_code=-1,
                    duration_ms=(time.monotonic() - t0) * 1000,
                    error_summary=f"Execução ultrapassou {self.timeout} segundos",
                    language=lang,
                )

            dur = (time.monotonic() - t0) * 1000
            out = stdout.decode(errors="replace")
            err = stderr.decode(errors="replace")
            code = proc.returncode
            ok = code == 0

            result = RunResult(
                success=ok,
                stdout=out,
                stderr=err,
                exit_code=code,
                duration_ms=dur,
                language=lang,
            )

            if not ok:
                result.error_summary, result.error_line, result.error_file = self._parse_error(
                    err or out, lang
                )

            return result

        except FileNotFoundError:
            cmd_str = cmd if shell else cmd[0]
            return RunResult(
                False,
                exit_code=127,
                duration_ms=(time.monotonic() - t0) * 1000,
                error_summary=f"Comando não encontrado: {cmd_str}\n"
                f"Instale o runtime/compilador e adicione ao PATH.",
                language=lang,
            )
        except Exception as e:
            return RunResult(
                False,
                exit_code=-1,
                duration_ms=(time.monotonic() - t0) * 1000,
                error_summary=str(e),
                language=lang,
            )

    def _parse_error(self, output: str, lang: str) -> tuple[str, Optional[int], Optional[str]]:
        """Extrai mensagem de erro, número de linha e arquivo do output."""
        patterns = ERROR_PATTERNS.get(lang, [])
        error_msg = output[:800]
        line_num = None
        err_file = None

        for pat in patterns:
            for m in re.finditer(pat, output, re.MULTILINE):
                d = m.groupdict()
                if "line" in d and d["line"]:
                    try:
                        line_num = int(d["line"])
                    except ValueError:
                        pass
                if "file" in d and d["file"]:
                    err_file = d["file"]
                if "msg" in d:
                    error_msg = d.get("type", "") + (": " if d.get("type") else "") + d["msg"]
                    break

        return error_msg[:600], line_num, err_file


class CodingEngine:
    """
    Motor de coding do Órion.

    Fluxo principal:
    1. Usuário descreve o que quer em linguagem natural
    2. LLM gera o código
    3. Código é salvo no arquivo
    4. Código é executado
    5. Se falhou: LLM recebe o erro e tenta corrigir (até max_fix_attempts vezes)
    6. Resultado final reportado

    Uso:
        engine = CodingEngine(settings, llm_adapter)
        await engine.initialize()

        result = await engine.generate_and_run(
            description="crie um script que lista arquivos .py recursivamente",
            output_file=Path("scripts/list_py.py"),
        )
    """

    MAX_FIX_ATTEMPTS = 5

    def __init__(self, settings, llm):
        self.settings = settings
        self._llm = llm
        self._editor = SurgicalEditor()
        from security.command_policy import CommandPolicy

        self._runner = CodeRunner(
            timeout_seconds=30,
            policy=CommandPolicy.from_settings(settings.security),
        )
        self._session: Optional[CodingSession] = None

    async def initialize(self) -> None:
        logger.info("Coding engine initialized")

    async def generate_and_run(
        self,
        description: str,
        output_file: Path,
        language: Optional[str] = None,
        run_after: bool = True,
        context_files: list[Path] = None,
    ) -> dict:
        """
        Gera código a partir de uma descrição em linguagem natural,
        salva no arquivo e opcionalmente executa + corrige erros.
        """
        self._session = CodingSession(
            project_dir=str(output_file.parent),
            language=language or LANG_MAP.get(output_file.suffix, {}).get("lang", ""),
        )

        context = ""
        if context_files:
            for cf in context_files:
                if cf.exists():
                    context += f"\n# Arquivo existente: {cf.name}\n"
                    context += cf.read_text(encoding="utf-8", errors="replace")[:1500]

        code = await self._generate_code(description, output_file.suffix, context)
        if not code:
            return {"success": False, "error": "LLM não gerou código"}

        output_file.parent.mkdir(parents=True, exist_ok=True)
        if output_file.exists():
            self._editor.backup(output_file)
        output_file.write_text(code, encoding="utf-8")
        self._session.files_modified.append(str(output_file))
        logger.info(f"Código gerado: {output_file} ({len(code)} chars)")

        if not run_after:
            return {"success": True, "file": str(output_file), "code": code}

        return await self._run_and_fix(output_file, description, code)

    async def edit_function(
        self,
        file_path: Path,
        func_name: str,
        instruction: str,
    ) -> dict:
        """
        Edita uma função específica num arquivo existente.
        Lê a função atual, pede ao LLM para modificá-la,
        e substitui no arquivo (edição cirúrgica).
        """
        if not file_path.exists():
            return {"success": False, "error": f"Arquivo não encontrado: {file_path}"}

        lang = LANG_MAP.get(file_path.suffix, {}).get("lang", "python")
        content = file_path.read_text(encoding="utf-8", errors="replace")
        editor = SurgicalEditor()
        old_func = editor._extract_function(content, func_name, lang)

        if not old_func:
            return {
                "success": False,
                "error": f"Função '{func_name}' não encontrada em {file_path}",
            }

        new_func = await self._llm.complete(
            system=(
                f"Você é um expert em {lang}. Modifique APENAS a função abaixo "
                f"conforme a instrução. Retorne SOMENTE o código da função, "
                f"sem markdown, sem explicação."
            ),
            user=(f"Instrução: {instruction}\n\nFunção atual:\n{old_func}"),
            json_mode=False,
            temperature=0.1,
        )

        new_func = self._clean_code(new_func, file_path.suffix)
        result = editor.replace_block(file_path, old_func, new_func)

        return {
            "success": result.success,
            "file": str(file_path),
            "function": func_name,
            "backup": result.backup_path,
            "error": result.error,
        }

    async def fix_file(self, file_path: Path, error_output: str) -> dict:
        """
        Recebe um arquivo com erro e o output do erro,
        e tenta corrigir automaticamente.
        """
        if not file_path.exists():
            return {"success": False, "error": "Arquivo não encontrado"}

        code = file_path.read_text(encoding="utf-8", errors="replace")
        lang = LANG_MAP.get(file_path.suffix, {}).get("lang", "python")

        fixed = await self._fix_code(code, error_output, lang, file_path.suffix)
        if not fixed:
            return {"success": False, "error": "LLM não conseguiu corrigir"}

        self._editor.backup(file_path)
        file_path.write_text(fixed, encoding="utf-8")
        return {"success": True, "file": str(file_path)}

    async def explain_error(self, error_output: str, code: str = "", lang: str = "python") -> str:
        """Explica um erro em linguagem natural."""
        return await self._llm.complete(
            system=(
                "Você é um tutor de programação amigável. Explique o erro abaixo "
                "em português, de forma clara e simples, e sugira como corrigir. "
                "Seja direto — máximo 4 parágrafos."
            ),
            user=(
                f"Linguagem: {lang}\n\n"
                f"Erro:\n{error_output[:1000]}\n\n" + (f"Código:\n{code[:800]}" if code else "")
            ),
            json_mode=False,
            temperature=0.3,
        )

    async def navigate_project(self, project_dir: Path) -> dict:
        """
        Analisa a estrutura de um projeto e retorna uma visão geral.
        Detecta linguagem, dependências, entrypoint, arquivos de teste.
        """
        if not project_dir.exists():
            return {"error": "Pasta não encontrada"}

        tree = self._build_tree(project_dir, max_depth=3)
        deps = self._detect_dependencies(project_dir)
        lang = self._detect_project_language(project_dir)
        entry = self._find_entrypoint(project_dir, lang)

        summary = await self._llm.complete(
            system=(
                "Você analisa projetos de software. Dado a estrutura abaixo, "
                "descreva em 2-3 frases: o que esse projeto parece fazer, "
                "qual a linguagem principal, e onde começar a leitura."
            ),
            user=f"Estrutura do projeto:\n{tree[:1500]}\n\nDependências: {deps}",
            json_mode=False,
            temperature=0.3,
        )

        return {
            "language": lang,
            "entrypoint": entry,
            "dependencies": deps,
            "tree": tree,
            "summary": summary,
            "test_files": self._find_tests(project_dir),
        }

    async def run_tests(self, project_dir: Path) -> RunResult:
        """Executa testes do projeto e retorna resultado estruturado."""
        return await self._runner.run_tests(project_dir)

    async def open_in_vscode(self, path: Path, line: Optional[int] = None) -> dict:
        """Abre arquivo ou pasta no VS Code."""
        if not shutil.which("code"):
            return {
                "success": False,
                "error": "VS Code não encontrado no PATH. "
                "Abra o VS Code e execute: Shell Command: Install 'code' command",
            }

        cmd = ["code"]
        if line and path.is_file():
            cmd.extend(["--goto", f"{path}:{line}"])
        else:
            cmd.append(str(path))

        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"success": True, "path": str(path), "line": line}
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def _generate_code(self, description: str, suffix: str, context: str = "") -> str:
        lang_name = LANG_MAP.get(suffix, {}).get("lang", "python")
        response = await self._llm.complete(
            system=(
                f"Você é um programador expert em {lang_name}. "
                f"Gere código limpo, funcional e bem comentado em {lang_name}. "
                f"Retorne SOMENTE o código, sem markdown, sem blocos de código, "
                f"sem explicação antes ou depois."
            ),
            user=(
                f"Crie: {description}"
                + (f"\n\nContexto dos arquivos existentes:\n{context}" if context else "")
            ),
            json_mode=False,
            temperature=0.2,
        )
        return self._clean_code(response, suffix)

    async def _fix_code(self, code: str, error: str, lang: str, suffix: str) -> str:
        response = await self._llm.complete(
            system=(
                f"Você é um debugger expert em {lang}. "
                f"Corrija o código abaixo com base no erro. "
                f"Retorne SOMENTE o código corrigido completo, sem markdown, "
                f"sem explicação."
            ),
            user=(f"Código com erro:\n{code}\n\nErro encontrado:\n{error[:600]}"),
            json_mode=False,
            temperature=0.1,
        )
        return self._clean_code(response, suffix)

    async def _run_and_fix(self, file_path: Path, description: str, code: str) -> dict:
        """Loop: executar → se falhou → corrigir → repetir (até MAX_FIX_ATTEMPTS)."""
        history = []

        for attempt in range(1, self.MAX_FIX_ATTEMPTS + 1):
            logger.info(
                f"Tentativa de execução {attempt}/{self.MAX_FIX_ATTEMPTS}: {file_path.name}"
            )
            result = await self._runner.run_file(file_path)
            history.append(
                {
                    "attempt": attempt,
                    "success": result.success,
                    "exit_code": result.exit_code,
                    "output": result.output[:300],
                    "error": result.error_summary,
                }
            )

            if self._session:
                self._session.run_history.append(
                    {"attempt": attempt, "success": result.success, "error": result.error_summary}
                )

            if result.success:
                logger.info(f"Sucesso na tentativa {attempt}")
                if self._session:
                    self._session.fix_attempts = attempt - 1
                    self._session.final_success = True
                return {
                    "success": True,
                    "file": str(file_path),
                    "attempts": attempt,
                    "output": result.stdout[:500],
                    "duration_ms": result.duration_ms,
                    "history": history,
                }

            logger.warning(f"Falha ({attempt}): {result.error_summary[:100]}")

            if attempt == self.MAX_FIX_ATTEMPTS:
                break

            current_code = file_path.read_text(encoding="utf-8", errors="replace")
            fixed_code = await self._fix_code(
                current_code,
                result.error_summary or result.stderr,
                result.language,
                file_path.suffix,
            )
            if fixed_code and fixed_code != current_code:
                self._editor.backup(file_path)
                file_path.write_text(fixed_code, encoding="utf-8")
                logger.info(f"Código corrigido (tentativa {attempt})")
            else:
                logger.warning("LLM não gerou correção diferente — encerrando loop")
                break

        last = history[-1] if history else {}
        return {
            "success": False,
            "file": str(file_path),
            "attempts": len(history),
            "error": last.get("error", "Erro desconhecido"),
            "history": history,
        }

    def _clean_code(self, response: str, suffix: str) -> str:
        """Remove markdown/backticks que o LLM às vezes adiciona."""
        text = response.strip()
        lang_name = LANG_MAP.get(suffix, {}).get("lang", "")
        patterns = [rf"^```{re.escape(lang_name)}\n", r"^```\w*\n", r"\n```$", r"^```$"]
        for pat in patterns:
            text = re.sub(pat, "", text, flags=re.MULTILINE).strip()
        return text

    def _build_tree(self, path: Path, max_depth: int = 3, _depth: int = 0) -> str:
        if _depth > max_depth:
            return ""
        IGNORE = {
            "__pycache__",
            ".git",
            "node_modules",
            ".venv",
            "venv",
            "dist",
            "build",
            ".next",
            "target",
        }
        lines = []
        try:
            for item in sorted(path.iterdir()):
                if item.name.startswith(".") or item.name in IGNORE:
                    continue
                indent = "  " * _depth
                if item.is_dir():
                    lines.append(f"{indent}{item.name}/")
                    lines.append(self._build_tree(item, max_depth, _depth + 1))
                else:
                    lines.append(f"{indent}{item.name}")
        except PermissionError:
            pass
        return "\n".join(filter(None, lines))

    def _detect_dependencies(self, path: Path) -> list[str]:
        deps = []
        checks = {
            "requirements.txt": lambda f: f.read_text().splitlines()[:10],
            "package.json": lambda f: list(
                json.loads(f.read_text()).get("dependencies", {}).keys()
            )[:10],
            "Cargo.toml": lambda f: re.findall(r"^(\w[\w-]+)\s*=", f.read_text(), re.M)[:10],
            "go.mod": lambda f: re.findall(r"require\s+(\S+)", f.read_text())[:10],
            "pom.xml": lambda f: re.findall(r"<artifactId>(.+?)</artifactId>", f.read_text())[:10],
        }
        for fname, extractor in checks.items():
            fp = path / fname
            if fp.exists():
                try:
                    deps.extend(extractor(fp))
                except Exception:
                    pass
        return deps

    def _detect_project_language(self, path: Path) -> str:
        indicators = {
            "python": [".py", "requirements.txt", "pyproject.toml"],
            "javascript": [".js", "package.json"],
            "typescript": [".ts", "tsconfig.json"],
            "rust": [".rs", "Cargo.toml"],
            "go": [".go", "go.mod"],
            "java": [".java", "pom.xml"],
            "csharp": [".cs", ".csproj"],
            "cpp": [".cpp", ".h", "CMakeLists.txt"],
        }
        counts: dict[str, int] = {}
        for f in path.rglob("*"):
            for lang, exts in indicators.items():
                if any(str(f).endswith(e) or f.name == e for e in exts):
                    counts[lang] = counts.get(lang, 0) + 1
        return max(counts, key=counts.get) if counts else "unknown"

    def _find_entrypoint(self, path: Path, lang: str) -> str:
        candidates = {
            "python": ["main.py", "app.py", "__main__.py", "run.py"],
            "javascript": ["index.js", "main.js", "app.js", "server.js"],
            "typescript": ["index.ts", "main.ts", "app.ts"],
            "rust": ["src/main.rs"],
            "go": ["main.go", "cmd/main.go"],
            "java": ["Main.java", "App.java"],
            "csharp": ["Program.cs"],
        }
        for name in candidates.get(lang, []):
            if (path / name).exists():
                return name
        return ""

    def _find_tests(self, path: Path) -> list[str]:
        test_patterns = [
            "test_*.py",
            "*_test.py",
            "*.test.js",
            "*.spec.js",
            "*.test.ts",
            "*.spec.ts",
            "*Test.java",
            "*Tests.cs",
        ]
        tests = []
        for pat in test_patterns:
            for f in path.rglob(pat):
                if ".git" not in str(f) and "node_modules" not in str(f):
                    tests.append(str(f.relative_to(path)))
                    if len(tests) >= 10:
                        return tests
        return tests

    async def shutdown(self) -> None:
        logger.info("Coding engine shutdown")
