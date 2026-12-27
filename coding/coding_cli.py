"""
coding/coding_cli.py — Comandos de Coding para o CLI do Órion

Adiciona os comandos /code ao CLI:
  /code <descrição>         → gera + executa código
  /code run <arquivo>       → executa arquivo existente
  /code fix <arquivo>       → tenta corrigir arquivo com erro
  /code edit <arq> <func>   → edita função específica
  /code explain <erro>      → explica erro em português
  /code project <pasta>     → analisa projeto
  /code tests <pasta>       → roda testes
  /code vscode <caminho>    → abre no VS Code
  /code history             → histórico da sessão de coding
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from utils.logger import get_logger

if TYPE_CHECKING:
    from coding.coding_engine import CodingEngine

logger = get_logger("orion.coding.cli")

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
CYAN = "\033[96m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
RED = "\033[91m"
BLUE = "\033[94m"


def c(text: str, color: str = "") -> str:
    return f"{color}{text}{RESET}" if color else text


def _print_run_result(result: dict) -> None:
    """Exibe resultado de execução de forma formatada."""
    if result.get("success"):
        attempts = result.get("attempts", 1)
        dur = result.get("duration_ms", 0)
        print(c(f"\n  OK — {attempts} tentativa(s) | {dur:.0f}ms\n", GREEN))
        output = result.get("output", "")
        if output:
            print(c("  Saída:", BOLD))
            for line in output.splitlines()[:20]:
                print(c(f"  {line}", DIM))
    else:
        attempts = result.get("attempts", 1)
        print(c(f"\n  FALHOU após {attempts} tentativa(s)\n", RED))
        error = result.get("error", "Erro desconhecido")
        print(c(f"  Erro: {error[:300]}\n", RED))
        history = result.get("history", [])
        if len(history) > 1:
            print(c("  Histórico de tentativas:", DIM))
            for h in history:
                icon = "OK" if h["success"] else "X"
                print(c(f"    [{icon}] Tentativa {h['attempt']}: {h.get('error', '')[:80]}", DIM))
    print()


async def handle_code_command(args: str, coding_engine: "CodingEngine") -> None:
    """
    Ponto de entrada do comando /code no CLI.
    Faz o parsing dos subcomandos e chama o CodingEngine.
    """
    args = args.strip()
    parts = args.split(maxsplit=1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1] if len(parts) > 1 else ""

    if not args or sub == "help":
        _print_help()
        return

    if sub == "run":
        await _cmd_run(rest, coding_engine)
    elif sub == "fix":
        await _cmd_fix(rest, coding_engine)
    elif sub == "edit":
        await _cmd_edit(rest, coding_engine)
    elif sub == "explain":
        await _cmd_explain(rest, coding_engine)
    elif sub == "project":
        await _cmd_project(rest, coding_engine)
    elif sub == "tests":
        await _cmd_tests(rest, coding_engine)
    elif sub == "vscode":
        await _cmd_vscode(rest, coding_engine)
    elif sub == "history":
        _cmd_history(coding_engine)
    elif sub == "read":
        await _cmd_read(rest, coding_engine)
    elif sub == "search":
        await _cmd_search(rest, coding_engine)
    else:
        await _cmd_generate(args, coding_engine)


async def _cmd_generate(description: str, eng: "CodingEngine") -> None:
    """Gera código a partir de descrição em linguagem natural."""
    print(c("\n  Qual o caminho do arquivo de saída?", CYAN))
    print(c("  Ex: scripts/meu_script.py   (Enter para usar scripts/gerado.py)\n", DIM))
    loop = asyncio.get_running_loop()
    raw_path = (await loop.run_in_executor(None, input, "  > ")).strip()
    output_file = Path(raw_path) if raw_path else Path("scripts/gerado.py")

    print(c(f"\n  Gerando e executando: {output_file}...\n", CYAN))
    result = await eng.generate_and_run(
        description=description,
        output_file=output_file,
        run_after=True,
    )
    _print_run_result(result)

    if result.get("success"):
        print(c(f"  Arquivo salvo em: {result.get('file')}", GREEN))
        print(c("  Use /code vscode <arquivo> para abrir no VS Code\n", DIM))


async def _cmd_run(args: str, eng: "CodingEngine") -> None:
    """Executa arquivo existente."""
    if not args:
        print(c("  Uso: /code run <arquivo>\n", YELLOW))
        return
    parts = args.split()
    filepath = parts[0]
    run_args = parts[1:] if len(parts) > 1 else []
    print(c(f"\n  Executando: {filepath}...\n", CYAN))
    result = await eng._runner.run_file(Path(filepath), run_args)
    _print_run_result(
        {
            "success": result.success,
            "output": result.stdout,
            "error": result.error_summary,
            "duration_ms": result.duration_ms,
            "attempts": 1,
        }
    )


async def _cmd_fix(args: str, eng: "CodingEngine") -> None:
    """Corrige arquivo com erro automaticamente."""
    if not args:
        print(c("  Uso: /code fix <arquivo>\n", YELLOW))
        return
    filepath = args.strip()
    p = Path(filepath)
    if not p.exists():
        print(c(f"  Arquivo não encontrado: {filepath}\n", RED))
        return

    print(c(f"\n  Executando para capturar erro: {filepath}...", CYAN))
    run_result = await eng._runner.run_file(p)

    if run_result.success:
        print(c("  Arquivo já executa sem erros!\n", GREEN))
        return

    error = run_result.error_summary or run_result.stderr
    print(c(f"  Erro detectado: {error[:100]}", RED))
    print(c("  Tentando corrigir...\n", CYAN))

    fix_result = await eng.fix_file(p, error)
    if fix_result["success"]:
        print(c("  Arquivo corrigido. Verificando...\n", GREEN))
        verify = await eng._runner.run_file(p)
        if verify.success:
            print(c("  Verificado — funciona!\n", GREEN))
        else:
            print(c(f"  Ainda com erro após correção: {verify.error_summary[:150]}\n", YELLOW))
    else:
        print(c(f"  Não consegui corrigir: {fix_result.get('error', '')}\n", RED))


async def _cmd_edit(args: str, eng: "CodingEngine") -> None:
    """Edita função específica num arquivo."""
    parts = args.split(maxsplit=1)
    if len(parts) < 2:
        print(c("  Uso: /code edit <arquivo> <nome_da_funcao>\n", YELLOW))
        return

    filepath = parts[0]
    func_name = parts[1].strip()
    print(c(f"\n  O que fazer com a função '{func_name}'?", CYAN))
    print(c("  (descreva a modificação em português)\n", DIM))
    loop = asyncio.get_running_loop()
    instruction = (await loop.run_in_executor(None, input, "  > ")).strip()

    if not instruction:
        return

    print(c(f"\n  Editando '{func_name}' em {filepath}...\n", CYAN))
    result = await eng.edit_function(Path(filepath), func_name, instruction)

    if result["success"]:
        print(c("  Função editada com sucesso!", GREEN))
        print(c(f"  Backup em: {result.get('backup', '')}\n", DIM))
    else:
        print(c(f"  Erro: {result.get('error', '')}\n", RED))


async def _cmd_explain(args: str, eng: "CodingEngine") -> None:
    """Explica erro em linguagem natural."""
    if not args:
        print(c("  Cole o erro abaixo (Enter duplo para finalizar):\n", YELLOW))
        loop = asyncio.get_running_loop()
        lines = []
        while True:
            line = await loop.run_in_executor(None, input, "  ")
            if not line and lines:
                break
            lines.append(line)
        args = "\n".join(lines)

    if not args.strip():
        return

    print(c("\n  Analisando erro...\n", CYAN))
    explanation = await eng.explain_error(args)
    print(c("  Explicação:\n", BOLD))
    for line in explanation.splitlines():
        print(f"  {line}")
    print()


async def _cmd_project(args: str, eng: "CodingEngine") -> None:
    """Analisa estrutura de projeto."""
    project_dir = args.strip() or "."
    print(c(f"\n  Analisando projeto: {project_dir}...\n", CYAN))
    info = await eng.navigate_project(Path(project_dir))

    if "error" in info:
        print(c(f"  Erro: {info['error']}\n", RED))
        return

    print(c(f"  Linguagem:    {info.get('language', '?')}", BOLD))
    print(c(f"  Entrypoint:   {info.get('entrypoint', '?')}", BOLD))
    deps = info.get("dependencies", [])
    if deps:
        print(c(f"  Dependencias: {', '.join(deps[:8])}", DIM))
    tests = info.get("test_files", [])
    if tests:
        print(c(f"  Testes:       {', '.join(tests[:4])}", DIM))
    print()
    print(c("  Resumo do projeto:", BOLD))
    summary = info.get("summary", "")
    for line in summary.splitlines():
        print(f"  {line}")
    print()
    print(c("  Estrutura:", BOLD))
    tree = info.get("tree", "")
    for line in tree.splitlines()[:25]:
        print(c(f"  {line}", DIM))
    if len(tree.splitlines()) > 25:
        print(c("  ... (truncado)", DIM))
    print()


async def _cmd_tests(args: str, eng: "CodingEngine") -> None:
    """Executa testes do projeto."""
    project_dir = args.strip() or "."
    print(c(f"\n  Executando testes em: {project_dir}...\n", CYAN))
    result = await eng.run_tests(Path(project_dir))
    _print_run_result(
        {
            "success": result.success,
            "output": result.stdout,
            "error": result.error_summary,
            "duration_ms": result.duration_ms,
            "attempts": 1,
        }
    )


async def _cmd_vscode(args: str, eng: "CodingEngine") -> None:
    """Abre arquivo/pasta no VS Code."""
    if not args:
        print(c("  Uso: /code vscode <arquivo_ou_pasta>\n", YELLOW))
        return
    parts = args.split()
    path = parts[0]
    line = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0

    result = await eng.open_in_vscode(Path(path), line if line else None)
    if result["success"]:
        print(c(f"\n  VS Code aberto: {path}\n", GREEN))
    else:
        print(c(f"\n  Erro: {result.get('error')}\n", RED))


async def _cmd_read(args: str, eng: "CodingEngine") -> None:
    """Lê arquivo de código."""
    parts = args.split()
    if not parts:
        print(c("  Uso: /code read <arquivo> [linha_inicio] [linha_fim]\n", YELLOW))
        return
    filepath = parts[0]
    start_line = int(parts[1]) if len(parts) > 1 else 1
    end_line = int(parts[2]) if len(parts) > 2 else 0

    p = Path(filepath)
    if not p.exists():
        print(c(f"  Arquivo não encontrado: {filepath}\n", RED))
        return

    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(lines)
    start = max(0, start_line - 1)
    end = min(total, end_line) if end_line > 0 else total
    selected = lines[start:end]

    print(c(f"\n  {filepath} ({total} linhas) — mostrando {start + 1}-{end}:\n", BOLD))
    for i, line in enumerate(selected, start + 1):
        num_color = YELLOW if i == start + 1 else DIM
        print(c(f"  {i:4d}  ", num_color) + line)
    print()


async def _cmd_search(args: str, eng: "CodingEngine") -> None:
    """Busca padrão em arquivo."""
    parts = args.split(maxsplit=1)
    if len(parts) < 2:
        print(c("  Uso: /code search <arquivo> <padrão>\n", YELLOW))
        return
    filepath = parts[0]
    pattern = parts[1]

    p = Path(filepath)
    if not p.exists():
        print(c(f"  Arquivo não encontrado: {filepath}\n", RED))
        return

    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    matches = [(i + 1, l) for i, l in enumerate(lines) if pattern in l]

    if not matches:
        print(c(f"\n  Nenhuma ocorrência de '{pattern}' em {filepath}\n", YELLOW))
        return

    print(c(f"\n  {len(matches)} ocorrência(s) de '{pattern}' em {filepath}:\n", BOLD))
    for line_num, line in matches[:20]:
        print(c(f"  {line_num:4d}  ", YELLOW) + line.strip()[:100])
    if len(matches) > 20:
        print(c(f"  ... e mais {len(matches) - 20}", DIM))
    print()


def _cmd_history(eng: "CodingEngine") -> None:
    """Mostra histórico da sessão de coding."""
    session = eng._session
    if not session:
        print(c("\n  Nenhuma sessão de coding ativa.\n", DIM))
        return

    print(c(f"\n  Sessão: {session.id} | Iniciada: {session.started_at[:19]}", BOLD))
    print(c(f"  Linguagem: {session.language}", DIM))
    print(c("  Arquivos modificados:", BOLD))
    for f in session.files_modified:
        print(c(f"    {f}", DIM))
    print(c("\n  Histórico de execuções:", BOLD))
    for h in session.run_history:
        icon = "OK" if h["success"] else "X"
        color = GREEN if h["success"] else RED
        print(c(f"    [{icon}] Tentativa {h['attempt']}: {h.get('error', 'Sucesso')[:80]}", color))
    print(
        c(
            f"\n  Fix attempts: {session.fix_attempts} | Sucesso final: {session.final_success}\n",
            DIM,
        )
    )


def _print_help() -> None:
    print(c("\n  Comandos de Coding do Órion\n", BOLD))
    cmds = [
        ("/code <descrição>", "Gera código em linguagem natural e executa"),
        ("/code run <arquivo>", "Executa arquivo de código existente"),
        ("/code fix <arquivo>", "Detecta e corrige erros automaticamente"),
        ("/code edit <arq> <funcao>", "Edita função específica (edição cirúrgica)"),
        ("/code explain <erro>", "Explica erro em português"),
        ("/code project <pasta>", "Analisa estrutura e dependências do projeto"),
        ("/code tests <pasta>", "Executa testes automatizados"),
        ("/code vscode <caminho>", "Abre no VS Code (+ número de linha opcional)"),
        ("/code read <arq> [L1] [L2]", "Lê arquivo por range de linhas"),
        ("/code search <arq> <padrão>", "Busca texto dentro de um arquivo"),
        ("/code history", "Histórico da sessão de coding atual"),
    ]
    for cmd, desc in cmds:
        print(c(f"  {cmd:<32}", CYAN) + c(desc, DIM))
    print()
