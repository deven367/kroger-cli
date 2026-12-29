import stat

import pytest

from kroger_cli import config as cfg
from kroger_cli.errors import ConfigError


def test_config_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert cfg.config_dir() == tmp_path / "config"
    monkeypatch.delenv("KROGER_CONFIG_DIR")
    assert cfg.config_dir() == tmp_path / "xdg" / "kroger-cli"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative")
    assert cfg.config_file() == tmp_path / ".config" / "kroger-cli" / "config.ini"


def test_private_atomic_save_preserves_legacy_settings():
    path = cfg.config_file()
    assert cfg.Settings().location_id is None and not path.exists()
    cfg.write_private_file(path, "[main]\nlocation_id=01400943\ndomain=legacy\nusername=old\n"
                           "[api]\nclient_id=cfg-id\nclient_secret=50%off\n[extra]\nunknown=100%\n")
    settings = cfg.Settings()
    assert settings.api_credentials() == ("cfg-id", "50%off")
    assert settings.location_id == "01400943"
    settings.set_location_id(" 1234ABCD ")
    settings.save()
    assert cfg.Settings().location_id == "1234ABCD"
    assert cfg.Settings().api_credentials() == ("cfg-id", "50%off")
    assert "unknown = 100%" in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert list(path.parent.iterdir()) == [path]


def test_env_and_location_overrides_are_transient(monkeypatch):
    cfg.write_private_file(cfg.config_file(), "[api]\nclient_id=cfg-id\nclient_secret=cfg-secret\n")
    settings = cfg.Settings()
    monkeypatch.setenv("KROGER_CLIENT_ID", "other-id")
    assert settings.api_credentials() == ("other-id", None)
    monkeypatch.setenv("KROGER_CLIENT_SECRET", "env-secret")
    assert settings.api_credentials() == ("other-id", "env-secret")
    monkeypatch.setenv("KROGER_LOCATION_ID", "01400943")
    assert settings.location_id == "01400943"
    settings.set_location_id("70100123", persist=False)
    assert settings.location_id == "70100123"
    with pytest.raises(ConfigError):
        settings.set_location_id("not a store")
    settings.save()
    text = cfg.config_file().read_text()
    assert "env-secret" not in text and "location_id" not in text
