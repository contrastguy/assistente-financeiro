"""Áudio no bot: transcrição local, download do Telegram e o caminho até a conversa."""
import io
import math
import struct
import wave
from datetime import date, datetime, timezone

import numpy as np
import pytest
import respx

from fin import stt
from fin.chat.claude_cli import AiResult
from fin.telegram.bot import bot_iteration
from fin.telegram.client import TelegramClient, TelegramError
from fin.telegram.handlers import AJUDA, handle_update

RATE = stt.RATE
TODAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)


def tone(seconds, volume=0.2):
    return (np.sin(np.arange(int(seconds * RATE)) * 0.3) * volume).astype(np.float32)


class Model:
    def __init__(self, texts=("quanto gastei",)):
        self.texts, self.seen = list(texts), []

    def recognize(self, samples, sample_rate, language):
        assert sample_rate == RATE and language == "pt"
        self.seen.append(len(samples))
        return f" {self.texts[(len(self.seen) - 1) % len(self.texts)]} "


def transcriber(samples, model=None, clock=lambda: 0.0, loads=None):
    model = model or Model()

    def load(path):
        if loads is not None:
            loads.append(path)
        return model

    return stt.Transcriber("m", load=load, read=lambda data: samples, clock=clock)


# --- fatiamento ---

def test_long_audio_is_cut_at_the_pause_and_nothing_is_lost():
    x = tone(70)
    x[25 * RATE:26 * RATE] = 0.0  # pausa aos 25 s
    chunks = stt.split(x)
    assert len(chunks) == 3
    assert all(len(c) <= 29 * RATE for c in chunks)
    assert 25 * RATE <= len(chunks[0]) <= 26 * RATE
    assert np.array_equal(np.concatenate(chunks), x)


def test_short_audio_is_one_chunk():
    assert len(stt.split(tone(29))) == 1


# --- transcrição ---

def test_chunks_are_transcribed_and_joined():
    model = Model(["um", "dois"])
    assert transcriber(tone(40), model).transcribe(b"x") == "um dois"
    assert len(model.seen) == 2


@pytest.mark.parametrize("samples", [tone(5, 0.0005), tone(0.1)])
def test_silence_or_a_blip_is_not_sent_to_the_model(samples):
    loads = []
    assert transcriber(samples, loads=loads).transcribe(b"x") == "" and loads == []


def test_too_long_is_refused():
    with pytest.raises(stt.SttError, match="3 minutos"):
        transcriber(tone(stt.MAX_SECONDS + 1)).transcribe(b"x")


def test_model_is_loaded_once_and_released_after_idle():
    now, loads = [0.0], []
    t = transcriber(tone(2), clock=lambda: now[0], loads=loads)
    t.transcribe(b"x")
    t.transcribe(b"x")
    assert len(loads) == 1
    now[0] = 299
    t.release_if_idle()
    assert t.loaded
    now[0] = 300
    t.release_if_idle()
    assert not t.loaded
    t.transcribe(b"x")
    assert len(loads) == 2


def test_model_failure_becomes_a_safe_message():
    class Broken(Model):
        def recognize(self, *a, **k):
            raise RuntimeError("conteúdo secreto")

    with pytest.raises(stt.SttError) as err:
        transcriber(tone(2), Broken()).transcribe(b"x")
    assert "secreto" not in str(err.value)


def test_installed_only_with_every_file(tmp_path):
    assert not stt.is_installed(tmp_path)
    for name in stt.FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"x")
    assert stt.is_installed(tmp_path)
    (tmp_path / stt.FILES[-1]).unlink()
    assert not stt.is_installed(tmp_path)


# --- ffmpeg de verdade ---

def wav_bytes(seconds, rate=44100):
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<hh", v, v) for v in
                               (int(8000 * math.sin(i * 0.05)) for i in range(int(seconds * rate)))))
    return out.getvalue()


def has_ffmpeg():
    try:
        return bool(stt.find_ffmpeg())
    except stt.SttError:
        return False


@pytest.mark.skipif(not has_ffmpeg(), reason="sem ffmpeg")
def test_decode_gives_mono_16k():
    x = stt.decode(wav_bytes(1.5))
    assert x.dtype == np.float32 and abs(len(x) - 1.5 * RATE) < RATE // 10
    assert 0.1 < float(np.abs(x).max()) <= 1.0


@pytest.mark.skipif(not has_ffmpeg(), reason="sem ffmpeg")
def test_decode_refuses_what_is_not_audio():
    with pytest.raises(stt.SttError):
        stt.decode(b"isto nao e audio")


# --- download do Telegram ---

TOKEN = "TOKEN123:abc"
BASE = "https://api.telegram.org"


@respx.mock
def test_download_file():
    respx.post(f"{BASE}/bot{TOKEN}/getFile").respond(json={"ok": True, "result": {"file_path": "voice/f.oga"}})
    respx.get(f"{BASE}/file/bot{TOKEN}/voice/f.oga").respond(content=b"OGG")
    assert TelegramClient(TOKEN).download_file("id", 10) == b"OGG"


@respx.mock
@pytest.mark.parametrize("status, content", [(404, b""), (200, b"x" * 11)])
def test_download_errors_never_carry_the_token(status, content):
    respx.post(f"{BASE}/bot{TOKEN}/getFile").respond(json={"ok": True, "result": {"file_path": "voice/f.oga"}})
    respx.get(f"{BASE}/file/bot{TOKEN}/voice/f.oga").respond(status, content=content)
    with pytest.raises(TelegramError) as err:
        TelegramClient(TOKEN).download_file("id", 10)
    assert TOKEN not in str(err.value) and err.value.__context__ is None


# --- no bot ---

class Client:
    def __init__(self, updates=(), fail=False):
        self.updates, self.fail = list(updates), fail
        self.sent, self.downloads = [], []

    def get_updates(self, offset, timeout=25):
        batch, self.updates = self.updates, []
        return batch

    def download_file(self, file_id, max_bytes):
        self.downloads.append(file_id)
        if self.fail:
            raise TelegramError("downloadFile", None, "download falhou")
        return b"OGG"

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append(text)
        return len(self.sent)

    def send_chat_action(self, chat_id, action="typing"):
        pass


class Ai:
    def __init__(self):
        self.prompts = []

    def ask(self, system, prompt, schema):
        self.prompts.append(prompt)
        return AiResult({"reply": "Você gastou pouco.", "proposal": None, "query": None}, "Você gastou pouco.")


class Heard:
    def __init__(self, text="quanto gastei com restaurante", error=None):
        self.text, self.error, self.released = text, error, 0

    def transcribe(self, data):
        if self.error:
            raise self.error
        return self.text

    def release_if_idle(self):
        self.released += 1


def voice(chat=7, kind="voice", **extra):
    return {"update_id": 1, "message": {"message_id": 1, "chat": {"id": chat},
                                        kind: {"file_id": "F1", "duration": 4, **extra}}}


def send(conn, update, ai=None, heard=None, client=None):
    client = client or Client()
    handle_update(conn, client, 7, update, TODAY, NOW, conn.commit, ai=ai, transcriber=heard)
    return client


@pytest.mark.parametrize("kind", ["voice", "audio"])
def test_audio_is_echoed_and_answered_like_a_typed_question(conn, kind):
    ai = Ai()
    c = send(conn, voice(kind=kind), ai, Heard())
    assert c.sent == ["🎤 Entendi: «quanto gastei com restaurante»", "Você gastou pouco."]
    assert "quanto gastei com restaurante" in ai.prompts[0] and c.downloads == ["F1"]


def test_other_chats_are_not_even_downloaded(conn):
    ai = Ai()
    c = send(conn, voice(chat=999), ai, Heard())
    assert c.sent == [] and c.downloads == [] and ai.prompts == []


@pytest.mark.parametrize("update", [voice(duration=181), voice(file_size=stt.MAX_BYTES + 1)])
def test_oversized_audio_is_refused_before_downloading(conn, update):
    c = send(conn, update, Ai(), Heard())
    assert c.downloads == [] and "longo demais" in c.sent[0]


@pytest.mark.parametrize("heard, client, expected", [
    (None, None, "audio --instalar"),
    (Heard(""), None, "Não ouvi nada"),
    (Heard(error=stt.SttError("Não consegui abrir esse áudio.")), None, "abrir esse áudio"),
    (Heard(), Client(fail=True), "baixar o áudio"),
])
def test_problems_get_a_message_and_never_reach_the_ai(conn, heard, client, expected):
    ai = Ai()
    c = send(conn, voice(), ai, heard, client)
    assert len(c.sent) == 1 and expected in c.sent[0] and ai.prompts == []


def test_bot_iteration_hands_the_audio_over_and_lets_the_model_rest(conn):
    heard, c = Heard(), Client([voice()])
    bot_iteration(conn, c, 7, NOW, ai=Ai(), transcriber=heard)
    assert c.sent[-1] == "Você gastou pouco." and heard.released == 1


def test_help_mentions_audio():
    assert "áudio" in AJUDA


def test_cli_audio_without_the_model_says_how_to_install(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from fin.cli import app
    monkeypatch.chdir(tmp_path)  # nenhum .env real é lido
    monkeypatch.setenv("FIN_DB_PATH", str(tmp_path / "fin.db"))
    result = CliRunner().invoke(app, ["audio"])
    assert result.exit_code == 1 and "audio --instalar" in result.output
