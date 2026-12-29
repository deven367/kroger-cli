"""User-facing failures shared by the config, API and CLI layers."""

import json
import re
from urllib.parse import quote, quote_plus


class KrogerError(Exception):
    """Base class for expected failures."""


class ConfigError(KrogerError):
    """Invalid or unreadable configuration."""


class KrogerAuthError(KrogerError):
    """Missing or rejected API credentials."""


class KrogerAPIError(KrogerError):
    """The API request failed or returned an unusable response."""


def sanitize(message: object, secrets=()) -> str:
    """Remove credentials, including encoded forms, before displaying an error."""
    text = re.sub(r"(?i)\b(Basic|Bearer)\s+[^\s,\"']+", r"\1 ***", str(message))
    for secret in filter(None, secrets):
        for form in {secret, json.dumps(secret)[1:-1], quote(secret, safe=""), quote_plus(secret)}:
            text = text.replace(form, "***")
    return " ".join(text.split())[:1000]
