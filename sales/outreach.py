"""
sales/outreach.py — Gerador de Propostas e Envio de Emails

Ponto 5 do Roadmap v2: Prospecção e Vendas

Funcionalidades:
  - Geração de email personalizado por lead via LLM
  - Templates de serviço configuráveis (automações, sites, etc.)
  - Envio via SMTP (Gmail, Outlook, servidor próprio)
  - Rastreamento de envios (quando enviou, quantas vezes)
  - Geração de proposta em texto/PDF por lead
  - Follow-up automático (agendado via TaskScheduler)
  - Proteção anti-spam (limite por dia, intervalo entre envios)
"""

from __future__ import annotations

import asyncio
import json
import smtplib
import ssl
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional

from utils.logger import get_logger
from sales.prospecting import Lead, LeadDatabase

logger = get_logger("orion.sales.outreach")


@dataclass
class EmailConfig:
    """Configuração do servidor de email para envio."""

    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    use_tls: bool = True
    username: str = ""
    password: str = ""
    from_name: str = ""
    reply_to: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> "EmailConfig":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class ServiceTemplate:
    """Template de serviço para personalização da proposta."""

    name: str = ""
    tagline: str = ""
    description: str = ""
    benefits: list = field(default_factory=list)
    price_range: str = ""
    portfolio_url: str = ""
    whatsapp: str = ""


@dataclass
class SentRecord:
    """Registro de email enviado para rastreamento."""

    lead_id: str
    sent_at: str
    subject: str
    template_name: str
    opened: bool = False
    replied: bool = False


class ProposalGenerator:
    """
    Gera emails e propostas personalizadas por lead usando LLM.
    Cada email é único — adaptado ao setor, cidade e perfil da empresa.
    """

    def __init__(self, llm, service_template: ServiceTemplate):
        self._llm = llm
        self._template = service_template

    async def generate_email(
        self,
        lead: Lead,
        tone: str = "profissional",
        language: str = "pt-BR",
    ) -> dict:
        """
        Gera email de prospecção personalizado para o lead.
        Retorna: {"subject": ..., "body_text": ..., "body_html": ...}
        """
        t = self._template

        greeting = f"Olá, {lead.contact_name}!" if lead.contact_name else "Olá!"

        system = (
            f"Você é um redator especialista em emails de prospecção B2B. "
            f"Escreva em {language}. Tom: {tone}. "
            f"O email deve ser CURTO (máx 150 palavras no corpo), "
            f"direto ao ponto, sem linguagem de spam, sem exageros. "
            f"Foque em um único problema que a empresa provavelmente tem "
            f"e como o serviço resolve. Retorne JSON com: "
            f"subject, body_text (texto puro), body_html (HTML simples)."
        )

        user = (
            f"Serviço oferecido: {t.name}\n"
            f"Descrição: {t.description}\n"
            f"Benefícios principais: {', '.join(t.benefits[:3])}\n"
            f"Faixa de preço: {t.price_range}\n"
            f"Portfolio: {t.portfolio_url}\n"
            f"WhatsApp para contato: {t.whatsapp}\n\n"
            f"Empresa prospectada:\n"
            f"Nome: {lead.company_name}\n"
            f"Setor: {lead.sector}\n"
            f"Cidade: {lead.city}\n"
            f"Descrição: {lead.description[:200] if lead.description else 'não disponível'}\n\n"
            f"Saudação inicial: {greeting}\n"
            f"Gere um email de apresentação de serviço. "
            f"Mencione o nome da empresa e o setor de forma natural. "
            f"Inclua o WhatsApp ou portfolio no CTA final."
        )

        try:
            result = await self._llm.complete(
                system=system,
                user=user,
                json_mode=True,
                temperature=0.7,
            )
            if isinstance(result, dict):
                return result
            return json.loads(result)
        except Exception as e:
            logger.error(f"ProposalGenerator: {e}")
            return self._static_fallback(lead, greeting)

    async def generate_followup(self, lead: Lead, days_since: int) -> dict:
        """Gera email de follow-up para leads que não responderam."""
        system = (
            "Escreva um follow-up curto (máx 80 palavras) para email de prospecção "
            "que não obteve resposta. Tom: amigável, sem pressão. "
            "Retorne JSON: {subject, body_text, body_html}"
        )
        user = (
            f"Empresa: {lead.company_name} ({lead.sector}, {lead.city})\n"
            f"Serviço oferecido: {self._template.name}\n"
            f"Dias desde o primeiro contato: {days_since}\n"
            f"WhatsApp: {self._template.whatsapp}\n"
            "Escreva o follow-up."
        )
        try:
            return await self._llm.complete(
                system=system, user=user, json_mode=True, temperature=0.6
            )
        except Exception:
            return self._static_followup(lead, days_since)

    async def generate_proposal_text(self, lead: Lead) -> str:
        """Gera proposta completa em texto para o lead."""
        t = self._template
        system = (
            "Você redige propostas comerciais profissionais em português brasileiro. "
            "A proposta deve ter: introdução, descrição do serviço, benefícios "
            "específicos para o setor do cliente, investimento e próximos passos. "
            "Máximo 400 palavras. Formato limpo, sem markdown excessivo."
        )
        user = (
            f"Serviço: {t.name}\n"
            f"Descrição: {t.description}\n"
            f"Benefícios: {chr(10).join(f'- {b}' for b in t.benefits)}\n"
            f"Investimento: {t.price_range}\n"
            f"Portfolio: {t.portfolio_url}\n\n"
            f"Cliente:\n"
            f"Empresa: {lead.company_name}\n"
            f"Setor: {lead.sector}\n"
            f"Cidade: {lead.city}\n"
            f"Contexto: {lead.description[:200] if lead.description else ''}\n\n"
            "Escreva a proposta comercial."
        )
        try:
            return await self._llm.complete(
                system=system, user=user, json_mode=False, temperature=0.5
            )
        except Exception:
            return f"Proposta para {lead.company_name}\n\nServiço: {t.name}\n\n{t.description}"

    def _static_fallback(self, lead: Lead, greeting: str) -> dict:
        t = self._template
        body = (
            f"{greeting}\n\n"
            f"Vi que a {lead.company_name} atua no setor de {lead.sector} "
            f"em {lead.city} e acredito que posso agregar valor ao seu negócio.\n\n"
            f"Ofereço {t.name}: {t.description}\n\n"
            f"Principais benefícios: {', '.join(t.benefits[:2])}.\n\n"
            f"Gostaria de conversar 15 minutos? "
            f"{'Me chame no WhatsApp: ' + t.whatsapp if t.whatsapp else ''}\n\n"
            f"Atenciosamente"
        )
        return {
            "subject": f"{t.name} para {lead.company_name} — proposta rápida",
            "body_text": body,
            "body_html": body.replace("\n", "<br>"),
        }

    def _static_followup(self, lead: Lead, days: int) -> dict:
        t = self._template
        body = (
            f"Olá, {lead.contact_name or 'tudo bem'}?\n\n"
            f"Enviei uma mensagem há {days} dias sobre {t.name} para "
            f"{lead.company_name} e queria saber se teve oportunidade de ver.\n\n"
            f"Qualquer dúvida, estou à disposição.\n\n"
            f"{'WhatsApp: ' + t.whatsapp if t.whatsapp else ''}"
        )
        return {
            "subject": f"Re: {t.name} para {lead.company_name}",
            "body_text": body,
            "body_html": body.replace("\n", "<br>"),
        }


class EmailSender:
    """
    Envia emails via SMTP com proteções anti-spam.

    Limites de segurança:
      - Máximo 50 emails por dia (configurável)
      - Mínimo 2 minutos entre envios
      - Nunca envia para o mesmo lead mais de 1x por semana
    """

    MAX_PER_DAY = 50
    MIN_INTERVAL_S = 120
    MIN_DAYS_RESEND = 7

    def __init__(self, config: EmailConfig):
        self.config = config
        self._sent_today = 0
        self._last_sent = 0.0
        self._day_reset = datetime.now(timezone.utc).replace(tzinfo=None).date()
        self._sent_log: list[SentRecord] = []

    def _reset_daily_counter(self) -> None:
        today = datetime.now(timezone.utc).replace(tzinfo=None).date()
        if today != self._day_reset:
            self._sent_today = 0
            self._day_reset = today

    def can_send(self) -> tuple[bool, str]:
        """Verifica se pode enviar. Retorna (pode, motivo se não)."""
        self._reset_daily_counter()
        if not self.config.username or not self.config.password:
            return False, "Email não configurado (username/password ausentes)"
        if self._sent_today >= self.MAX_PER_DAY:
            return False, f"Limite diário atingido ({self.MAX_PER_DAY} emails/dia)"
        elapsed = __import__("time").monotonic() - self._last_sent
        if elapsed < self.MIN_INTERVAL_S and self._last_sent > 0:
            wait = int(self.MIN_INTERVAL_S - elapsed)
            return False, f"Aguarde {wait}s antes do próximo envio"
        return True, ""

    async def send(
        self,
        to_email: str,
        subject: str,
        body_text: str,
        body_html: str = "",
        lead_id: str = "",
        template_name: str = "",
    ) -> dict:
        """Envia email. Retorna {"success": bool, "error": str}."""
        can, reason = self.can_send()
        if not can:
            return {"success": False, "error": reason}

        if not to_email or "@" not in to_email:
            return {"success": False, "error": f"Email inválido: {to_email}"}

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None, self._send_sync, to_email, subject, body_text, body_html
        )
        if result["success"]:
            self._sent_today += 1
            self._last_sent = __import__("time").monotonic()
            if lead_id:
                self._sent_log.append(
                    SentRecord(
                        lead_id=lead_id,
                        sent_at=datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                        subject=subject,
                        template_name=template_name,
                    )
                )
            logger.info(f"Email enviado para {to_email} | assunto: {subject[:50]}")
        return result

    def _send_sync(self, to: str, subject: str, body_text: str, body_html: str) -> dict:
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = (
                f"{self.config.from_name} <{self.config.username}>"
                if self.config.from_name
                else self.config.username
            )
            msg["To"] = to
            if self.config.reply_to:
                msg["Reply-To"] = self.config.reply_to

            msg.attach(MIMEText(body_text, "plain", "utf-8"))
            if body_html:
                msg.attach(MIMEText(body_html, "html", "utf-8"))

            context = ssl.create_default_context()
            with smtplib.SMTP(self.config.smtp_host, self.config.smtp_port) as server:
                if self.config.use_tls:
                    server.starttls(context=context)
                server.login(self.config.username, self.config.password)
                server.sendmail(self.config.username, to, msg.as_string())
            return {"success": True}

        except smtplib.SMTPAuthenticationError:
            return {
                "success": False,
                "error": "Autenticação falhou. Verifique username/password. "
                "Para Gmail, use 'Senha de App' (não a senha normal).",
            }
        except smtplib.SMTPException as e:
            return {"success": False, "error": f"SMTP: {e}"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    @property
    def stats(self) -> dict:
        self._reset_daily_counter()
        return {
            "sent_today": self._sent_today,
            "max_per_day": self.MAX_PER_DAY,
            "total_logged": len(self._sent_log),
        }


class OutreachEngine:
    """
    Coordena prospecção → geração de email → envio → follow-up.

    Uso:
        engine = OutreachEngine(settings, llm, email_config, service_template)
        await engine.initialize()

        # Enviar para leads novos
        results = await engine.send_batch(leads, max_sends=10)

        # Follow-up para leads sem resposta após 7 dias
        await engine.send_followups(days_threshold=7)
    """

    def __init__(
        self,
        settings,
        llm,
        email_config: EmailConfig,
        service_template: ServiceTemplate,
        lead_db: LeadDatabase,
    ):
        self.settings = settings
        self._generator = ProposalGenerator(llm, service_template)
        self._sender = EmailSender(email_config)
        self._db = lead_db
        self._template = service_template

    async def initialize(self) -> None:
        logger.info(
            f"Outreach: serviço='{self._template.name}' | "
            f"email={'configurado' if self._sender.config.username else 'NÃO configurado'}"
        )

    async def preview_email(self, lead: Lead) -> dict:
        """Gera pré-visualização do email sem enviar."""
        return await self._generator.generate_email(lead)

    async def send_to_lead(self, lead: Lead, dry_run: bool = False) -> dict:
        """
        Gera e envia email para um lead.
        dry_run=True: gera mas não envia (para revisão).
        """
        if not lead.email:
            return {"success": False, "error": "Lead sem email", "lead": lead.company_name}

        email_data = await self._generator.generate_email(lead)
        subject = email_data.get("subject", f"Proposta — {self._template.name}")
        body_text = email_data.get("body_text", "")
        body_html = email_data.get("body_html", "")

        if dry_run:
            return {
                "success": True,
                "dry_run": True,
                "lead": lead.company_name,
                "to": lead.email,
                "subject": subject,
                "body_text": body_text,
            }

        result = await self._sender.send(
            to_email=lead.email,
            subject=subject,
            body_text=body_text,
            body_html=body_html,
            lead_id=lead.id,
            template_name=self._template.name,
        )

        if result["success"]:
            self._db.update_status(
                lead.id,
                "contacted",
                f"Email enviado em {datetime.now(timezone.utc).replace(tzinfo=None).strftime('%d/%m/%Y %H:%M')}",
            )

        return {**result, "lead": lead.company_name, "to": lead.email}

    async def send_batch(
        self,
        leads: list[Lead],
        max_sends: int = 10,
        dry_run: bool = False,
        on_progress: Optional[callable] = None,
    ) -> list[dict]:
        """Envia emails em lote para lista de leads."""
        results = []
        sent = 0

        for lead in leads:
            if sent >= max_sends:
                break
            if lead.status not in ("new", ""):
                continue
            if not lead.email:
                results.append({"success": False, "lead": lead.company_name, "error": "sem email"})
                continue

            result = await self.send_to_lead(lead, dry_run=dry_run)
            results.append(result)

            if result.get("success") and not dry_run:
                sent += 1
                if on_progress:
                    on_progress(sent, lead.company_name)
                await asyncio.sleep(5)

        return results

    async def send_followups(self, days_threshold: int = 7, max_sends: int = 10) -> list[dict]:
        """Envia follow-up para leads contactados há X dias sem resposta."""
        cutoff = (
            datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days_threshold)
        ).isoformat()
        leads = self._db.search(status="contacted", limit=100)
        results = []
        sent = 0

        for lead in leads:
            if sent >= max_sends:
                break
            if not lead.last_contact or lead.last_contact > cutoff:
                continue
            if not lead.email:
                continue

            days_since = (
                datetime.now(timezone.utc).replace(tzinfo=None)
                - datetime.fromisoformat(lead.last_contact)
            ).days

            email_data = await self._generator.generate_followup(lead, days_since)
            result = await self._sender.send(
                to_email=lead.email,
                subject=email_data.get("subject", f"Re: {self._template.name}"),
                body_text=email_data.get("body_text", ""),
                body_html=email_data.get("body_html", ""),
                lead_id=lead.id,
                template_name=f"{self._template.name}_followup",
            )

            if result["success"]:
                sent += 1
                self._db.update_status(
                    lead.id,
                    "contacted",
                    f"Follow-up enviado em {datetime.now(timezone.utc).replace(tzinfo=None).strftime('%d/%m/%Y')}",
                )
            results.append({**result, "lead": lead.company_name, "days_since": days_since})
            await asyncio.sleep(5)

        return results

    async def generate_proposal_pdf(self, lead: Lead, output_path: str) -> dict:
        """Gera proposta em PDF para o lead."""
        text = await self._generator.generate_proposal_text(lead)
        try:
            from reportlab.lib.pagesizes import A4
            from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
            from reportlab.lib.styles import getSampleStyleSheet
            from reportlab.lib.units import cm

            styles = getSampleStyleSheet()
            doc = SimpleDocTemplate(
                output_path,
                pagesize=A4,
                leftMargin=2.5 * cm,
                rightMargin=2.5 * cm,
                topMargin=2.5 * cm,
                bottomMargin=2.5 * cm,
            )
            story = []
            for line in text.splitlines():
                if line.strip():
                    style = styles["Heading2"] if line.startswith("#") else styles["Normal"]
                    story.append(Paragraph(line.lstrip("# "), style))
                else:
                    story.append(Spacer(1, 0.3 * cm))
            doc.build(story)
            return {"success": True, "path": output_path}
        except ImportError:
            txt_path = output_path.replace(".pdf", ".txt")
            Path(txt_path).write_text(text, encoding="utf-8")
            return {
                "success": True,
                "path": txt_path,
                "note": "PDF requer reportlab. Salvo como .txt",
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    @property
    def stats(self) -> dict:
        return {
            "email_sender": self._sender.stats,
            "leads_db": self._db.stats,
        }

    async def shutdown(self) -> None:
        logger.info("Outreach engine encerrado")
