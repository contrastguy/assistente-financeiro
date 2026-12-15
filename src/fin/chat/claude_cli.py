"""Wrapper do `claude -p` (assinatura local) sem ferramentas, sem MCP e sem configuração herdada.

Flags verificados no spike de 02/12/2026 (Claude Code 2.1.334): `--tools ""` deixa só a
ferramenta interna de saída estruturada; `--setting-sources ""` impede de herdar CLAUDE.md,
hooks e permissões; `--json-schema` devolve o objeto em `structured_output`. Não usa `--bare`
(pula OAuth/keychain, que é a autenticação da assinatura).

Com imagens (spike de 07/12/2026): `--input-format stream-json` aceita um evento `user` com
blocos de imagem em base64, mantendo `--tools ""`; a saída vira um evento por linha e a linha
`type: result` tem o mesmo formato do envelope do `--output-format json`.

O prompt vai pelo stdin (não aparece na lista de processos). O ambiente do subprocesso não
leva TELEGRAM_*, PLUGGY_*, FIN_PDF_* nem ALPHAVANTAGE_*. Em timeout a ÁRVORE de processos é morta.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MODEL = "sonnet"
DEFAULT_TIMEOUT = 120
_SECRET_PREFIXES = ("TELEGRAM_", "PLUGGY_", "FIN_PDF_", "ALPHAVANTAGE_")


class AiError(Exception):
    """Erro da IA. A mensagem nunca contém prompt nem resposta."""


class AiUnavailable(AiError):
    pass


class AiTimeout(AiError):
    pass


class AiFailed(AiError):
    pass


@dataclass(frozen=True)
class Image:
    media_type: str  # image/png, image/jpeg, image/gif ou image/webp
    data: bytes

    def __repr__(self) -> str:
        return f"Image({self.media_type}, {len(self.data)} bytes)"  # conteúdo fora de logs


@dataclass(frozen=True)
class AiResult:
    structured: dict | None
    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None


@dataclass(frozen=True)
class Completed:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list[str], str, Mapping[str, str], str, float], Completed]


def clean_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    return {k: v for k, v in (os.environ if env is None else env).items()
            if not k.upper().startswith(_SECRET_PREFIXES)}


def _kill_tree(proc: subprocess.Popen) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       capture_output=True, check=False)
    else:
        proc.kill()


def run_process(cmd: list[str], stdin: str, env: Mapping[str, str], cwd: str,
                timeout: float) -> Completed:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=dict(env), cwd=cwd, creationflags=flags)
    try:
        out, err = proc.communicate(stdin.encode("utf-8"), timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        raise AiTimeout("o assistente demorou demais") from None
    return Completed(proc.returncode, out.decode("utf-8", "replace"),
                     err.decode("utf-8", "replace"))


def find_claude() -> str | None:
    found = shutil.which("claude")
    if found:
        return found
    for name in ("claude.exe", "claude"):
        cand = Path.home() / ".local" / "bin" / name
        if cand.exists():
            return str(cand)
    return None


class ClaudeCli:
    def __init__(self, *, model: str = DEFAULT_MODEL, timeout: float = DEFAULT_TIMEOUT,
                 exe: str | None = None, run: Runner = run_process,
                 workdir: str | None = None, env: Mapping[str, str] | None = None):
        self.model = model
        self.timeout = timeout
        self._exe = exe
        self._run = run
        self._workdir = workdir
        self._env = env

    def command(self, system: str, schema: dict, exe: str, stream: bool = False) -> list[str]:
        form = (["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
                if stream else ["--output-format", "json"])
        return [exe, "-p", *form, "--json-schema", json.dumps(schema),
                "--tools", "", "--disable-slash-commands", "--strict-mcp-config",
                "--no-session-persistence", "--setting-sources", "",
                "--system-prompt", system, "--model", self.model]

    def ask(self, system: str, prompt: str, schema: dict,
            images: Sequence[Image] = ()) -> AiResult:
        exe = self._exe or find_claude()
        if not exe:
            raise AiUnavailable("claude não encontrado")
        cwd = self._workdir or str(Path(tempfile.gettempdir()) / "fin-claude-cwd")
        Path(cwd).mkdir(parents=True, exist_ok=True)
        try:
            done = self._run(self.command(system, schema, exe, stream=bool(images)),
                             _user_event(prompt, images) if images else prompt,
                             clean_env(self._env), cwd, self.timeout)
        except AiError:
            raise
        except OSError:
            raise AiUnavailable("não consegui executar o claude") from None
        if done.returncode != 0:
            raise AiFailed(f"claude terminou com código {done.returncode}")
        return parse_envelope(_result_line(done.stdout) if images else done.stdout)


def _user_event(prompt: str, images: Sequence[Image]) -> str:
    content = [{"type": "image", "source": {"type": "base64", "media_type": i.media_type,
                                            "data": base64.b64encode(i.data).decode("ascii")}}
               for i in images]
    content.append({"type": "text", "text": prompt})
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"


def _result_line(stdout: str) -> str:
    for line in reversed(stdout.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            return line
    raise AiFailed("o claude não devolveu resultado")


def parse_envelope(stdout: str) -> AiResult:
    try:
        env = json.loads(stdout)
    except ValueError:
        raise AiFailed("resposta do claude não é JSON") from None
    if not isinstance(env, dict) or env.get("is_error"):
        raise AiFailed("o claude devolveu erro")
    structured = env.get("structured_output")
    text = env.get("result") if isinstance(env.get("result"), str) else ""
    if not isinstance(structured, dict) and text:
        try:
            parsed = json.loads(text)
            structured = parsed if isinstance(parsed, dict) else None
        except ValueError:
            structured = None
    if not isinstance(structured, dict):
        structured = None
    if structured is not None and isinstance(structured.get("reply"), str):
        text = structured["reply"]
    usage = env.get("usage") if isinstance(env.get("usage"), dict) else {}
    tokens_in = sum(usage.get(k) or 0 for k in
                    ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    cost = env.get("total_cost_usd")
    return AiResult(structured, text, tokens_in or None, usage.get("output_tokens"),
                    float(cost) if isinstance(cost, (int, float)) else None)
