"""Exception hierarchy shared by the config, API and CLI layers."""


class KrogerError(Exception):
    """Base class for every expected, user-facing failure."""


class ConfigError(KrogerError):
    """Invalid or unreadable configuration (unknown domain, bad file, ...)."""


class KrogerAuthError(KrogerError):
    """Signing in failed or is impossible in the current environment."""


class KrogerAPIError(KrogerError):
    """Signed in, but Kroger returned something we could not use."""
