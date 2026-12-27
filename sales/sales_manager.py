"""
sales/sales_manager.py — Manager central do módulo de vendas

Coordena ProspectingEngine + OutreachEngine e registra as tools.
Integrado ao main.py e CLI via /vendas e /leads.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Optional

from utils.logger import get_logger
from sales.prospecting import ProspectingEngine, LeadDatabase
from sales.outreach import OutreachEngine, EmailConfig, ServiceTemplate

logger = get_logger("orion.sales")


class SalesManager:
    """
    Interface única para todo o módulo de vendas.
    Inicializado pelo main.py e injetado no CLI e nas tools.
    """

    def __init__(self, settings, llm):
        self.settings = settings
        self._llm = llm
        self._prospecting: Optional[ProspectingEngine] = None
        self._outreach: Optional[OutreachEngine] = None
        self._db: Optional[LeadDatabase] = None
        self._service: Optional[ServiceTemplate] = None
        self._email_cfg: Optional[EmailConfig] = None

    async def initialize(self) -> None:
        db_path = Path(self.settings.memory.db_path).parent / "leads.db"
        self._db = LeadDatabase(db_path)
        sales_cfg = getattr(self.settings, "sales", None)

        self._service = self._load_service_template(sales_cfg)

        self._email_cfg = self._load_email_config(sales_cfg)

        self._prospecting = ProspectingEngine(self.settings, self._llm)
        await self._prospecting.initialize()

        self._outreach = OutreachEngine(
            self.settings, self._llm, self._email_cfg, self._service, self._db
        )
        await self._outreach.initialize()

        stats = self._db.stats
        logger.info(
            f"Sales Manager: {stats['total']} leads | "
            f"serviço='{self._service.name}' | "
            f"email={'OK' if self._email_cfg.username else 'não configurado'}"
        )

    def _load_service_template(self, cfg) -> ServiceTemplate:
        if cfg and hasattr(cfg, "service"):
            s = cfg.service
            return ServiceTemplate(
                name=getattr(s, "name", "Desenvolvimento e Automações"),
                tagline=getattr(s, "tagline", ""),
                description=getattr(
                    s,
                    "description",
                    "Criação de automações, sites e soluções digitais personalizadas",
                ),
                benefits=getattr(
                    s,
                    "benefits",
                    [
                        "Economiza tempo e dinheiro",
                        "Aumenta produtividade",
                        "Solução sob medida para seu negócio",
                    ],
                ),
                price_range=getattr(s, "price_range", "A combinar"),
                portfolio_url=getattr(s, "portfolio_url", ""),
                whatsapp=getattr(s, "whatsapp", ""),
            )
        return ServiceTemplate(
            name="Desenvolvimento e Automações",
            description="Criação de automações, sites e soluções digitais personalizadas",
            benefits=["Economiza tempo e dinheiro", "Aumenta produtividade", "Solução sob medida"],
            price_range="A combinar",
        )

    def _load_email_config(self, cfg) -> EmailConfig:
        if cfg and hasattr(cfg, "email"):
            e = cfg.email
            return EmailConfig(
                smtp_host=getattr(e, "smtp_host", "smtp.gmail.com"),
                smtp_port=getattr(e, "smtp_port", 587),
                use_tls=getattr(e, "use_tls", True),
                username=getattr(e, "username", ""),
                password=getattr(e, "password", ""),
                from_name=getattr(e, "from_name", ""),
                reply_to=getattr(e, "reply_to", ""),
            )
        return EmailConfig()

    async def find_leads(self, sector: str, city: str, max_results: int = 20) -> list:
        return await self._prospecting.find_leads(sector, city, max_results)

    def list_leads(
        self, status: str = "", sector: str = "", city: str = "", limit: int = 50
    ) -> list:
        return self._prospecting.list_leads(status=status, sector=sector, city=city, limit=limit)

    async def preview_email(self, lead_id: str) -> dict:
        lead = self._db.get(lead_id)
        if not lead:
            return {"error": f"Lead não encontrado: {lead_id}"}
        return await self._outreach.preview_email(lead)

    async def send_to_lead(self, lead_id: str, dry_run: bool = False) -> dict:
        lead = self._db.get(lead_id)
        if not lead:
            return {"success": False, "error": f"Lead não encontrado: {lead_id}"}
        return await self._outreach.send_to_lead(lead, dry_run=dry_run)

    async def send_batch(
        self, max_sends: int = 10, dry_run: bool = False, status: str = "new"
    ) -> list:
        leads = self.list_leads(status=status, limit=100)
        return await self._outreach.send_batch(leads, max_sends=max_sends, dry_run=dry_run)

    async def send_followups(self, days: int = 7, max_sends: int = 10) -> list:
        return await self._outreach.send_followups(days_threshold=days, max_sends=max_sends)

    def update_lead_status(self, lead_id: str, status: str, notes: str = "") -> None:
        self._db.update_status(lead_id, status, notes)

    def export_csv(self, path: str = "leads.csv", status: str = "") -> int:
        return self._prospecting.export_csv(path, status)

    @property
    def stats(self) -> dict:
        return {
            "leads": self._db.stats,
            "email": self._outreach._sender.stats if self._outreach else {},
            "service": self._service.name if self._service else "",
        }

    async def shutdown(self) -> None:
        if self._prospecting:
            await self._prospecting.shutdown()
        if self._outreach:
            await self._outreach.shutdown()
        logger.info("Sales Manager encerrado")


def register_sales_tools(registry, sales_manager: SalesManager) -> None:
    """Registra todas as sales tools no ToolRegistry."""
    from tools.tool_registry import ToolDefinition

    async def sales_find_leads(sector: str, city: str, max_results: int = 20) -> dict:
        leads = await sales_manager.find_leads(sector, city, max_results)
        return {
            "found": len(leads),
            "leads": [
                {"id": l.id, "name": l.company_name, "email": l.email, "score": l.score}
                for l in leads[:10]
            ],
        }

    async def sales_list_leads(
        status: str = "new", sector: str = "", city: str = "", limit: int = 20
    ) -> list:
        leads = sales_manager.list_leads(status=status, sector=sector, city=city, limit=limit)
        return [
            {
                "id": l.id,
                "name": l.company_name,
                "email": l.email,
                "phone": l.phone,
                "score": l.score,
                "status": l.status,
            }
            for l in leads
        ]

    async def sales_preview_email(lead_id: str) -> dict:
        return await sales_manager.preview_email(lead_id)

    async def sales_send_to_lead(lead_id: str, dry_run: bool = True) -> dict:
        return await sales_manager.send_to_lead(lead_id, dry_run=dry_run)

    async def sales_send_batch(max_sends: int = 5, dry_run: bool = True) -> list:
        return await sales_manager.send_batch(max_sends=max_sends, dry_run=dry_run)

    async def sales_followups(days: int = 7, max_sends: int = 5) -> list:
        return await sales_manager.send_followups(days=days, max_sends=max_sends)

    async def sales_update_lead(lead_id: str, status: str, notes: str = "") -> dict:
        sales_manager.update_lead_status(lead_id, status, notes)
        return {"success": True, "lead_id": lead_id, "status": status}

    async def sales_export_csv(path: str = "leads.csv") -> dict:
        count = sales_manager.export_csv(path)
        return {"success": True, "path": path, "count": count}

    async def sales_stats() -> dict:
        return sales_manager.stats

    entries = [
        ("sales.find_leads", "Busca empresas por setor e cidade", sales_find_leads, "medium"),
        ("sales.list_leads", "Lista leads salvos com filtros", sales_list_leads, "safe"),
        (
            "sales.preview_email",
            "Gera pré-visualização de email p/ lead",
            sales_preview_email,
            "safe",
        ),
        ("sales.send_to_lead", "Envia email para um lead específico", sales_send_to_lead, "medium"),
        ("sales.send_batch", "Envia emails em lote para leads novos", sales_send_batch, "medium"),
        ("sales.followups", "Envia follow-ups para leads sem resposta", sales_followups, "medium"),
        ("sales.update_lead", "Atualiza status de um lead", sales_update_lead, "safe"),
        ("sales.export_csv", "Exporta leads para CSV", sales_export_csv, "safe"),
        ("sales.stats", "Estatísticas de leads e envios", sales_stats, "safe"),
    ]
    for name, desc, handler, risk in entries:
        registry.register(
            ToolDefinition(name=name, description=desc, handler=handler, risk_level=risk)
        )
    logger.info(f"Sales tools registradas: {len(entries)}")


async def handle_sales_command(args: str, manager: SalesManager) -> None:
    """Handler do comando /vendas no CLI."""
    RESET = "\033[0m"
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    DIM = "\033[2m"
    BOLD = "\033[1m"
    c = lambda t, col="": f"{col}{t}{RESET}" if col else t

    parts = args.strip().split(maxsplit=1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if not args or sub == "help":
        print(c("\n  /vendas find <setor> em <cidade>  — busca leads", CYAN))
        print(c("  /vendas lista [status]             — lista leads", CYAN))
        print(c("  /vendas preview <lead_id>          — pré-visualiza email", CYAN))
        print(c("  /vendas enviar <lead_id>           — envia email (real)", CYAN))
        print(c("  /vendas lote [N]                   — envia N emails (dry-run)", CYAN))
        print(c("  /vendas followup [dias]            — follow-ups pendentes", CYAN))
        print(c("  /vendas exportar [arquivo.csv]     — exporta leads", CYAN))
        print(c("  /vendas stats                      — estatísticas\n", CYAN))
        return

    if sub == "find":
        m = __import__("re").search(r"(.+?)\s+em\s+(.+)", rest, __import__("re").I)
        if not m:
            print(c("  Uso: /vendas find <setor> em <cidade>\n", YELLOW))
            return
        sector, city = m.group(1).strip(), m.group(2).strip()
        print(c(f"\n  Buscando '{sector}' em '{city}'...\n", CYAN))
        count = [0]

        def prog(n, name):
            count[0] = n
            print(c(f"  [{n}] {name[:50]}", DIM))

        leads = await manager.find_leads(sector, city, max_results=20)
        new_count = sum(1 for l in leads if l.email)
        print(c(f"\n  {len(leads)} encontrados | {new_count} com email\n", GREEN))

    elif sub == "lista":
        status = rest or "new"
        leads = manager.list_leads(status=status, limit=30)
        print(c(f"\n  Leads [{status}]: {len(leads)}\n", BOLD))
        for l in leads[:20]:
            score_color = GREEN if l.score >= 0.5 else YELLOW
            print(
                c(f"  [{l.id}] ", DIM)
                + c(f"{l.company_name[:30]:<30}", CYAN)
                + c(f" {l.email[:25]:<25}", DIM)
                + c(f" score={l.score:.0%}", score_color)
            )
        print()

    elif sub == "preview":
        if not rest:
            print(c("  Uso: /vendas preview <lead_id>\n", YELLOW))
            return
        print(c("\n  Gerando pré-visualização...\n", CYAN))
        result = await manager.preview_email(rest)
        if "error" in result:
            print(c(f"  Erro: {result['error']}\n", RED))
            return
        print(c(f"  Assunto: {result.get('subject', '')}\n", BOLD))
        print(c("  Corpo:\n", BOLD))
        for line in result.get("body_text", "").splitlines():
            print(f"  {line}")
        print()

    elif sub == "enviar":
        if not rest:
            print(c("  Uso: /vendas enviar <lead_id>\n", YELLOW))
            return
        loop = asyncio.get_running_loop()
        print(c(f"\n  Confirmar envio REAL para lead {rest}? (s/n): ", YELLOW), end="")
        confirm = (await loop.run_in_executor(None, input)).strip().lower()
        if confirm != "s":
            print(c("  Cancelado.\n", DIM))
            return
        result = await manager.send_to_lead(rest, dry_run=False)
        if result["success"]:
            print(c(f"\n  Enviado para {result.get('to', '')}\n", GREEN))
        else:
            print(c(f"\n  Erro: {result.get('error', '')}\n", RED))

    elif sub == "lote":
        n = int(rest) if rest.isdigit() else 5
        print(c(f"\n  Simulando envio de {n} emails (dry-run)...\n", CYAN))
        results = await manager.send_batch(max_sends=n, dry_run=True)
        ok = sum(1 for r in results if r.get("success"))
        print(c(f"  {ok}/{len(results)} emails gerados (dry-run — nenhum enviado)\n", GREEN))
        for r in results[:5]:
            print(c(f"  → {r.get('lead', '?')}: {r.get('subject', '')[:50]}", DIM))
        print()

    elif sub == "followup":
        days = int(rest) if rest.isdigit() else 7
        print(c(f"\n  Enviando follow-ups (leads sem resposta há {days}+ dias)...\n", CYAN))
        results = await manager.send_followups(days=days, max_sends=10)
        print(c(f"  {len(results)} follow-up(s) enviado(s)\n", GREEN))

    elif sub == "exportar":
        path = rest or "leads.csv"
        count = manager.export_csv(path)
        print(c(f"\n  {count} leads exportados → {path}\n", GREEN))

    elif sub == "stats":
        s = manager.stats
        leads_s = s["leads"]
        email_s = s["email"]
        print(c("\n  ╔═══ VENDAS / PROSPECÇÃO ═══════════════════╗", CYAN))
        print(c(f"  ║  Serviço:     {s['service']}", CYAN))
        print(c(f"  ║  Total leads: {leads_s.get('total', 0)}", CYAN))
        for status, n in leads_s.get("by_status", {}).items():
            print(c(f"  ║    {status:<12} {n}", DIM))
        print(
            c(
                f"  ║  Emails hoje: {email_s.get('sent_today', 0)}/{email_s.get('max_per_day', 50)}",
                CYAN,
            )
        )
        print(c("  ╚═══════════════════════════════════════════╝\n", CYAN))
    else:
        print(c(f"  Subcomando desconhecido: {sub}. Use /vendas help\n", YELLOW))
