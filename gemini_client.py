"""Single entry point for every Gemini call made by the agents.

Configuration is read from the environment at call time, so values loaded from `.env`
after import still apply.
"""

import logging
import math
import os
import random
import time

from google import genai
from google.genai import errors, types

try:
    import httpx
except ImportError:  # pragma: no cover - depends on the installed google-genai backend
    httpx = None

try:
    import httpx2
except ImportError:  # pragma: no cover
    httpx2 = None


logger = logging.getLogger("npc_simulator")

DEFAULT_MODEL = "gemini-2.5-flash"
# google-genai 3.x defaults to v1, which lacks some preview models and "-latest" aliases.
# The app was built against v1beta, so keep it unless the operator chooses otherwise.
DEFAULT_API_VERSION = "v1beta"
DEFAULT_TIMEOUT_SECONDS = 120.0
# The Gemini API rejects request deadlines shorter than this.
MIN_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_RETRIES = 2
RETRY_BASE_DELAY_SECONDS = 1.0
RETRY_MAX_DELAY_SECONDS = 30.0

# Timeouts, dropped connections, and servers that hang up. Other transport errors
# (bad URL, illegal header value) fail the same way every time, so they are excluded.
_TRANSIENT_TRANSPORT_ERRORS = (ConnectionError, TimeoutError) + tuple(
    getattr(module, name)
    for module in (httpx, httpx2)
    if module is not None
    for name in ("TimeoutException", "NetworkError", "RemoteProtocolError")
)


def get_model_name() -> str:
    return os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_MODEL


def _env_number(name: str, default: float, minimum: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value):
        logger.warning("Ignoring invalid %s; using %s.", name, default)
        return default
    return max(minimum, value)


def get_timeout_seconds() -> float:
    return _env_number("GEMINI_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS, MIN_TIMEOUT_SECONDS)


def get_max_retries() -> int:
    return int(_env_number("GEMINI_MAX_RETRIES", DEFAULT_MAX_RETRIES, 0))


def is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, errors.APIError):
        code = exc.code
        return isinstance(code, int) and (code in (408, 429) or 500 <= code < 600)
    return isinstance(exc, _TRANSIENT_TRANSPORT_ERRORS)


def _http_options() -> types.HttpOptions:
    options = {"timeout": int(get_timeout_seconds() * 1000)}
    # A version set in code overrides the SDK's own variable, so only set it when that is unset.
    if not os.getenv("GOOGLE_GENAI_API_VERSION", "").strip():
        options["api_version"] = DEFAULT_API_VERSION
    return types.HttpOptions(**options)


def _retry_delay(retry_number: int) -> float:
    delay = RETRY_BASE_DELAY_SECONDS * 2 ** (retry_number - 1)
    return min(delay + random.uniform(0, RETRY_BASE_DELAY_SECONDS), RETRY_MAX_DELAY_SECONDS)


def generate_text(
    contents: str,
    config: types.GenerateContentConfig,
    api_key: str | None = None,
) -> str:
    """Call Gemini and return the response text ("" when the model returns none).

    Only transient failures are retried, with exponential backoff, at most
    GEMINI_MAX_RETRIES times. GEMINI_TIMEOUT_SECONDS applies to each attempt. The last
    error is re-raised unchanged (HTTP failures stay google.genai errors.APIError), which
    orchestrator.public_error_message relies on.
    """
    client_options = {"http_options": _http_options()}
    if api_key:
        client_options["api_key"] = api_key
    # Keep the client referenced until the call returns: it closes its connection when collected.
    client = genai.Client(**client_options)
    model = get_model_name()
    max_retries = get_max_retries()

    retries = 0
    while True:
        try:
            response = client.models.generate_content(model=model, contents=contents, config=config)
            return response.text or ""
        except Exception as exc:
            if retries >= max_retries or not is_transient_error(exc):
                raise
            retries += 1
            delay = _retry_delay(retries)
            # Only the type and status code are logged: SDK error text can include request internals.
            logger.warning(
                "Transient Gemini error (%s, code=%s). Retry %s/%s in %.1fs.",
                type(exc).__name__,
                getattr(exc, "code", None),
                retries,
                max_retries,
                delay,
            )
            time.sleep(delay)
