"""XDG paths, private file helpers and the ``config.ini`` settings store."""

from __future__ import annotations

import configparser
import contextlib
import io
import os
import sys
import tempfile
from pathlib import Path

from kroger_cli import helper
from kroger_cli.errors import ConfigError

APP_NAME = "kroger-cli"
DEFAULT_DOMAIN = "kroger.com"
KNOWN_DOMAINS = frozenset(store["domain"] for store in helper.stores.values())

DIR_MODE = 0o700
FILE_MODE = 0o600


# --------------------------------------------------------------------------- paths


def _xdg_dir(override_var: str, xdg_var: str, fallback: str) -> Path:
    override = os.environ.get(override_var)
    if override:
        return Path(override).expanduser()
    base = os.environ.get(xdg_var)
    # The XDG spec says relative values must be ignored.
    if base and os.path.isabs(base):
        return Path(base) / APP_NAME
    return Path.home() / fallback / APP_NAME


def config_dir() -> Path:
    return _xdg_dir("KROGER_CONFIG_DIR", "XDG_CONFIG_HOME", ".config")


def data_dir() -> Path:
    return _xdg_dir("KROGER_DATA_DIR", "XDG_DATA_HOME", os.path.join(".local", "share"))


def cache_dir() -> Path:
    return _xdg_dir("KROGER_CACHE_DIR", "XDG_CACHE_HOME", ".cache")


def config_file() -> Path:
    return config_dir() / "config.ini"


def diet_config_file() -> Path:
    """Optional dietary-filter settings (``KROGER_DIET_FILE`` overrides the location)."""
    override = os.environ.get("KROGER_DIET_FILE")
    if override:
        return Path(override).expanduser()
    return config_dir() / "diet.toml"


def browser_profile_dir() -> Path:
    return data_dir() / "browser-profile"


def storage_state_file() -> Path:
    return data_dir() / "storage_state.json"


def cache_file() -> Path:
    return cache_dir() / "cache.json"


# ------------------------------------------------------------------ private files


def ensure_private_dir(path: Path, mode: int = DIR_MODE) -> Path:
    """Create ``path`` (and parents) and enforce ``mode`` when newly created."""
    path = Path(path)
    existed = path.exists()
    path.mkdir(parents=True, exist_ok=True, mode=mode)
    if not existed and os.name == "posix":
        os.chmod(path, mode)
    return path


def write_private_file(path: Path, text: str, mode: int = FILE_MODE) -> None:
    """Atomically write ``text`` to ``path`` with ``mode`` permissions.

    The temp file is created with 0600 from the start (``mkstemp``), so the
    secret never exists on disk with looser permissions.
    """
    path = Path(path)
    ensure_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if os.name == "posix":
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


# ------------------------------------------------------------------------ domains


def normalize_domain(domain: str) -> str:
    """Return the canonical store domain or raise :class:`ConfigError`."""
    value = (domain or "").strip().lower().rstrip(".")
    if value.startswith("https://"):
        value = value[len("https://"):]
    if value.startswith("www."):
        value = value[len("www."):]
    value = value.rstrip("/")
    if value not in KNOWN_DOMAINS:
        known = ", ".join(sorted(KNOWN_DOMAINS))
        raise ConfigError(f"Unknown store domain {domain!r}. Expected one of: {known}")
    return value


# ----------------------------------------------------------------------- settings


class Settings:
    """``config.ini`` wrapper.

    Uses :class:`configparser.RawConfigParser` so values containing ``%`` (for
    example passwords) never trigger interpolation errors. Nothing is written to
    disk until :meth:`save` is called explicitly.
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else config_file()
        self.parser = configparser.RawConfigParser()
        self._apply_defaults()
        self.exists = self.path.exists()
        if self.exists:
            try:
                with open(self.path, encoding="utf-8") as f:
                    self.parser.read_file(f)
            except (OSError, configparser.Error) as exc:
                raise ConfigError(f"Could not read {self.path}: {exc}") from exc
            self._apply_defaults()
        self._domain_override: str | None = None

    def _apply_defaults(self) -> None:
        for section, values in (
            ("main", {"username": "", "password": "", "domain": DEFAULT_DOMAIN}),
            ("profile", {"first_name": ""}),
        ):
            if not self.parser.has_section(section):
                self.parser.add_section(section)
            for key, value in values.items():
                if not self.parser.has_option(section, key):
                    self.parser.set(section, key, value)

    # -- domain ------------------------------------------------------------------

    @property
    def domain(self) -> str:
        if self._domain_override is not None:
            return self._domain_override
        return normalize_domain(self.parser.get("main", "domain", fallback=DEFAULT_DOMAIN) or DEFAULT_DOMAIN)

    def set_domain(self, domain: str, persist: bool = True) -> str:
        value = normalize_domain(domain)
        if persist:
            self.parser.set("main", "domain", value)
            self._domain_override = None
        else:
            self._domain_override = value
        return value

    # -- credentials -------------------------------------------------------------

    def credentials(self) -> tuple[str | None, str | None]:
        """Return ``(email, password)``; env vars win over ``config.ini``.

        ``KROGER_EMAIL``/``KROGER_PASSWORD`` are never written to disk. The
        config password is only paired with an env email when both name the same
        account, so credentials from two different accounts are never mixed.
        """
        cfg_email = self.parser.get("main", "username", fallback="") or None
        cfg_password = self.parser.get("main", "password", fallback="") or None
        env_email = os.environ.get("KROGER_EMAIL") or None
        env_password = os.environ.get("KROGER_PASSWORD") or None

        email = env_email or cfg_email
        if env_password:
            password = env_password
        elif env_email:
            password = cfg_password if (cfg_email and env_email.lower() == cfg_email.lower()) else None
        else:
            password = cfg_password
        return email, password

    def set_credentials(self, email: str, password: str) -> None:
        self.parser.set("main", "username", email)
        self.parser.set("main", "password", password)

    # -- persistence -------------------------------------------------------------

    def save(self) -> None:
        buf = io.StringIO()
        self.parser.write(buf)
        write_private_file(self.path, buf.getvalue())
        self.exists = True

    def profile(self) -> dict[str, str]:
        return dict(self.parser.items("profile"))


def has_display() -> bool:
    """Whether a headed browser window can be shown."""
    if sys.platform.startswith("linux") or "bsd" in sys.platform:
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True
