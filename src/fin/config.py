"""Configuração via variáveis de ambiente / .env."""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

DEFAULT_DB_PATH = "data/fin.db"
DEFAULT_BACKUP_DIR = r"E:\Backups\fin"


class ConfigError(Exception):
    """Variável de configuração ausente ou inválida."""


@dataclass(frozen=True)
class Settings:
    client_id: str
    client_secret: str
    item_ids: list[str]
    db_path: Path

    def __repr__(self) -> str:
        return (
            f"Settings(client_id={self.client_id!r}, client_secret='***', "
            f"item_ids={self.item_ids!r}, db_path={self.db_path!r})"
        )


def _environ(env: Mapping[str, str] | None) -> Mapping[str, str]:
    if env is None:
        # usecwd: o .env é procurado a partir do diretório atual (a tarefa agendada roda
        # na raiz do projeto), não do diretório deste módulo
        load_dotenv(find_dotenv(usecwd=True))
        return os.environ
    return env


def _required(env: Mapping[str, str], name: str) -> str:
    value = (env.get(name) or "").strip()
    if not value:
        raise ConfigError(f"Variável de ambiente ausente: {name}")
    return value


def _db_path(env: Mapping[str, str]) -> Path:
    return Path((env.get("FIN_DB_PATH") or "").strip() or DEFAULT_DB_PATH)


def load_db_path(env: Mapping[str, str] | None = None) -> Path:
    """Só o caminho do banco: comandos que não falam com a Pluggy não exigem as credenciais."""
    return _db_path(_environ(env))


def load_backup_dir(env: Mapping[str, str] | None = None) -> Path:
    """Pasta do backup diário (FIN_BACKUP_DIR; padrão E:\\Backups\\fin). Tem de ser absoluta:
    relativa dependeria do diretório em que a tarefa agendada roda."""
    raw = (_environ(env).get("FIN_BACKUP_DIR") or "").strip()
    if raw and not Path(raw).is_absolute():
        raise ConfigError("FIN_BACKUP_DIR tem de ser um caminho absoluto (ex.: E:\\Backups\\fin)")
    return Path(raw or DEFAULT_BACKUP_DIR)


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = _environ(env)
    client_id = _required(env, "PLUGGY_CLIENT_ID")
    client_secret = _required(env, "PLUGGY_CLIENT_SECRET")
    items = [i.strip() for i in _required(env, "PLUGGY_ITEM_IDS").split(",") if i.strip()]
    if not items:
        raise ConfigError("Variável de ambiente ausente: PLUGGY_ITEM_IDS")
    return Settings(client_id, client_secret, items, _db_path(env))


@dataclass(frozen=True)
class TelegramSettings:
    token: str
    chat_id: int
    db_path: Path

    def __repr__(self) -> str:
        return f"TelegramSettings(token='***', chat_id={self.chat_id!r}, db_path={self.db_path!r})"


def load_pdf_passwords(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Senhas para abrir PDFs protegidos (FIN_PDF_SENHAS, separadas por vírgula ou ';')."""
    raw = _environ(env).get("FIN_PDF_SENHAS") or ""
    return tuple(p.strip() for p in raw.replace(";", ",").split(",") if p.strip())


def load_telegram_token(env: Mapping[str, str] | None = None) -> str:
    """Só o token (usado por `fin telegram-chat-id`, antes de existir TELEGRAM_CHAT_ID)."""
    return _required(_environ(env), "TELEGRAM_BOT_TOKEN")


def load_telegram_settings(env: Mapping[str, str] | None = None) -> TelegramSettings:
    """Config do bot: não exige as variáveis da Pluggy."""
    env = _environ(env)
    token = _required(env, "TELEGRAM_BOT_TOKEN")
    try:
        chat_id = int(_required(env, "TELEGRAM_CHAT_ID"))
    except ValueError:
        raise ConfigError("TELEGRAM_CHAT_ID inválido") from None
    return TelegramSettings(token, chat_id, _db_path(env))
