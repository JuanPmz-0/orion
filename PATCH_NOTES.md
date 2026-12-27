# Patch notes — "modo administrador"

Alterações em cima de `orion_v2_fixed_tested.zip` (0.3.0), aplicadas e testadas
ao vivo (boot completo + REST + WS + testes unitários do SecurityManager).

## Arquivos alterados

- `config/settings.py`
  - `autonomy_level` default: `semi_autonomous` → `advanced`.
  - `require_confirmation_for` reduzido para `["sales.send_batch", "sales.followups", "system.format"]`.
- `config/orion.example.yaml` — espelha os mesmos defaults, com comentários.
- `security/security_manager.py`
  - `_is_privilege_escalation()` → `_is_sensitive_topic_or_escalation()`: mesma
    checagem de escalada de privilégio + nova lista `_SENSITIVE_TOPIC_PATTERNS`
    (armas/explosivos/CBRN, exploração infantil, fraude financeira, malware,
    autolesão). Bloqueia em QUALQUER nível de autonomia, sem exceção.
  - Novo: `approve_session()` / `clear_session_approval()` + cache
    `_approved_sessions`. Corrige o bug em que aprovar uma ação pendente
    ("yes" via WS/CLI) não liberava a execução (ficava travado em
    "Awaiting confirmation" para sempre). Aprovação nunca sobrescreve BLOCK.
- `core/cognition/cognitive_engine.py`
  - `resume_with_confirmation()` agora chama `approve_session()` antes do
    re-run e `clear_session_approval()` depois (aprovação é one-shot).

## O que NÃO foi mexido nesta rodada (ainda aberto, ver auditoria anterior)

- Path traversal em `SecurityManager.sandbox_path()` — a sandbox de arquivos
  ainda não neutraliza `../..` corretamente.
- API REST/WS ainda expõe `host=0.0.0.0` + token opcional por padrão.
- `coding_engine.py` ainda roda código gerado sem isolamento de SO.
- Geração de imagens: não existe no projeto (ver conversa — precisaria de um
  novo tool + adapter para uma API de imagem).

## Como testar rapidamente

```bash
cp config/orion.example.yaml config/orion.yaml
# edite provider/model/api_key em config/orion.yaml conforme seu backend
python main.py
```


---

# Rodadas de auditoria (2026-12-07)

Ver `AUDITORIA.md`: sandbox, API, execução de comandos, autonomia, rollback, REST, testes e estilo.
Todos os itens listados acima como "ainda aberto" no passo original foram tratados, exceto isolamento de SO real.
