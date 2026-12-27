# Auditoria do Órion

Duas rodadas (2026-12-07). Suíte: **74 testes** passando (eram 10).

## Rodada 1 — correções
- **Path traversal em `sandbox_path()`**: `../..` e symlinks escapavam. Agora `PermissionError`.
- **API exposta**: host padrão `127.0.0.1`; escutar fora do loopback sem token → a API se
  recusa a iniciar. Token em tempo constante, não vai mais para o log.
- **WebSocket**: o token valia se aparecesse em *qualquer* parte da requisição. Agora só
  `X-Orion-Token` ou `?token=`.
- **12 pacotes sem `__init__.py`** (um `pip install .` os deixaria de fora).
- **`lstrip("```json")`** removia caracteres do começo da resposta do LLM → `strip_code_fence()`.
- `utcnow()` deprecado, `raise ... from`, `except:` puro, versão 0.1.0 vs 0.3.0.

## Rodada 2 — pontos que estavam em aberto
**1. Execução de comandos** (`security/command_policy.py`)
- Sem `shell=True`: allowlist de executáveis, metacaracteres (`; | & > < $ \``) recusados.
- Diretório de trabalho confinado ao `workspace_dir`.
- Subprocessos **não herdam** variáveis tipo `*_API_KEY`, `*_TOKEN`, `*_SECRET`, `*PASSWORD*`.
- Limites POSIX de CPU/memória/arquivo/processos, kill do grupo no timeout, saída truncada.
- `system.env` não devolve mais segredos (antes o LLM podia ler sua chave de API).
- Código gerado pelo CodingEngine também roda com ambiente limpo.
- Modo antigo: `allow_unrestricted_shell: true`.

**2. Autonomia**: padrão `supervised` (era `advanced`); `system.run_command`,
`code.run_command` e `files.delete` sempre pedem confirmação. `advanced` continua disponível
no yaml/`ORION_AUTONOMY_LEVEL`. O `orion.example.yaml` tinha `advanced` fixo e anulava o
padrão — corrigido e coberto por teste.

**3. REST**: CORS por lista (era `*`), limite de corpo (413), rate limit por IP (429),
bloqueio após falhas de autenticação, `ThreadingHTTPServer`, TLS opcional
(`api.tls_cert`/`api.tls_key`), `?n=abc` não derruba mais o handler.

**4. Testes** (+64): planner, executor, memória, leads, REST, política de comandos.
Bugs encontrados escrevendo-os:
- **Rollback do executor** apontava para tools inexistentes (`files.restore`, `apps.close`):
  desfazer um `files.write` falhava em silêncio. Agora tira snapshot antes de escrever e
  restaura o conteúdo (ou apaga só se o arquivo não existia).
- Risco inválido vindo do LLM derrubava o planner (`ValueError`); agora vira `high`.
- Dependência duplicada (`["a","a"]`) era reportada como ciclo.

**5. Estilo**: 367 → 61 apontamentos (E/F/B). 43 arquivos reformatados com `ruff format`
(AST idêntica, verificada arquivo a arquivo), imports não usados removidos (sondas de
disponibilidade em `try/except ImportError` preservadas).

## Ainda em aberto (de verdade)
1. **Sem isolamento de SO.** `python`/`node` estão na allowlist e executam código arbitrário
   com suas permissões. A política reduz risco acidental e abuso óbvio, não é sandbox. Para
   isolar de verdade: container/VM sem rede, ou `bubblewrap`/`firejail`.
2. **Prompt injection**: mensagens de WhatsApp/Telegram/Instagram e páginas web chegam ao LLM
   que escolhe tools. A confirmação humana (`supervised`) é a defesa principal — não
   use `advanced` com conectores ativos.
3. **WebSocket sem rate limit/TLS** (REST tem). Handshake feito à mão, sem limite de frame.
4. **Sem CI**: falta GitHub Actions rodando `pytest` + `ruff`.
5. **Cobertura ainda parcial**: nada para conectores, voz, visão, jogos, cognitive_engine,
   llm_adapter. Os testes de REST usam engine falsa.
6. 12 `F841` (variáveis não usadas, algumas com efeito colateral), 24 linhas longas, 11 `E402`.
7. `HTTPServer` da stdlib: serve para uso pessoal, não para internet aberta (use proxy
   reverso com TLS).
