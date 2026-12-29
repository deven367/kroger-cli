import pytest

ENV_VARS = (
    "KROGER_EMAIL", "KROGER_PASSWORD", "KROGER_DOMAIN", "KROGER_BROWSER", "KROGER_NO_SANDBOX",
    "KROGER_USER_AGENT", "KROGER_DIET_FILE", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
    "KROGER_CLIENT_ID", "KROGER_CLIENT_SECRET", "KROGER_LOCATION_ID", "KROGER_API_BASE", "KROGER_API_ALLOW_CUSTOM_BASE",
)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Point every app directory at a temp dir and scrub credential env vars."""
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    dirs = {name: tmp_path / name for name in ("config", "data", "cache")}
    monkeypatch.setenv("KROGER_CONFIG_DIR", str(dirs["config"]))
    monkeypatch.setenv("KROGER_DATA_DIR", str(dirs["data"]))
    monkeypatch.setenv("KROGER_CACHE_DIR", str(dirs["cache"]))
    return dirs
