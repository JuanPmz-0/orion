"""
vision/vision_system.py — Sistema de Visão Computacional do Orion

Ponto 5: Visão Computacional completa
  - OCR via pytesseract (local) ou OpenAI Vision (cloud)
  - Captura de tela via ffmpeg (sempre disponível)
  - Reconhecimento de elementos gráficos (botões, menus, campos)
  - Interpretação de interfaces com LLM multimodal
  - Integração com OpenCV para análise de imagens
  - Observação de jogos com análise de estado por frame
  - Detecção de mudança de tela (diff de pixels)
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Optional

from utils.logger import get_logger, strip_code_fence

logger = get_logger("orion.vision")
_ex = ThreadPoolExecutor(max_workers=2, thread_name_prefix="orion.vision")


def capture_screen(display: str = ":0", region: Optional[tuple] = None) -> Optional[bytes]:
    """Captura screenshot como PNG via ffmpeg/scrot/screencapture."""
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        tmp = f.name

    try:
        import platform

        sys = platform.system()

        if sys == "Linux":
            cmd = ["ffmpeg", "-y", "-loglevel", "quiet"]
            if region:
                x, y, w, h = region
                cmd += ["-f", "x11grab", "-video_size", f"{w}x{h}", "-i", f"{display}+{x},{y}"]
            else:
                cmd += ["-f", "x11grab", "-i", display]
            cmd += ["-vframes", "1", tmp]
            r = subprocess.run(cmd, capture_output=True, timeout=5)
            if r.returncode == 0 and Path(tmp).stat().st_size > 100:
                return Path(tmp).read_bytes()
            r2 = subprocess.run(["scrot", "-z", tmp], capture_output=True, timeout=5)
            if r2.returncode == 0:
                return Path(tmp).read_bytes()

        elif sys == "Darwin":
            r = subprocess.run(["screencapture", "-x", tmp], capture_output=True, timeout=5)
            if r.returncode == 0:
                return Path(tmp).read_bytes()

        elif sys == "Windows":
            try:
                from PIL import ImageGrab

                ImageGrab.grab().save(tmp)
                return Path(tmp).read_bytes()
            except ImportError:
                pass
    except Exception as e:
        logger.debug(f"Screen capture: {e}")
    finally:
        try:
            os.unlink(tmp)
        except Exception:
            pass
    return None


def get_image_size(png_bytes: bytes) -> tuple[int, int]:
    """Extrai dimensões PNG sem Pillow (via header)."""
    import struct

    if len(png_bytes) < 24 or png_bytes[:4] != b"\x89PNG":
        return 0, 0
    try:
        w = struct.unpack(">I", png_bytes[16:20])[0]
        h = struct.unpack(">I", png_bytes[20:24])[0]
        return w, h
    except Exception:
        return 0, 0


def images_diff_ratio(a: bytes, b: bytes) -> float:
    """Retorna razão de pixels diferentes entre dois PNG. 0.0=idênticos 1.0=completamente diferentes."""
    try:
        import numpy as np

        def _to_raw(img: bytes) -> Optional[bytes]:
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as fw:
                fw.write(img)
                src = fw.name
            dst = src + ".raw"
            try:
                r = subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-loglevel",
                        "quiet",
                        "-i",
                        src,
                        "-f",
                        "rawvideo",
                        "-pix_fmt",
                        "gray",
                        dst,
                    ],
                    capture_output=True,
                    timeout=5,
                )
                if r.returncode == 0:
                    return Path(dst).read_bytes()
            finally:
                for p in [src, dst]:
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
            return None

        ra, rb = _to_raw(a), _to_raw(b)
        if not ra or not rb or len(ra) != len(rb):
            return 1.0
        arr_a = np.frombuffer(ra, dtype=np.uint8).astype(float)
        arr_b = np.frombuffer(rb, dtype=np.uint8).astype(float)
        return float(np.mean(np.abs(arr_a - arr_b) / 255.0))
    except Exception:
        return 1.0


async def ocr_image(image_bytes: bytes, api_key: str = "") -> str:
    """
    Extrai texto de imagem.
    1. pytesseract (local, offline)
    2. OpenAI GPT-4o Vision (cloud, mais preciso)
    """
    loop = asyncio.get_running_loop()

    def _tesseract():
        try:
            import pytesseract
            from PIL import Image
            import io

            img = Image.open(io.BytesIO(image_bytes))
            return pytesseract.image_to_string(img, lang="por+eng", config="--psm 11")
        except ImportError:
            return None
        except Exception as e:
            logger.debug(f"pytesseract: {e}")
            return None

    text = await loop.run_in_executor(_ex, _tesseract)
    if text and text.strip():
        return text.strip()

    if api_key:
        return await _vision_describe(
            image_bytes, "Extraia todo o texto visível na imagem. Retorne apenas o texto.", api_key
        )
    return ""


async def _vision_describe(image_bytes: bytes, prompt: str, api_key: str) -> str:
    """Envia imagem para GPT-4o Vision e retorna resposta."""
    loop = asyncio.get_running_loop()

    def _call():
        b64 = base64.b64encode(image_bytes).decode()
        body = json.dumps(
            {
                "model": "gpt-4o",
                "max_tokens": 800,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:image/png;base64,{b64}",
                                    "detail": "low",
                                },
                            },
                        ],
                    }
                ],
            }
        ).encode()
        req = urllib.request.Request(
            "https://api.openai.com/v1/chat/completions",
            data=body,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read())["choices"][0]["message"]["content"].strip()

    try:
        return await loop.run_in_executor(_ex, _call)
    except Exception as e:
        logger.debug(f"Vision API: {e}")
        return ""


async def detect_ui_elements(
    image_bytes: bytes, api_key: str, element_type: str = "botões e campos"
) -> list[dict]:
    """Detecta elementos de UI na tela. Retorna lista com descrição e localização aproximada."""
    if not api_key:
        return []
    prompt = (
        f"Identifique todos os {element_type} visíveis nesta captura de tela. "
        "Para cada elemento, retorne em JSON: "
        '[{"label": "nome do elemento", "type": "button|input|menu|link|text", '
        '"location": "canto superior esquerdo|centro|etc", "visible_text": "..."}]'
        "\nRetorne SOMENTE o array JSON, sem markdown."
    )
    raw = await _vision_describe(image_bytes, prompt, api_key)
    try:
        raw = strip_code_fence(raw)
        return json.loads(raw)
    except Exception:
        return [{"raw": raw[:300]}]


@dataclass
class ScreenFrame:
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )
    image_bytes: bytes = b""
    width: int = 0
    height: int = 0
    ocr_text: str = ""
    description: str = ""
    ui_elements: list = field(default_factory=list)

    @property
    def has_image(self) -> bool:
        return len(self.image_bytes) > 100

    def to_base64(self) -> str:
        return base64.b64encode(self.image_bytes).decode()


@dataclass
class GameState:
    frame: Optional[ScreenFrame] = None
    score: Optional[int] = None
    health: Optional[float] = None
    level: Optional[int] = None
    game_over: bool = False
    description: str = ""
    recommended_action: str = ""
    raw: dict = field(default_factory=dict)
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    )


class ScreenObserver:
    """
    Visão computacional para o Orion.

    Uso:
        obs = ScreenObserver(settings)
        await obs.initialize()

        frame = await obs.capture(run_ocr=True)
        desc  = await obs.describe("O que está aberto na tela?")
        elems = await obs.find_ui_elements("botões")

        async for state in obs.observe_game(fps=2):
            print(state.recommended_action)
    """

    def __init__(self, settings):
        self._api_key = getattr(settings.llm, "api_key", "") or os.getenv("OPENAI_API_KEY", "")
        self._last: Optional[ScreenFrame] = None
        self._game_run = False
        self._opencv_ok = False
        self._tesseract_ok = False

    async def initialize(self) -> None:
        caps = []
        import shutil

        if shutil.which("ffmpeg"):
            caps.append("ffmpeg-capture")
        try:
            import cv2

            self._opencv_ok = True
            caps.append(f"opencv-{cv2.__version__}")
        except ImportError:
            pass
        try:
            import pytesseract  # noqa: F401 (sonda de disponibilidade)

            self._tesseract_ok = True
            caps.append("tesseract-ocr")
        except ImportError:
            pass
        if self._api_key:
            caps.append("gpt4o-vision")
        logger.info(f"Vision ready | {', '.join(caps) or 'limited (sem display)'}")

    async def capture(
        self,
        region: Optional[tuple] = None,
        run_ocr: bool = False,
        run_description: bool = False,
        detect_elements: bool = False,
    ) -> ScreenFrame:
        loop = asyncio.get_running_loop()
        img = await loop.run_in_executor(_ex, capture_screen, ":0", region)
        frame = ScreenFrame(image_bytes=img or b"")

        if img:
            frame.width, frame.height = get_image_size(img)
            if run_ocr:
                frame.ocr_text = await ocr_image(img, self._api_key)
            if run_description and self._api_key:
                frame.description = await _vision_describe(
                    img,
                    "Descreva brevemente o que está visível nesta tela: "
                    "qual app está aberto, o que está em foco, o que o usuário pode fazer agora.",
                    self._api_key,
                )
            if detect_elements and self._api_key:
                frame.ui_elements = await detect_ui_elements(img, self._api_key)

        self._last = frame
        return frame

    async def describe(self, question: str = "") -> str:
        """Tira screenshot e responde uma pergunta sobre ela."""
        frame = await self.capture(run_ocr=not question)
        if not frame.has_image:
            return "Captura de tela não disponível (sem display neste ambiente)"
        if question and self._api_key:
            return await _vision_describe(frame.image_bytes, question, self._api_key)
        return frame.ocr_text or frame.description or "Nenhum texto detectado"

    async def find_on_screen(self, what: str) -> dict:
        """Localiza elemento específico na tela."""
        if not self._api_key:
            return {"found": False, "error": "OPENAI_API_KEY necessária"}
        frame = await self.capture()
        if not frame.has_image:
            return {"found": False, "error": "Sem captura de tela"}
        prompt = (
            f"Localize na imagem: '{what}'. "
            'JSON: {"found": bool, "location": "descrição", '
            '"approximate_x_pct": 0.5, "approximate_y_pct": 0.5}'
        )
        raw = await _vision_describe(frame.image_bytes, prompt, self._api_key)
        try:
            raw = strip_code_fence(raw)
            return json.loads(raw)
        except Exception:
            return {"found": False, "raw": raw[:200]}

    async def screen_changed(self, threshold: float = 0.03) -> bool:
        if not self._last or not self._last.has_image:
            await self.capture()
            return True
        new = await self.capture()
        if not new.has_image:
            return False
        loop = asyncio.get_running_loop()
        ratio = await loop.run_in_executor(
            _ex, images_diff_ratio, self._last.image_bytes, new.image_bytes
        )
        return ratio > threshold

    async def read_screen_text(self) -> str:
        """OCR rápido da tela inteira."""
        frame = await self.capture(run_ocr=True)
        return frame.ocr_text

    async def find_ui_elements(self, element_type: str = "botões") -> list[dict]:
        """Detecta elementos de UI na tela atual."""
        frame = await self.capture()
        if not frame.has_image or not self._api_key:
            return []
        return await detect_ui_elements(frame.image_bytes, self._api_key, element_type)

    async def observe_game(
        self, fps: float = 2.0, max_frames: int = 500
    ) -> AsyncIterator[GameState]:
        """
        Captura frames do jogo em loop.
        Cada frame é analisado via Vision API.
        Yield: GameState com descrição, score, health, ação recomendada.
        """
        self._game_run = True
        interval = 1.0 / fps
        n = 0

        logger.info(f"Game observation: {fps} fps, max {max_frames} frames")

        while self._game_run and n < max_frames:
            t0 = time.monotonic()
            frame = await self.capture()
            state = await self._analyze_game_frame(frame)
            state.frame = frame
            n += 1
            yield state

            if state.game_over:
                logger.info("Game over detectado")
                break

            elapsed = time.monotonic() - t0
            await asyncio.sleep(max(0, interval - elapsed))

        self._game_run = False

    def stop_game(self) -> None:
        self._game_run = False

    async def _analyze_game_frame(self, frame: ScreenFrame) -> GameState:
        state = GameState()
        if not frame.has_image:
            return state

        if self._api_key:
            prompt = (
                "Analise este frame de jogo. Retorne SOMENTE JSON:\n"
                "{\n"
                '  "description": "o que está acontecendo",\n'
                '  "score": null,\n'
                '  "health": null,\n'
                '  "level": null,\n'
                '  "game_over": false,\n'
                '  "player_position": "descrição",\n'
                '  "threats": [],\n'
                '  "recommended_action": "ação recomendada agora"\n'
                "}"
            )
            raw = await _vision_describe(frame.image_bytes, prompt, self._api_key)
            try:
                raw = strip_code_fence(raw)
                data = json.loads(raw)
                state.description = data.get("description", "")
                state.score = data.get("score")
                state.health = data.get("health")
                state.level = data.get("level")
                state.game_over = data.get("game_over", False)
                state.recommended_action = data.get("recommended_action", "")
                state.raw = data
            except Exception:
                state.description = raw[:200]
        else:
            state.description = await ocr_image(frame.image_bytes)
            if not state.description:
                state.description = "Frame capturado (análise completa requer OPENAI_API_KEY)"

        return state
