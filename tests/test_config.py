import os
import stat

import pytest

from kroger_cli import config as cfg
from kroger_cli.errors import ConfigError


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_overrides_win(isolated_env):
    assert cfg.config_dir() == isolated_env["config"]
    assert cfg.config_file() == isolated_env["config"] / "config.ini"
    assert cfg.browser_profile_dir() == isolated_env["data"] / "sessions" / "kroger.com" / "browser-profile"
    assert cfg.storage_state_file("ralphs.com") == (isolated_env["data"] / "sessions" / "ralphs.com"
                                                    / "storage_state.json")
    assert cfg.cache_file() == isolated_env["cache"] / "cache.json"


def test_xdg_resolution(tmp_path, monkeypatch):
    for var in ("KROGER_CONFIG_DIR", "KROGER_DATA_DIR", "KROGER_CACHE_DIR"):
        monkeypatch.delenv(var)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xc"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xd"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xk"))
    assert cfg.config_dir() == tmp_path / "xc" / "kroger-cli"
    assert cfg.data_dir() == tmp_path / "xd" / "kroger-cli"
    assert cfg.cache_dir() == tmp_path / "xk" / "kroger-cli"


def test_xdg_defaults_and_relative_ignored(tmp_path, monkeypatch):
    for var in ("KROGER_CONFIG_DIR", "KROGER_DATA_DIR", "KROGER_CACHE_DIR"):
        monkeypatch.delenv(var)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/path")
    assert cfg.config_dir() == tmp_path / ".config" / "kroger-cli"
    assert cfg.data_dir() == tmp_path / ".local" / "share" / "kroger-cli"
    assert cfg.cache_dir() == tmp_path / ".cache" / "kroger-cli"


def test_settings_lazy_no_file_written():
    settings = cfg.Settings()
    assert not settings.exists
    assert settings.domain == "kroger.com"
    assert not cfg.config_file().exists()


def test_save_permissions():
    settings = cfg.Settings()
    settings.set_credentials("user@example.com", "secret")
    settings.save()
    assert mode(cfg.config_file()) == 0o600
    assert mode(cfg.config_dir()) == 0o700


def test_write_private_file_perms_and_atomic(tmp_path):
    target = tmp_path / "sub" / "secret.json"
    cfg.write_private_file(target, "{}")
    cfg.write_private_file(target, '{"a": 1}')
    assert target.read_text() == '{"a": 1}'
    assert mode(target) == 0o600
    assert [p.name for p in target.parent.iterdir()] == ["secret.json"]  # no temp leftovers


def test_percent_password_roundtrip():
    settings = cfg.Settings()
    settings.set_credentials("user@example.com", "p%ss%(word)s%%")
    settings.save()
    reloaded = cfg.Settings()
    assert reloaded.credentials() == ("user@example.com", "p%ss%(word)s%%")


def test_percent_password_handwritten_file():
    path = cfg.config_file()
    path.parent.mkdir(parents=True)
    path.write_text("[main]\nusername = a@example.com\npassword = 100%sure\ndomain = ralphs.com\n")
    settings = cfg.Settings()
    assert settings.credentials() == ("a@example.com", "100%sure")
    assert settings.domain == "ralphs.com"


@pytest.mark.parametrize("value,expected", [
    ("kroger.com", "kroger.com"),
    ("www.Ralphs.com", "ralphs.com"),
    ("https://www.qfc.com/", "qfc.com"),
    ("metromarket.net", "metromarket.net"),
])
def test_domain_normalization(value, expected):
    assert cfg.normalize_domain(value) == expected


@pytest.mark.parametrize("value", ["evil.com", "kroger.com.evil.com", "", "login.kroger.com", "kroger.co"])
def test_domain_rejected(value):
    with pytest.raises(ConfigError, match="Unknown store domain"):
        cfg.normalize_domain(value)


def test_stored_unknown_domain_rejected():
    path = cfg.config_file()
    path.parent.mkdir(parents=True)
    path.write_text("[main]\ndomain = evil.example\n")
    with pytest.raises(ConfigError):
        cfg.Settings().domain  # noqa: B018


def test_domain_override_not_persisted():
    settings = cfg.Settings()
    settings.set_domain("dillons.com", persist=False)
    assert settings.domain == "dillons.com"
    assert settings.parser.get("main", "domain") == "kroger.com"


def test_env_credentials_take_precedence_and_never_written(monkeypatch):
    settings = cfg.Settings()
    settings.set_credentials("file@example.com", "filepw")
    settings.save()
    monkeypatch.setenv("KROGER_EMAIL", "env@example.com")
    monkeypatch.setenv("KROGER_PASSWORD", "envpw")
    settings = cfg.Settings()
    assert settings.credentials() == ("env@example.com", "envpw")
    settings.save()
    text = cfg.config_file().read_text()
    assert "envpw" not in text and "env@example.com" not in text


def test_env_email_does_not_borrow_other_accounts_password(monkeypatch):
    settings = cfg.Settings()
    settings.set_credentials("file@example.com", "filepw")
    monkeypatch.setenv("KROGER_EMAIL", "other@example.com")
    assert settings.credentials() == ("other@example.com", None)
    monkeypatch.setenv("KROGER_EMAIL", "FILE@example.com")
    assert settings.credentials() == ("FILE@example.com", "filepw")
    # Also do not borrow a password when config username is blank.
    settings.set_credentials("", "orphanpw")
    monkeypatch.setenv("KROGER_EMAIL", "env@example.com")
    assert settings.credentials() == ("env@example.com", None)


def test_has_display(monkeypatch):
    monkeypatch.setattr(cfg.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert not cfg.has_display()
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    assert cfg.has_display()
    monkeypatch.setattr(cfg.sys, "platform", "darwin")
    monkeypatch.delenv("WAYLAND_DISPLAY")
    assert cfg.has_display()
