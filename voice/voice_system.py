"""
voice/voice_system.py — Sistema de Voz Completo do Orion

Ponto 6: Sistema de Voz — implementação completa
  Fluxo: "Orion" → Escuta → Processa → Responde

Funcionalidades:
  - Wake word detection por keyword matching em transcrição
  - Gravação de microfone via ffmpeg (ALSA/PulseAudio)
  - STT: OpenAI Whisper API → Google Free → fallback
  - TTS: OpenAI TTS → ElevenLabs → Voz nativa por formantes (offline)
  - Interrupção de fala (usuário fala enquanto Orion responde)
  - Conversação contínua com timeout configurável
  - Detecção de silêncio por RMS (VAD básico)
  - Gerenciamento de estado da sessão de voz
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import platform
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from utils.logger import get_logger

logger = get_logger("orion.voice")

_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="orion.voice")


@dataclass
class VoiceConfig:
    tts_backend: str = "auto"
    openai_api_key: str = ""
    elevenlabs_api_key: str = ""
    elevenlabs_voice_id: str = "21m00Tcm4TlvDq8ikWAM"
    openai_voice: str = "nova"
    speaking_rate: float = 1.05
    native_base_freq: float = 128.0
    native_warmth: float = 0.55
    volume: float = 0.85
    sample_rate: int = 22050

    stt_backend: str = "auto"
    language: str = "pt"

    wake_words: list = field(
        default_factory=lambda: ["orion", "ei orion", "hey orion", "oi orion", "olá orion"]
    )

    silence_threshold: float = 0.012
    silence_duration_s: float = 1.2
    max_recording_s: float = 25.0
    continuous_mode: bool = True
    conversation_timeout_s: float = 30.0


def compute_rms(pcm_bytes: bytes) -> float:
    if len(pcm_bytes) < 2:
        return 0.0
    n = len(pcm_bytes) // 2
    samples = struct.unpack(f"{n}h", pcm_bytes[: n * 2])
    return math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0


def is_speech(pcm_bytes: bytes, threshold: float = 0.012) -> bool:
    return compute_rms(pcm_bytes) > threshold


_ORION_HARMONICS = [
    (1, 1.00),
    (2, 0.55),
    (3, 0.35),
    (4, 0.20),
    (5, 0.12),
    (6, 0.07),
    (7, 0.04),
    (8, 0.02),
]
_PHONEME_FREQ = {
    "a": 1.05,
    "e": 0.98,
    "i": 0.95,
    "o": 1.02,
    "u": 0.92,
    "ã": 1.05,
    "õ": 1.02,
    "é": 0.97,
    "ê": 0.97,
    "ó": 1.03,
    " ": 0.0,
    ",": 0.0,
    ".": 0.0,
    "!": 0.0,
    "?": 0.0,
}


def _synthesize_native(
    text: str,
    base_freq: float = 128.0,
    warmth: float = 0.55,
    rate: float = 1.0,
    sr: int = 22050,
    volume: float = 0.85,
) -> bytes:
    """Síntese por formantes — zero dependências, sempre funciona."""
    samples: list[int] = []
    char_dur = 0.065 / rate
    pause_dur = 0.08 / rate

    import re

    sentences = re.split(r"(?<=[.!?])\s+", text.strip()) or [text]

    for sentence in sentences:
        n_chars = max(len(sentence), 1)
        for pos, ch in enumerate(sentence.lower()):
            freq_mod = _PHONEME_FREQ.get(ch, 0.98)
            if freq_mod == 0.0:
                samples.extend([0] * int(sr * pause_dur))
                continue

            progress = pos / n_chars
            if progress < 0.3:
                pitch = 1.0 + progress * 0.08
            elif progress < 0.7:
                pitch = 1.08 - (progress - 0.3) * 0.04
            else:
                pitch = 1.04 - (progress - 0.7) * 0.15

            freq = base_freq * freq_mod * pitch
            n = int(sr * char_dur)

            for i in range(n):
                t = i / sr
                val = sum(w * math.sin(2 * math.pi * freq * h * t) for h, w in _ORION_HARMONICS)
                val *= 1.0 + 0.015 * math.sin(2 * math.pi * 5.5 * t)

                att = int(sr * min(0.015, char_dur * 0.2))
                rel = int(sr * min(0.02, char_dur * 0.25))
                env = i / att if i < att else (n - i) / rel if i > n - rel else 1.0

                s = int(val * env * volume * 32767)
                samples.append(max(-32767, min(32767, s)))

        samples.extend([0] * int(sr * 0.15))

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"{len(samples)}h", *samples))
    return buf.getvalue()


class AudioPlayer:
    def __init__(self):
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()

    def play(self, audio: bytes, fmt: str = "wav") -> None:
        self.stop()
        with tempfile.NamedTemporaryFile(suffix=f".{fmt}", delete=False) as f:
            f.write(audio)
            tmp = f.name
        try:
            with self._lock:
                self._proc = subprocess.Popen(
                    ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", tmp],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            self._proc.wait()
        except FileNotFoundError:
            logger.error("ffplay não encontrado. Instale: sudo apt install ffmpeg")
        finally:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            self._proc = None

    def stop(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()
                self._proc = None

    def play_bg(self, audio: bytes, fmt: str = "wav") -> threading.Thread:
        t = threading.Thread(target=self.play, args=(audio, fmt), daemon=True)
        t.start()
        return t

    @property
    def is_playing(self) -> bool:
        return self._proc is not None and self._proc.poll() is None


class TTSEngine:
    def __init__(self, config: VoiceConfig):
        self.cfg = config
        self._player = AudioPlayer()
        self._active = "native"

    def initialize(self) -> None:
        key = self.cfg.openai_api_key or os.getenv("OPENAI_API_KEY", "")
        el = self.cfg.elevenlabs_api_key or os.getenv("ELEVENLABS_API_KEY", "")
        if key:
            self.cfg.openai_api_key = key
            self._active = "openai"
            logger.info("TTS: OpenAI API (alta qualidade)")
        elif el:
            self.cfg.elevenlabs_api_key = el
            self._active = "elevenlabs"
            logger.info("TTS: ElevenLabs API")
        else:
            self._active = "native"
            logger.info("TTS: Voz nativa Orion (offline, sem API key)")

    async def speak(self, text: str, interrupt: bool = False) -> None:
        if not text:
            return
        if interrupt:
            self.stop()
        audio, fmt = await self._synthesize(text)
        if audio:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(_executor, self._player.play, audio, fmt)

    async def speak_async(self, text: str) -> None:
        if not text:
            return
        audio, fmt = await self._synthesize(text)
        if audio:
            self._player.play_bg(audio, fmt)

    def stop(self) -> None:
        self._player.stop()

    @property
    def is_speaking(self) -> bool:
        return self._player.is_playing

    async def _synthesize(self, text: str) -> tuple[bytes, str]:
        text = text[:2000]
        if self._active == "openai":
            r = await self._openai_tts(text)
            if r:
                return r, "mp3"
        if self._active == "elevenlabs":
            r = await self._elevenlabs_tts(text)
            if r:
                return r, "mp3"
        loop = asyncio.get_running_loop()
        audio = await loop.run_in_executor(
            _executor,
            _synthesize_native,
            text,
            self.cfg.native_base_freq,
            self.cfg.native_warmth,
            self.cfg.speaking_rate,
            self.cfg.sample_rate,
            self.cfg.volume,
        )
        return audio, "wav"

    def _http_post_binary(self, url: str, headers: dict, body: bytes) -> Optional[bytes]:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read()

    async def _openai_tts(self, text: str) -> Optional[bytes]:
        body = json.dumps(
            {
                "model": "tts-1",
                "input": text,
                "voice": self.cfg.openai_voice,
                "speed": self.cfg.speaking_rate,
                "response_format": "mp3",
            }
        ).encode()
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(
                _executor,
                self._http_post_binary,
                "https://api.openai.com/v1/audio/speech",
                {
                    "Authorization": f"Bearer {self.cfg.openai_api_key}",
                    "Content-Type": "application/json",
                },
                body,
            )
        except Exception as e:
            logger.error(f"OpenAI TTS: {e}")
            return None

    async def _elevenlabs_tts(self, text: str) -> Optional[bytes]:
        body = json.dumps(
            {
                "text": text,
                "model_id": "eleven_multilingual_v2",
                "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
            }
        ).encode()
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(
                _executor,
                self._http_post_binary,
                f"https://api.elevenlabs.io/v1/text-to-speech/{self.cfg.elevenlabs_voice_id}",
                {
                    "xi-api-key": self.cfg.elevenlabs_api_key,
                    "Content-Type": "application/json",
                    "Accept": "audio/mpeg",
                },
                body,
            )
        except Exception as e:
            logger.error(f"ElevenLabs TTS: {e}")
            return None


class STTEngine:
    def __init__(self, config: VoiceConfig):
        self.cfg = config
        self._active = "unavailable"

    def initialize(self) -> None:
        key = self.cfg.openai_api_key or os.getenv("OPENAI_API_KEY", "")
        if key:
            self.cfg.openai_api_key = key
            self._active = "openai"
            logger.info("STT: OpenAI Whisper API")
        else:
            self._active = "google"
            logger.info("STT: Google Speech (gratuito, limitado)")

    async def transcribe(self, wav_bytes: bytes) -> str:
        if not wav_bytes:
            return ""
        if self._active == "openai":
            r = await self._whisper(wav_bytes)
            if r:
                return r
        r = await self._google(wav_bytes)
        return r or ""

    async def _whisper(self, wav: bytes) -> Optional[str]:
        loop = asyncio.get_running_loop()

        def _call():
            import uuid

            boundary = uuid.uuid4().hex
            parts = [
                f"--{boundary}\r\n".encode(),
                b'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\n',
                b"Content-Type: audio/wav\r\n\r\n",
                wav,
                f"\r\n--{boundary}\r\n".encode(),
                b'Content-Disposition: form-data; name="model"\r\n\r\nwhisper-1',
                f"\r\n--{boundary}\r\n".encode(),
                b'Content-Disposition: form-data; name="language"\r\n\r\n',
                self.cfg.language.encode(),
                f"\r\n--{boundary}--\r\n".encode(),
            ]
            body = b"".join(parts)
            req = urllib.request.Request(
                "https://api.openai.com/v1/audio/transcriptions",
                data=body,
                headers={
                    "Authorization": f"Bearer {self.cfg.openai_api_key}",
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read()).get("text", "").strip()

        try:
            return await loop.run_in_executor(_executor, _call)
        except Exception as e:
            logger.debug(f"Whisper: {e}")
            return None

    async def _google(self, wav: bytes) -> Optional[str]:
        loop = asyncio.get_running_loop()

        def _call():
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as fw:
                fw.write(wav)
                wav_tmp = fw.name
            flac_tmp = wav_tmp + ".flac"
            try:
                r = subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-loglevel",
                        "quiet",
                        "-i",
                        wav_tmp,
                        "-ar",
                        "16000",
                        "-ac",
                        "1",
                        flac_tmp,
                    ],
                    capture_output=True,
                    timeout=10,
                )
                if r.returncode != 0:
                    return None
                flac = Path(flac_tmp).read_bytes()
                lang_map = {"pt": "pt-BR", "en": "en-US", "es": "es-ES"}
                lang = lang_map.get(self.cfg.language, "pt-BR")
                api_key = os.environ.get("GOOGLE_SPEECH_API_KEY", "")
                if not api_key:
                    return None
                url = (
                    f"https://www.google.com/speech-api/v2/recognize"
                    f"?output=json&lang={lang}&key={api_key}"
                )
                req = urllib.request.Request(
                    url,
                    data=flac,
                    headers={
                        "Content-Type": "audio/x-flac; rate=16000",
                        "User-Agent": "Mozilla/5.0",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    raw = resp.read().decode()
                for line in raw.strip().splitlines():
                    if '"transcript"' in line:
                        data = json.loads(line)
                        alts = (data.get("result") or [{}])[0].get("alternative", [])
                        if alts:
                            return alts[0].get("transcript", "")
                return None
            finally:
                for p in [wav_tmp, flac_tmp]:
                    try:
                        os.unlink(p)
                    except OSError:
                        pass

        try:
            return await loop.run_in_executor(_executor, _call)
        except Exception as e:
            logger.debug(f"Google STT: {e}")
            return None


class Microphone:
    def __init__(self, config: VoiceConfig):
        self.cfg = config
        self._proc: Optional[subprocess.Popen] = None

    def _get_drivers_and_inputs(self) -> list[tuple[str, str]]:
        """
        Retorna lista de (driver, input_name) por plataforma.
        Windows: dshow precisa do nome exato do dispositivo (via ffmpeg -list_devices)
        Linux:   pulse/alsa aceitam "default"
        macOS:   avfoundation usa índice numérico (":0" = primeiro microfone)
        """
        system = platform.system()
        custom = self.cfg.__dict__.get("ffmpeg_device", "")

        if system == "Windows":
            device = custom or self._detect_windows_audio_device() or "default"
            return [("dshow", f"audio={device}")]
        elif system == "Darwin":
            device = custom or ":0"
            return [("avfoundation", device)]
        else:
            device = custom or "default"
            return [("pulse", device), ("alsa", device)]

    def _detect_windows_audio_device(self) -> Optional[str]:
        """
        Lista dispositivos de áudio do DirectShow e retorna o primeiro
        microfone encontrado. Necessário porque dshow não aceita "default".
        """
        try:
            r = subprocess.run(
                ["ffmpeg", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            output = r.stderr
            in_audio_section = False
            for line in output.splitlines():
                if "DirectShow audio devices" in line:
                    in_audio_section = True
                    continue
                if in_audio_section and '"' in line:
                    name = line.split('"')[1]
                    return name
        except Exception as e:
            logger.debug(f"Detecção de microfone Windows falhou: {e}")
        return None

    def record_until_silence(self) -> Optional[bytes]:
        """Grava até detectar silêncio. Retorna bytes WAV ou None."""
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            tmp = f.name

        for driver, input_name in self._get_drivers_and_inputs():
            cmd = [
                "ffmpeg",
                "-y",
                "-loglevel",
                "quiet",
                "-f",
                driver,
                "-i",
                input_name,
                "-ar",
                "16000",
                "-ac",
                "1",
                "-acodec",
                "pcm_s16le",
                "-t",
                str(self.cfg.max_recording_s),
                tmp,
            ]
            try:
                self._proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                silence_start = None
                got_speech = False
                start = time.monotonic()

                while self._proc.poll() is None:
                    if time.monotonic() - start > self.cfg.max_recording_s:
                        self._proc.terminate()
                        break
                    time.sleep(0.3)
                    try:
                        sz = os.path.getsize(tmp)
                        if sz > 44:
                            with open(tmp, "rb") as fp:
                                fp.seek(max(44, sz - 3200))
                                chunk = fp.read(3200)
                            rms = compute_rms(chunk)
                            if rms > self.cfg.silence_threshold:
                                got_speech = True
                                silence_start = None
                            elif got_speech:
                                if silence_start is None:
                                    silence_start = time.monotonic()
                                elif (
                                    time.monotonic() - silence_start >= self.cfg.silence_duration_s
                                ):
                                    self._proc.terminate()
                                    break
                    except Exception:
                        pass

                self._proc.wait(timeout=2)
                if os.path.exists(tmp) and os.path.getsize(tmp) > 1000:
                    data = Path(tmp).read_bytes()
                    try:
                        os.unlink(tmp)
                    except Exception:
                        pass
                    return data
            except Exception as e:
                logger.debug(f"Mic [{driver}]: {e}")
            finally:
                self._proc = None

        try:
            os.unlink(tmp)
        except Exception:
            pass
        return None

    def stop(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()


class VoiceManager:
    """
    Interface unificada do sistema de voz do Orion.

    Uso básico:
        vm = VoiceManager.from_settings(settings)
        await vm.initialize()
        await vm.speak("Olá, sou o Orion.")
        text = await vm.listen()

    Wake word contínua:
        vm.start_wake_word(callback=engine.process)
    """

    def __init__(self, config: VoiceConfig):
        self.cfg = config
        self._tts = TTSEngine(config)
        self._stt = STTEngine(config)
        self._mic = Microphone(config)
        self._ready = False
        self._wake_task: Optional[asyncio.Task] = None
        self._listening = False
        self._interrupt_flag = threading.Event()

    @classmethod
    def from_settings(cls, settings) -> "VoiceManager":
        import os

        cfg = VoiceConfig(
            openai_api_key=getattr(settings.llm, "api_key", "") or os.getenv("OPENAI_API_KEY", ""),
            language="pt",
            wake_words=["orion", "ei orion", "hey orion", "oi orion"],
            speaking_rate=1.05,
            native_base_freq=128.0,
            native_warmth=0.55,
            volume=0.85,
        )
        return cls(cfg)

    async def initialize(self) -> None:
        self._tts.initialize()
        self._stt.initialize()
        self._ready = True
        logger.info(
            f"Voice system ready | TTS={self._tts._active} "
            f"| STT={self._stt._active} | lang={self.cfg.language}"
        )

    async def speak(self, text: str, interrupt: bool = False) -> None:
        if not self._ready or not text:
            return
        if interrupt:
            self._interrupt_flag.set()
            self._tts.stop()
            self._interrupt_flag.clear()
        await self._tts.speak(text)

    async def speak_async(self, text: str) -> None:
        if not self._ready or not text:
            return
        await self._tts.speak_async(text)

    def stop(self) -> None:
        self._tts.stop()
        self._interrupt_flag.set()

    async def listen(
        self, on_start: Optional[Callable] = None, on_end: Optional[Callable] = None
    ) -> str:
        """Grava uma utterance e retorna texto transcrito."""
        if not self._ready:
            return ""
        print("\n🎤 Orion ouvindo... (fale agora)")
        loop = asyncio.get_running_loop()
        if on_start:
            on_start()
        wav = await loop.run_in_executor(_executor, self._mic.record_until_silence)
        if on_end:
            on_end()
        if not wav:
            print("  ⚠  Microfone não disponível")
            return ""
        print("  ⏳ Transcrevendo...")
        text = await self._stt.transcribe(wav)
        if text:
            print(f"  🗣  Você: {text}")
        return text

    def start_wake_word(
        self, callback: Callable, on_listening: Optional[Callable] = None
    ) -> asyncio.Task:
        """Inicia loop contínuo de wake word em background."""
        self._listening = True
        self._wake_task = asyncio.create_task(
            self._wake_loop(callback, on_listening),
            name="orion.voice.wake_word",
        )
        logger.info(f"Wake word ativo: {self.cfg.wake_words}")
        return self._wake_task

    def stop_wake_word(self) -> None:
        self._listening = False
        self._mic.stop()
        if self._wake_task and not self._wake_task.done():
            self._wake_task.cancel()

    async def _wake_loop(self, callback: Callable, on_listening: Optional[Callable]) -> None:
        while self._listening:
            try:
                if on_listening:
                    on_listening()
                text = await self.listen()
                if not text:
                    await asyncio.sleep(0.5)
                    continue
                if self._has_wake_word(text):
                    clean = self._strip_wake_word(text)
                    logger.info(f"Wake word! Input: '{clean}'")
                    if asyncio.iscoroutinefunction(callback):
                        await callback(clean)
                    else:
                        callback(clean)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Wake loop: {e}")
                await asyncio.sleep(1)

    async def conversation_loop(
        self,
        on_input: Callable[[str], asyncio.coroutine],
        greeting: str = "Orion operacional. Como posso ajudar?",
    ) -> None:
        """
        Loop de conversa contínua — fala, ouve, processa, responde.
        Encerra após silence_timeout sem fala detectada.
        """
        await self.speak(greeting)
        last_interaction = time.monotonic()

        while True:
            elapsed = time.monotonic() - last_interaction
            if elapsed > self.cfg.conversation_timeout_s:
                await self.speak("Encerrando conversa. Diga 'Orion' quando precisar.")
                break

            text = await self.listen()
            if not text:
                await asyncio.sleep(0.3)
                continue

            last_interaction = time.monotonic()

            if any(w in text.lower() for w in ["pare", "stop", "silêncio", "cala"]):
                self.stop()
                continue
            if any(w in text.lower() for w in ["tchau", "encerrar", "sair", "fechar"]):
                await self.speak("Até logo.")
                break

            try:
                response = await on_input(text)
                if response:
                    await self.speak(str(response))
            except Exception as e:
                logger.error(f"Conversation error: {e}")
                await self.speak("Ocorreu um erro. Pode repetir?")

    def _has_wake_word(self, text: str) -> bool:
        t = text.lower().strip()
        return any(w in t for w in self.cfg.wake_words)

    def _strip_wake_word(self, text: str) -> str:
        t = text.lower()
        for w in sorted(self.cfg.wake_words, key=len, reverse=True):
            if w in t:
                idx = t.find(w)
                after = text[idx + len(w) :].strip(" ,!?.")
                return after if after else text
        return text

    @property
    def is_ready(self) -> bool:
        return self._ready

    @property
    def tts_backend(self) -> str:
        return self._tts._active

    @property
    def stt_backend(self) -> str:
        return self._stt._active

    async def shutdown(self) -> None:
        self.stop_wake_word()
        self._tts.stop()
        logger.info("Voice system shutdown")
