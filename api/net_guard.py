"""Helpers de segurança compartilhados pelos servidores REST e WebSocket."""

from __future__ import annotations

import hmac
import ipaddress
from typing import Optional

_LOOPBACK_NAMES = {"localhost"}


def is_loopback(host: str) -> bool:
    """True se `host` só aceita conexões da própria máquina."""
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def ensure_safe_bind(host: str, token: Optional[str]) -> None:
    """Recusa expor a API na rede sem token de autenticação."""
    if not is_loopback(host) and not token:
        raise RuntimeError(
            f"Recusando escutar em {host!r} sem token. Defina api.token no "
            "config/orion.yaml ou use host 127.0.0.1."
        )


def tokens_match(expected: Optional[str], provided: Optional[str]) -> bool:
    """Comparação em tempo constante. Sem token configurado, tudo passa."""
    if not expected:
        return True
    if not provided:
        return False
    return hmac.compare_digest(expected.encode(), provided.encode())


class RateLimiter:
    """Janela deslizante por chave (ex.: IP). Thread-safe."""

    def __init__(self, max_events: int, window_seconds: float = 60.0) -> None:
        import threading
        from collections import defaultdict, deque

        self.max_events = max_events
        self.window = window_seconds
        self._events = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str, now: Optional[float] = None) -> bool:
        """Registra um evento. Retorna False se `key` estourou o limite."""
        import time

        now = time.monotonic() if now is None else now
        with self._lock:
            q = self._events[key]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.max_events:
                return False
            q.append(now)
            return True

    def blocked(self, key: str, now: Optional[float] = None) -> bool:
        """Só consulta (não registra evento)."""
        import time

        now = time.monotonic() if now is None else now
        with self._lock:
            q = self._events[key]
            while q and now - q[0] > self.window:
                q.popleft()
            return len(q) >= self.max_events


def pick_cors_origin(origin: Optional[str], allowed) -> Optional[str]:
    """Devolve `origin` só se estiver na lista permitida (sem curinga por padrão)."""
    if not origin:
        return None
    allowed = list(allowed or [])
    if "*" in allowed:
        return "*"
    return origin if origin in allowed else None
