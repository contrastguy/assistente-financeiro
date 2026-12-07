"""Transcrição de áudio no próprio PC: Whisper large-v3-turbo (int8) no ONNX Runtime, em CPU.

O áudio não sai da máquina; só o texto entendido segue o mesmo caminho de uma mensagem digitada.
O ONNX Runtime é da Microsoft (assinado); o faster-whisper é barrado pelo Smart App Control.
O modelo (~1 GB) é baixado uma vez com `fin audio --instalar`; o bot nunca baixa nada sozinho.
Carregado, ocupa ~2,5 GB de memória: por isso é solto depois de alguns minutos sem áudio.
"""
from __future__ import annotations

import gc
import logging
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger("fin.stt")

MODEL_NAME = "onnx-community/whisper-large-v3-turbo"
REVISION = "360ebcde2559d60bb474678be3c1de9ef347d01a"  # versão testada; não muda sozinha
FILES = ("config.json", "vocab.json", "added_tokens.json",
         "onnx/encoder_model_int8.onnx", "onnx/decoder_model_merged_int8.onnx")
RATE = 16_000
MAX_SECONDS = 180
MAX_BYTES = 20 * 1024 * 1024  # limite de download da API de bots do Telegram
_CHUNK_MIN_S, _CHUNK_MAX_S = 20, 29  # o Whisper só lê 30 s por vez
_FRAME = RATE // 5  # janela de 200 ms para achar a pausa
_SILENCE_RMS = 0.003  # abaixo disso o Whisper inventa frases
_IDLE_SECONDS = 300


class SttError(Exception):
    """Falha ao transcrever; a mensagem é segura para mostrar ao usuário."""


def model_dir(db_path: Path) -> Path:
    return Path(db_path).parent / "models" / "whisper-turbo"


def is_installed(path: Path) -> bool:
    return all((Path(path) / name).is_file() for name in FILES)


def install(path: Path) -> None:
    """Baixa (ou completa) o modelo. Download interrompido não deixa arquivo pela metade."""
    from huggingface_hub import snapshot_download
    snapshot_download(MODEL_NAME, revision=REVISION, local_dir=Path(path),
                      allow_patterns=list(FILES))


def find_ffmpeg() -> str:
    found = os.environ.get("FIN_FFMPEG") or shutil.which("ffmpeg")
    if not found:  # a tarefa agendada pode não ter o PATH do WinGet
        packages = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
        found = next((str(p) for p in packages.glob("Gyan.FFmpeg*/*/bin/ffmpeg.exe")), None)
    if not found:
        raise SttError("Não achei o ffmpeg no PC (instale com: winget install Gyan.FFmpeg).")
    return found


def decode(data: bytes):
    """Qualquer formato de áudio → amostras float32 mono 16 kHz (no máximo MAX_SECONDS + 1 s)."""
    import numpy as np
    ffmpeg = find_ffmpeg()
    with tempfile.TemporaryDirectory(prefix="fin-audio-") as tmp:  # apagado ao sair
        source = Path(tmp) / "audio"
        source.write_bytes(data)
        try:
            done = subprocess.run(
                [ffmpeg, "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file",
                 "-i", str(source), "-vn", "-t", str(MAX_SECONDS + 1), "-ar", str(RATE),
                 "-ac", "1", "-f", "s16le", "pipe:1"],
                capture_output=True, timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.error("ffmpeg falhou: %s", type(exc).__name__)
            raise SttError("Não consegui abrir esse áudio.") from None
    if done.returncode != 0 or len(done.stdout) < 2:
        raise SttError("Não consegui abrir esse áudio.")
    return np.frombuffer(done.stdout[: len(done.stdout) // 2 * 2], dtype=np.int16
                         ).astype(np.float32) / 32768.0


def split(samples) -> list:
    """Pedaços de até 29 s, cortados no trecho mais silencioso entre 20 s e 29 s."""
    import numpy as np
    chunks = []
    while len(samples) > _CHUNK_MAX_S * RATE:
        starts = range(_CHUNK_MIN_S * RATE, _CHUNK_MAX_S * RATE - _FRAME + 1, _FRAME)
        quiet = min(starts, key=lambda i: float(np.mean(np.square(samples[i:i + _FRAME]))))
        cut = quiet + _FRAME // 2
        chunks.append(samples[:cut])
        samples = samples[cut:]
    chunks.append(samples)
    return chunks


def _load_model(path: Path):
    import onnx_asr
    # pasta que já existe = onnx_asr não vai à internet
    return onnx_asr.load_model(MODEL_NAME, path, quantization="int8",
                               providers=["CPUExecutionProvider"])


class Transcriber:
    def __init__(self, path: Path, load: Callable = _load_model, read: Callable = decode,
                 clock: Callable[[], float] = time.monotonic):
        self._path = Path(path)
        self._load = load
        self._read = read
        self._clock = clock
        self._model = None
        self._used = 0.0

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def transcribe(self, data: bytes) -> str:
        """Texto em português; "" se não há fala. Levanta SttError."""
        import numpy as np
        samples = self._read(data)
        if len(samples) > MAX_SECONDS * RATE:
            raise SttError(f"Áudio longo demais (máximo {MAX_SECONDS // 60} minutos).")
        if len(samples) < RATE // 3 or float(np.sqrt(np.mean(np.square(samples)))) < _SILENCE_RMS:
            return ""
        try:
            if self._model is None:
                self._model = self._load(self._path)
            texts = [self._model.recognize(chunk, sample_rate=RATE, language="pt").strip()
                     for chunk in split(samples)]
        except Exception as exc:  # noqa: BLE001 - só o tipo: a mensagem pode ter conteúdo
            log.error("transcrição falhou: %s", type(exc).__name__)
            raise SttError("Não consegui transcrever o áudio agora. Pode escrever?") from None
        finally:
            self._used = self._clock()
        return " ".join(t for t in texts if t)

    def release_if_idle(self) -> None:
        if self._model is not None and self._clock() - self._used >= _IDLE_SECONDS:
            self._model = None
            gc.collect()
