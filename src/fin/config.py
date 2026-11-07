"""Configuração via variáveis de ambiente / .env."""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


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


def _required(env: Mapping[str, str], name: str) -> str:
    value = (env.get(name) or "").strip()
    if not value:
        raise ConfigError(f"Variável de ambiente ausente: {name}")
    return value


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    if env is None:
        load_dotenv()
        env = os.environ
    client_id = _required(env, "PLUGGY_CLIENT_ID")
    client_secret = _required(env, "PLUGGY_CLIENT_SECRET")
    items = [i.strip() for i in _required(env, "PLUGGY_ITEM_IDS").split(",") if i.strip()]
    if not items:
        raise ConfigError("Variável de ambiente ausente: PLUGGY_ITEM_IDS")
    db_path = Path((env.get("FIN_DB_PATH") or "").strip() or "data/fin.db")
    return Settings(client_id, client_secret, items, db_path)
