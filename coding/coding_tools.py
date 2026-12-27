"""
coding/coding_tools.py — Ferramentas de Coding para o Órion

Registra todas as capacidades do CodingEngine como tools
acessíveis pelo planner e pelo CLI.
"""

from __future__ import annotations

from pathlib import Path

from utils.logger import get_logger

logger = get_logger("orion.coding.tools")


def register_coding_tools(registry, coding_engine) -> None:
    """Registra todas as coding tools no ToolRegistry."""
    from tools.tool_registry import ToolDefinition

    async def code_generate_and_run(
        description: str, output_file: str, run_after: bool = True, context_files: list = None
    ) -> dict:
        """Gera código a partir de descrição, salva e executa automaticamente."""
        ctx_paths = [Path(f) for f in (context_files or [])]
        return await coding_engine.generate_and_run(
            description=description,
            output_file=Path(output_file),
            run_after=run_after,
            context_files=ctx_paths,
        )

    async def code_run_file(file_path: str, args: list = None) -> dict:
        """Executa um arquivo de código existente."""
        result = await coding_engine._runner.run_file(Path(file_path), args or [])
        return {
            "success": result.success,
            "output": result.stdout[:1000],
            "error": result.error_summary or result.stderr[:500],
            "exit_code": result.exit_code,
            "duration_ms": result.duration_ms,
        }

    async def code_run_command(command: str, cwd: str = "") -> dict:
        """Executa um comando de shell no diretório especificado."""
        result = await coding_engine._runner.run_command(command, Path(cwd) if cwd else None)
        return {
            "success": result.success,
            "stdout": result.stdout[:1000],
            "stderr": result.stderr[:500],
            "exit_code": result.exit_code,
            "duration_ms": result.duration_ms,
        }

    async def code_run_tests(project_dir: str) -> dict:
        """Executa testes do projeto e retorna resultado."""
        result = await coding_engine.run_tests(Path(project_dir))
        return {
            "success": result.success,
            "output": result.stdout[:2000],
            "error": result.error_summary or result.stderr[:500],
            "duration_ms": result.duration_ms,
        }

    async def code_edit_function(file_path: str, func_name: str, instruction: str) -> dict:
        """Modifica uma função específica num arquivo existente."""
        return await coding_engine.edit_function(Path(file_path), func_name, instruction)

    async def code_fix_file(file_path: str, error_output: str) -> dict:
        """Tenta corrigir automaticamente um arquivo com erros."""
        return await coding_engine.fix_file(Path(file_path), error_output)

    async def code_replace_block(file_path: str, old_block: str, new_block: str) -> dict:
        """Substitui um bloco exato de texto num arquivo (edição cirúrgica)."""
        result = coding_engine._editor.replace_block(Path(file_path), old_block, new_block)
        return {
            "success": result.success,
            "file": result.file,
            "backup": result.backup_path,
            "error": result.error,
        }

    async def code_insert_after_line(file_path: str, line_number: int, new_code: str) -> dict:
        """Insere código após uma linha específica."""
        result = coding_engine._editor.insert_after_line(Path(file_path), line_number, new_code)
        return {"success": result.success, "file": result.file, "error": result.error}

    async def code_rollback_file(file_path: str, backup_path: str) -> dict:
        """Restaura arquivo para a versão do backup."""
        result = coding_engine._editor.rollback_file(Path(file_path), backup_path)
        return {"success": result.success, "file": result.file, "error": result.error}

    async def code_navigate_project(project_dir: str) -> dict:
        """Analisa estrutura de um projeto e retorna visão geral."""
        return await coding_engine.navigate_project(Path(project_dir))

    async def code_explain_error(error_output: str, code: str = "", lang: str = "python") -> str:
        """Explica um erro de programação em linguagem natural."""
        return await coding_engine.explain_error(error_output, code, lang)

    async def code_read_file(file_path: str, start_line: int = 1, end_line: int = 0) -> dict:
        """Lê um arquivo de código, opcionalmente em um range de linhas."""
        p = Path(file_path)
        if not p.exists():
            return {"success": False, "error": f"Arquivo não encontrado: {file_path}"}
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        start = max(0, start_line - 1)
        end = min(total, end_line) if end_line > 0 else total
        selected = lines[start:end]
        return {
            "success": True,
            "file": file_path,
            "total_lines": total,
            "shown_lines": f"{start + 1}-{end}",
            "content": "\n".join(selected)[:3000],
        }

    async def code_search_in_file(file_path: str, pattern: str, is_regex: bool = False) -> dict:
        """Busca um padrão dentro de um arquivo e retorna as linhas."""
        import re as _re

        p = Path(file_path)
        if not p.exists():
            return {"success": False, "error": "Arquivo não encontrado"}
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        matches = []
        for i, line in enumerate(lines, 1):
            hit = _re.search(pattern, line) if is_regex else pattern in line
            if hit:
                matches.append({"line": i, "content": line.strip()})
        return {"success": True, "matches": matches[:30], "total": len(matches)}

    async def code_open_vscode(path: str, line: int = 0) -> dict:
        """Abre arquivo ou pasta no VS Code."""
        return await coding_engine.open_in_vscode(Path(path), line if line > 0 else None)

    async def code_open_vscode_terminal(project_dir: str) -> dict:
        """Abre o VS Code com terminal integrado na pasta do projeto."""
        import subprocess
        import shutil

        if not shutil.which("code"):
            return {"success": False, "error": "VS Code não encontrado no PATH"}
        subprocess.Popen(
            ["code", "--new-window", project_dir],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {
            "success": True,
            "dir": project_dir,
            "note": "VS Code aberto. Use Ctrl+` para abrir o terminal integrado.",
        }

    entries = [
        (
            "code.generate_and_run",
            "Gera código a partir de descrição e executa",
            code_generate_and_run,
            "medium",
        ),
        ("code.run_file", "Executa um arquivo de código", code_run_file, "medium"),
        ("code.run_command", "Executa comando de shell", code_run_command, "high"),
        ("code.run_tests", "Executa testes do projeto", code_run_tests, "medium"),
        (
            "code.edit_function",
            "Modifica uma função específica no arquivo",
            code_edit_function,
            "medium",
        ),
        ("code.fix_file", "Corrige erros num arquivo automaticamente", code_fix_file, "medium"),
        (
            "code.replace_block",
            "Substitui bloco exato de texto num arquivo",
            code_replace_block,
            "medium",
        ),
        (
            "code.insert_after_line",
            "Insere código após uma linha específica",
            code_insert_after_line,
            "medium",
        ),
        ("code.rollback_file", "Restaura arquivo para versão do backup", code_rollback_file, "low"),
        (
            "code.navigate_project",
            "Analisa estrutura e dependências do projeto",
            code_navigate_project,
            "safe",
        ),
        (
            "code.explain_error",
            "Explica erro de programação em português",
            code_explain_error,
            "safe",
        ),
        ("code.read_file", "Lê arquivo de código por range de linhas", code_read_file, "safe"),
        ("code.search_in_file", "Busca padrão dentro de um arquivo", code_search_in_file, "safe"),
        ("code.open_vscode", "Abre arquivo ou pasta no VS Code", code_open_vscode, "low"),
        (
            "code.open_vscode_terminal",
            "Abre VS Code com terminal na pasta",
            code_open_vscode_terminal,
            "low",
        ),
    ]

    for name, desc, handler, risk in entries:
        registry.register(
            ToolDefinition(
                name=name,
                description=desc,
                handler=handler,
                risk_level=risk,
            )
        )

    logger.info(f"Coding tools registradas: {len(entries)}")
