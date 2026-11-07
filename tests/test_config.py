import pytest

from fin.config import ConfigError, load_settings


def test_missing_secret_names_variable():
    with pytest.raises(ConfigError, match="PLUGGY_CLIENT_SECRET"):
        load_settings({"PLUGGY_CLIENT_ID": "x", "PLUGGY_ITEM_IDS": "a"})


def test_repr_masks_secret():
    s = load_settings({"PLUGGY_CLIENT_ID": "x", "PLUGGY_CLIENT_SECRET": "s3cr3t", "PLUGGY_ITEM_IDS": "a, b"})
    assert s.item_ids == ["a", "b"] and "s3cr3t" not in repr(s)


def test_default_db_path():
    s = load_settings({"PLUGGY_CLIENT_ID": "x", "PLUGGY_CLIENT_SECRET": "s", "PLUGGY_ITEM_IDS": "a"})
    assert str(s.db_path).replace("\\", "/") == "data/fin.db"
