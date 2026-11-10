from pathlib import Path

import pytest

from fin.config import ConfigError, load_db_path, load_settings, load_telegram_settings


def test_missing_secret_names_variable():
    with pytest.raises(ConfigError, match="PLUGGY_CLIENT_SECRET"):
        load_settings({"PLUGGY_CLIENT_ID": "x", "PLUGGY_ITEM_IDS": "a"})


def test_repr_masks_secret():
    s = load_settings({"PLUGGY_CLIENT_ID": "x", "PLUGGY_CLIENT_SECRET": "s3cr3t", "PLUGGY_ITEM_IDS": "a, b"})
    assert s.item_ids == ["a", "b"] and "s3cr3t" not in repr(s)


def test_default_db_path():
    s = load_settings({"PLUGGY_CLIENT_ID": "x", "PLUGGY_CLIENT_SECRET": "s", "PLUGGY_ITEM_IDS": "a"})
    assert str(s.db_path).replace("\\", "/") == "data/fin.db"


def test_load_db_path_ignores_pluggy_vars():
    assert load_db_path({"FIN_DB_PATH": " x/y.db "}) == Path("x/y.db")
    assert load_db_path({}) == Path("data/fin.db")


def test_dotenv_found_from_cwd(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("FIN_DB_PATH=from-dotenv.db\n", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    monkeypatch.chdir(sub)
    monkeypatch.setenv("FIN_DB_PATH", "placeholder")  # registra restauração (ausente)
    monkeypatch.delenv("FIN_DB_PATH")
    assert load_db_path() == Path("from-dotenv.db")


def test_telegram_settings_negative_chat_id():
    s = load_telegram_settings({"TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "-100"})
    assert s.chat_id == -100
    assert "123:abc" not in repr(s)


def test_telegram_missing_token():
    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN"):
        load_telegram_settings({"TELEGRAM_CHAT_ID": "1"})


def test_telegram_invalid_chat_id():
    with pytest.raises(ConfigError, match="TELEGRAM_CHAT_ID"):
        load_telegram_settings({"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "abc"})
