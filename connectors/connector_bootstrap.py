"""
connectors/connector_bootstrap.py — Inicialização dos Conectores

Lê a configuração do orion.yaml e inicia os conectores habilitados.
Chamado pelo main.py durante o bootstrap do Órion.

Configuração de exemplo no orion.yaml:
  connectors:
    telegram:
      enabled: true
      token: "123456:ABC-DEF..."
      allowed_users: []
      parse_mode: "Markdown"

    whatsapp:
      enabled: false
      token: "EAAxxxxxxx"
      phone_number_id: "123456789"
      verify_token: "meu-token-secreto"
      webhook_port: 7075

    instagram:
      enabled: false
      token: "EAAxxxxxxx"
      ig_account_id: "987654321"
      verify_token: "meu-token-ig"
      webhook_port: 7076
"""

from __future__ import annotations

from typing import Optional

from connectors.message_router import MessageRouter
from utils.logger import get_logger

logger = get_logger("orion.connectors.bootstrap")


async def start_connectors(engine, settings) -> Optional[MessageRouter]:
    """
    Inicia o MessageRouter e todos os conectores habilitados.
    Retorna o router ou None se nenhum conector estiver habilitado.
    """
    connector_config = getattr(settings, "connectors", None)
    if not connector_config:
        logger.info("Nenhum conector configurado em orion.yaml")
        return None

    router = MessageRouter(engine, settings)
    await router.initialize()

    started = []

    tg_cfg = getattr(connector_config, "telegram", None) or {}
    if isinstance(tg_cfg, dict) and tg_cfg.get("enabled", False):
        try:
            from connectors.telegram_connector import TelegramConnector

            tg = TelegramConnector(tg_cfg)
            router.register_connector("telegram", tg)
            await tg.start()
            started.append("telegram")
            logger.info("[✓] Telegram conector iniciado")
        except Exception as e:
            logger.warning(f"[~] Telegram: {e}")

    wa_cfg = getattr(connector_config, "whatsapp", None) or {}
    if isinstance(wa_cfg, dict) and wa_cfg.get("enabled", False):
        try:
            from connectors.whatsapp_connector import WhatsAppConnector

            wa = WhatsAppConnector(wa_cfg)
            router.register_connector("whatsapp", wa)
            await wa.start()
            started.append("whatsapp")
            logger.info("[✓] WhatsApp conector iniciado")
        except Exception as e:
            logger.warning(f"[~] WhatsApp: {e}")

    ig_cfg = getattr(connector_config, "instagram", None) or {}
    if isinstance(ig_cfg, dict) and ig_cfg.get("enabled", False):
        try:
            from connectors.instagram_connector import InstagramConnector

            ig = InstagramConnector(ig_cfg)
            router.register_connector("instagram", ig)
            await ig.start()
            started.append("instagram")
            logger.info("[✓] Instagram conector iniciado")
        except Exception as e:
            logger.warning(f"[~] Instagram: {e}")

    if not started:
        logger.info("Conectores: nenhum habilitado (enable: true no orion.yaml)")
        return None

    router.start()
    logger.info(f"[✓] MessageRouter ativo | conectores: {started}")
    return router
