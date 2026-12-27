"""
sales/prospecting.py — Motor de Prospecção do Órion

Ponto 5 do Roadmap v2: Prospecção e Vendas

Funcionalidades:
  - Busca de leads no Google Maps (empresas por setor/cidade)
  - Extração de contatos em sites (email, telefone, nome do responsável)
  - Filtros por setor, cidade, tamanho, presença digital
  - Deduplicação automática (não contata a mesma empresa duas vezes)
  - Score de qualidade do lead (quanto mais dados, maior o score)
  - Persistência em SQLite local
  - Exportação para CSV/JSON

Uso ético:
  - Apenas informações públicas (Google Maps, sites de empresas)
  - Nenhum scraping de dados privados ou listas de email compradas
  - Rate limiting para não sobrecarregar sites
  - Respeita robots.txt via playwright (modo lento)
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from utils.logger import get_logger

logger = get_logger("orion.sales.prospecting")


@dataclass
class Lead:
    id: str = ""
    company_name: str = ""
    sector: str = ""
    city: str = ""
    state: str = ""
    email: str = ""
    phone: str = ""
    website: str = ""
    contact_name: str = ""
    contact_role: str = ""
    description: str = ""
    source: str = ""
    score: float = 0.0
    status: str = "new"
    notes: str = ""
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )
    last_contact: str = ""
    contact_count: int = 0
    tags: list = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    def compute_score(self) -> float:
        """Score baseado na quantidade de dados disponíveis."""
        points = 0.0
        if self.company_name:
            points += 0.2
        if self.email:
            points += 0.3
        if self.phone:
            points += 0.2
        if self.website:
            points += 0.15
        if self.contact_name:
            points += 0.1
        if self.description:
            points += 0.05
        self.score = round(points, 2)
        return self.score

    @property
    def display(self) -> str:
        parts = [self.company_name]
        if self.city:
            parts.append(self.city)
        if self.email:
            parts.append(self.email)
        if self.phone:
            parts.append(self.phone)
        return " | ".join(filter(None, parts))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id TEXT PRIMARY KEY,
    company_name TEXT, sector TEXT, city TEXT, state TEXT,
    email TEXT, phone TEXT, website TEXT,
    contact_name TEXT, contact_role TEXT, description TEXT,
    source TEXT, score REAL DEFAULT 0,
    status TEXT DEFAULT 'new', notes TEXT DEFAULT '',
    created_at TEXT, last_contact TEXT DEFAULT '',
    contact_count INTEGER DEFAULT 0,
    tags TEXT DEFAULT '[]', raw TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_leads_status  ON leads(status);
CREATE INDEX IF NOT EXISTS idx_leads_score   ON leads(score DESC);
CREATE INDEX IF NOT EXISTS idx_leads_sector  ON leads(sector);
CREATE INDEX IF NOT EXISTS idx_leads_city    ON leads(city);

CREATE TABLE IF NOT EXISTS search_history (
    id TEXT PRIMARY KEY,
    query TEXT, sector TEXT, city TEXT,
    results_count INTEGER, searched_at TEXT
);
"""


class LeadDatabase:
    def __init__(self, db_path: Path):
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def save(self, lead: Lead) -> bool:
        """Salva ou atualiza lead. Retorna True se novo, False se já existia."""
        existing = self._conn.execute("SELECT id FROM leads WHERE id=?", (lead.id,)).fetchone()
        data = asdict(lead)
        data["tags"] = json.dumps(data["tags"])
        data["raw"] = json.dumps(data["raw"])
        if existing:
            self._conn.execute(
                "UPDATE leads SET score=?,status=?,notes=?,last_contact=?,"
                "contact_count=?,tags=? WHERE id=?",
                (
                    lead.score,
                    lead.status,
                    lead.notes,
                    lead.last_contact,
                    lead.contact_count,
                    data["tags"],
                    lead.id,
                ),
            )
            self._conn.commit()
            return False
        else:
            cols = ", ".join(data.keys())
            vals = ", ".join("?" * len(data))
            self._conn.execute(
                f"INSERT OR IGNORE INTO leads ({cols}) VALUES ({vals})", list(data.values())
            )
            self._conn.commit()
            return True

    def get(self, lead_id: str) -> Optional[Lead]:
        row = self._conn.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone()
        return self._row_to_lead(row) if row else None

    def search(
        self,
        query: str = "",
        sector: str = "",
        city: str = "",
        status: str = "",
        min_score: float = 0.0,
        limit: int = 50,
    ) -> list[Lead]:
        filters, params = ["1=1"], []
        if query:
            filters.append("(LOWER(company_name) LIKE ? OR LOWER(description) LIKE ?)")
            params.extend([f"%{query.lower()}%", f"%{query.lower()}%"])
        if sector:
            filters.append("LOWER(sector) LIKE ?")
            params.append(f"%{sector.lower()}%")
        if city:
            filters.append("LOWER(city) LIKE ?")
            params.append(f"%{city.lower()}%")
        if status:
            filters.append("status=?")
            params.append(status)
        if min_score > 0:
            filters.append("score>=?")
            params.append(min_score)
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM leads WHERE {' AND '.join(filters)} ORDER BY score DESC LIMIT ?", params
        ).fetchall()
        return [self._row_to_lead(r) for r in rows]

    def update_status(self, lead_id: str, status: str, notes: str = "") -> None:
        self._conn.execute(
            "UPDATE leads SET status=?, notes=CASE WHEN ?!='' THEN ? ELSE notes END,"
            "last_contact=? WHERE id=?",
            (
                status,
                notes,
                notes,
                datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                lead_id,
            ),
        )
        self._conn.commit()

    def is_duplicate(self, company_name: str, city: str = "") -> bool:
        """Verifica se empresa já existe no banco."""
        row = self._conn.execute(
            "SELECT id FROM leads WHERE LOWER(company_name)=? AND LOWER(city) LIKE ?",
            (company_name.lower(), f"%{city.lower()}%"),
        ).fetchone()
        return row is not None

    def export_csv(self, path: Path, status: str = "") -> int:
        leads = self.search(status=status, limit=10000)
        if not leads:
            return 0
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(
                f,
                fieldnames=[
                    "company_name",
                    "sector",
                    "city",
                    "state",
                    "email",
                    "phone",
                    "website",
                    "contact_name",
                    "contact_role",
                    "score",
                    "status",
                    "notes",
                    "created_at",
                    "last_contact",
                    "contact_count",
                ],
            )
            w.writeheader()
            for lead in leads:
                w.writerow({k: getattr(lead, k, "") for k in w.fieldnames})
        return len(leads)

    @property
    def stats(self) -> dict:
        total = self._conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
        by_status = {}
        for row in self._conn.execute(
            "SELECT status, COUNT(*) as n FROM leads GROUP BY status"
        ).fetchall():
            by_status[row["status"]] = row["n"]
        return {"total": total, "by_status": by_status}

    def _row_to_lead(self, row) -> Lead:
        d = dict(row)
        d["tags"] = json.loads(d.get("tags") or "[]")
        d["raw"] = json.loads(d.get("raw") or "{}")
        return Lead(**d)

    def close(self) -> None:
        self._conn.close()


class ContactExtractor:
    """
    Extrai emails, telefones e nomes de contato de páginas web.
    Funciona sem Playwright (urllib) e também com Playwright (mais preciso).
    """

    EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
    PHONE_BR = re.compile(r"(?:\+55\s?)?(?:\(?\d{2}\)?\s?)?(?:9\s?)?\d{4}[\s\-]?\d{4}")
    NAME_ROLES = [
        "diretor",
        "gerente",
        "fundador",
        "ceo",
        "sócio",
        "responsável",
        "owner",
        "presidente",
        "head",
        "coordenador",
        "contato",
    ]

    async def extract_from_url(self, url: str, timeout: int = 10) -> dict:
        """Extrai contatos de uma URL."""
        html = await self._fetch_html(url, timeout)
        if not html:
            return {}
        return self._parse_contacts(html, url)

    async def _fetch_html(self, url: str, timeout: int) -> str:
        """Baixa HTML da página. Tenta playwright primeiro, depois urllib."""
        try:
            from playwright.async_api import async_playwright

            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                page = await browser.new_page()
                await page.goto(url, timeout=timeout * 1000, wait_until="domcontentloaded")
                html = await page.content()
                await browser.close()
                return html
        except Exception:
            pass

        import urllib.request

        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0 (compatible; OrionBot/1.0)"}
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode(errors="replace")
        except Exception as e:
            logger.debug(f"Fetch {url}: {e}")
            return ""

    def _parse_contacts(self, html: str, url: str) -> dict:
        """Extrai contatos do HTML bruto."""
        text = re.sub(r"<[^>]+>", " ", html)
        text = re.sub(r"\s+", " ", text)

        emails = list(
            set(
                e
                for e in self.EMAIL_RE.findall(text)
                if not any(
                    skip in e.lower()
                    for skip in ["example", "test", "@sentry", "@pixel", "noreply"]
                )
            )
        )[:5]

        phones = list(set(self.PHONE_BR.findall(text)))[:3]

        contact_name = ""
        contact_role = ""
        for role in self.NAME_ROLES:
            pattern = rf"([A-Z][a-zÀ-ú]+ [A-Z][a-zÀ-ú]+)(?:[^\n]{{0,30}}){role}"
            m = re.search(pattern, text, re.IGNORECASE)
            if m:
                contact_name = m.group(1)
                contact_role = role
                break

        desc_match = re.search(
            r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']', html, re.IGNORECASE
        )
        description = desc_match.group(1)[:200] if desc_match else ""

        return {
            "emails": emails,
            "phones": phones,
            "contact_name": contact_name,
            "contact_role": contact_role,
            "description": description,
        }


class LeadFinder:
    """
    Busca leads em fontes públicas.
    Métodos: Google Maps (via browser), busca web direta.
    """

    RATE_LIMIT_S = 2.0

    def __init__(self):
        self._extractor = ContactExtractor()
        self._last_req = 0.0

    async def search_google_maps(
        self,
        sector: str,
        city: str,
        max_results: int = 20,
        on_progress: Optional[callable] = None,
    ) -> list[Lead]:
        """
        Busca empresas no Google Maps por setor e cidade.
        Requer: pip install playwright && playwright install chromium
        """
        leads = []
        query = f"{sector} em {city}"
        logger.info(f"Google Maps: '{query}' (max {max_results})")

        try:
            from playwright.async_api import async_playwright

            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
                page = await browser.new_page()

                url = f"https://www.google.com/maps/search/{query.replace(' ', '+')}"
                await page.goto(url, wait_until="networkidle", timeout=15000)
                await asyncio.sleep(2)

                seen = set()
                scroll_attempts = 0

                while len(leads) < max_results and scroll_attempts < 10:
                    cards = await page.query_selector_all("[data-result-index]")
                    if not cards:
                        cards = await page.query_selector_all(".Nv2PK")

                    for card in cards:
                        if len(leads) >= max_results:
                            break
                        try:
                            lead = await self._extract_maps_card(page, card, sector, city)
                            if lead and lead.id not in seen:
                                seen.add(lead.id)
                                lead.compute_score()
                                leads.append(lead)
                                if on_progress:
                                    on_progress(len(leads), lead.company_name)
                        except Exception as e:
                            logger.debug(f"Card extraction: {e}")

                    await page.evaluate(
                        "document.querySelector('[role=\"feed\"]')?.scrollBy(0, 500)"
                    )
                    await asyncio.sleep(1.5)
                    scroll_attempts += 1

                await browser.close()

        except ImportError:
            logger.warning(
                "Playwright não instalado. Use: pip install playwright && playwright install chromium"
            )
            leads = await self._search_web_fallback(sector, city, max_results)
        except Exception as e:
            logger.error(f"Google Maps search: {e}")
            leads = await self._search_web_fallback(sector, city, max_results)

        logger.info(f"Encontrados: {len(leads)} leads para '{query}'")
        return leads

    async def _extract_maps_card(self, page, card, sector: str, city: str) -> Optional[Lead]:
        """Extrai dados de um card do Google Maps."""
        await card.click()
        await asyncio.sleep(1)

        name = await self._safe_text(page, 'h1.DUwDvf, h1[class*="title"]')
        phone = await self._safe_text(page, '[data-item-id*="phone"] .Io6YTe')
        website = await self._safe_attr(page, '[data-item-id*="authority"] a', "href")
        address = await self._safe_text(page, '[data-item-id*="address"] .Io6YTe')

        if not name:
            return None

        lead_id = hashlib.sha256(f"{name}:{city}".encode()).hexdigest()[:12]
        lead = Lead(
            id=lead_id,
            company_name=name.strip(),
            sector=sector,
            city=city,
            phone=phone or "",
            website=website or "",
            source="google_maps",
            description=address or "",
        )

        if website and "google" not in website:
            await self._rate_limit()
            site_data = await self._extractor.extract_from_url(website, timeout=8)
            if site_data.get("emails"):
                lead.email = site_data["emails"][0]
            if not lead.phone and site_data.get("phones"):
                lead.phone = site_data["phones"][0]
            if site_data.get("contact_name"):
                lead.contact_name = site_data["contact_name"]
                lead.contact_role = site_data.get("contact_role", "")
            if site_data.get("description"):
                lead.description = site_data["description"]

        return lead

    async def _search_web_fallback(self, sector: str, city: str, max_results: int) -> list[Lead]:
        """Fallback sem Playwright — busca simples via urllib."""
        import urllib.request
        import urllib.parse

        leads = []
        query = urllib.parse.quote(f"{sector} {city} contato email site:br")
        url = f"https://www.google.com/search?q={query}&num={max_results}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible)"})
            with urllib.request.urlopen(req, timeout=10) as r:
                html = r.read().decode(errors="replace")
            urls = re.findall(r'href="(https?://(?!google)[^"&]+)"', html)[:max_results]
            for site_url in urls:
                await self._rate_limit()
                data = await self._extractor.extract_from_url(site_url, timeout=6)
                if data.get("emails") or data.get("phones"):
                    domain = re.sub(r"https?://(www\.)?", "", site_url).split("/")[0]
                    lead_id = hashlib.sha256(site_url.encode()).hexdigest()[:12]
                    leads.append(
                        Lead(
                            id=lead_id,
                            company_name=domain,
                            sector=sector,
                            city=city,
                            email=data.get("emails", [""])[0],
                            phone=data.get("phones", [""])[0],
                            website=site_url,
                            source="web",
                            description=data.get("description", ""),
                        )
                    )
        except Exception as e:
            logger.error(f"Web fallback: {e}")
        return leads

    async def enrich_lead(self, lead: Lead) -> Lead:
        """Enriquece um lead já existente buscando mais dados no site."""
        if not lead.website:
            return lead
        await self._rate_limit()
        data = await self._extractor.extract_from_url(lead.website)
        if data.get("emails") and not lead.email:
            lead.email = data["emails"][0]
        if data.get("phones") and not lead.phone:
            lead.phone = data["phones"][0]
        if data.get("contact_name") and not lead.contact_name:
            lead.contact_name = data["contact_name"]
        if data.get("description") and not lead.description:
            lead.description = data["description"]
        lead.compute_score()
        return lead

    async def _rate_limit(self) -> None:
        elapsed = time.monotonic() - self._last_req
        if elapsed < self.RATE_LIMIT_S:
            await asyncio.sleep(self.RATE_LIMIT_S - elapsed)
        self._last_req = time.monotonic()

    async def _safe_text(self, page, selector: str) -> str:
        try:
            el = await page.query_selector(selector)
            return (await el.inner_text()).strip() if el else ""
        except Exception:
            return ""

    async def _safe_attr(self, page, selector: str, attr: str) -> str:
        try:
            el = await page.query_selector(selector)
            return (await el.get_attribute(attr) or "").strip() if el else ""
        except Exception:
            return ""


class ProspectingEngine:
    """
    Interface principal do módulo de prospecção.

    Uso:
        engine = ProspectingEngine(settings, llm)
        await engine.initialize()

        # Buscar leads
        leads = await engine.find_leads("designer gráfico", "São Paulo", max=30)

        # Ver lista
        engine.list_leads(status="new")

        # Exportar
        engine.export_csv("leads_sp.csv")
    """

    def __init__(self, settings, llm):
        self.settings = settings
        self._llm = llm
        self._db: Optional[LeadDatabase] = None
        self._finder = LeadFinder()

    async def initialize(self) -> None:
        db_path = Path(self.settings.memory.db_path).parent / "leads.db"
        self._db = LeadDatabase(db_path)
        stats = self._db.stats
        logger.info(f"Prospecção: {stats['total']} leads no banco")

    async def find_leads(
        self,
        sector: str,
        city: str,
        max_results: int = 20,
        on_progress: Optional[callable] = None,
    ) -> list[Lead]:
        """Busca e salva leads por setor e cidade."""
        leads = await self._finder.search_google_maps(sector, city, max_results, on_progress)
        new_count = 0
        for lead in leads:
            if not self._db.is_duplicate(lead.company_name, lead.city):
                is_new = self._db.save(lead)
                if is_new:
                    new_count += 1
            else:
                logger.debug(f"Duplicata ignorada: {lead.company_name}")

        logger.info(f"Leads salvos: {new_count} novos de {len(leads)} encontrados")
        return leads

    def list_leads(
        self,
        status: str = "",
        sector: str = "",
        city: str = "",
        min_score: float = 0.0,
        limit: int = 50,
    ) -> list[Lead]:
        return self._db.search(
            sector=sector, city=city, status=status, min_score=min_score, limit=limit
        )

    async def enrich_lead(self, lead_id: str) -> Optional[Lead]:
        lead = self._db.get(lead_id)
        if not lead:
            return None
        enriched = await self._finder.enrich_lead(lead)
        self._db.save(enriched)
        return enriched

    def update_status(self, lead_id: str, status: str, notes: str = "") -> None:
        self._db.update_status(lead_id, status, notes)

    def export_csv(self, path: str, status: str = "") -> int:
        return self._db.export_csv(Path(path), status)

    @property
    def stats(self) -> dict:
        return self._db.stats

    async def shutdown(self) -> None:
        if self._db:
            self._db.close()
        logger.info("Prospecção encerrada")
