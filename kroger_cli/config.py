"""Private settings for the Kroger Public API and the default store."""

from __future__ import annotations

import configparser
import contextlib
import io
import os
import re
import tempfile
from pathlib import Path

from kroger_cli.errors import ConfigError


def config_dir() -> Path:
    override = os.environ.get("KROGER_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    base = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    return (base if base.is_absolute() else Path.home() / ".config") / "kroger-cli"


def config_file() -> Path:
    return config_dir() / "config.ini"


def diet_config_file() -> Path:
    override = os.environ.get("KROGER_DIET_FILE")
    return Path(override).expanduser() if override else config_dir() / "diet.toml"


def ensure_private_dir(path: Path) -> Path:
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def write_private_file(path: Path, text: str) -> None:
    """Replace atomically, with the temporary file private from creation."""
    path = Path(path)
    ensure_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def normalize_location_id(location_id: str) -> str:
    value = (location_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9]{8}", value):
        raise ConfigError("Invalid store location id. Expected 8 letters/digits from `kroger stores --zip ZIP`.")
    return value


class Settings:
    """Read only the supported keys and preserve unrelated entries on save."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else config_file()
        self.parser = configparser.RawConfigParser()
        self.parser.add_section("main")
        try:
            with self.path.open(encoding="utf-8") as f:
                self.parser.read_file(f)
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError, configparser.Error) as exc:
            # A parser exception can contain a line from the credentials file.
            raise ConfigError(f"Could not read {self.path}. Check permissions and INI syntax.") from exc
        self._location_override: str | None = None

    def api_credentials(self) -> tuple[str | None, str | None]:
        """Never pair one app's client ID with another app's stored secret."""
        cfg_id = self.parser.get("api", "client_id", fallback="") or None
        cfg_secret = self.parser.get("api", "client_secret", fallback="") or None
        env_id = os.environ.get("KROGER_CLIENT_ID") or None
        env_secret = os.environ.get("KROGER_CLIENT_SECRET") or None
        if env_secret:
            return env_id, env_secret
        if env_id:
            return env_id, cfg_secret if env_id == cfg_id else None
        return cfg_id, cfg_secret

    @property
    def location_id(self) -> str | None:
        value = (self._location_override or os.environ.get("KROGER_LOCATION_ID")
                 or self.parser.get("main", "location_id", fallback=""))
        return normalize_location_id(value) if value else None

    def set_location_id(self, location_id: str, persist: bool = True) -> str:
        value = normalize_location_id(location_id)
        if persist:
            self.parser.set("main", "location_id", value)
            self._location_override = None
        else:
            self._location_override = value
        return value

    def save(self) -> None:
        buf = io.StringIO()
        self.parser.write(buf)
        write_private_file(self.path, buf.getvalue())
