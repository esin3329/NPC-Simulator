"""Single entry point for every Gemini call made by the agents.

Configuration is read from the environment at call time, so values loaded from `.env`
after import still apply.
"""

import logging
import math
import os
import random
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar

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

DEFAULT_MODEL = "gemini-3.5-flash-lite"
# google-genai 3.x defaults to v1, which lacks some preview models and "-latest" aliases.
# The app was built against v1beta, so keep it unless the operator chooses otherwise.
DEFAULT_API_VERSION = "v1beta"
DEFAULT_TIMEOUT_SECONDS = 120.0
# The Gemini API rejects request deadlines shorter than this.
MIN_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_RETRIES = 2
RETRY_BASE_DELAY_SECONDS = 1.0
RETRY_MAX_DELAY_SECONDS = 30.0
# Leaves headroom under the 300s request timeout used for Cloud Run.
DEFAULT_SYNC_DEADLINE_SECONDS = 240.0
DEFAULT_JOB_DEADLINE_SECONDS = 300.0
# A call only starts with MIN_TIMEOUT_SECONDS left, so a budget that small would fail every run.
MIN_DEADLINE_SECONDS = 30.0

# Timeouts, dropped connections, and servers that hang up. Other transport errors
# (bad URL, illegal header value) fail the same way every time, so they are excluded.
_TRANSIENT_TRANSPORT_ERRORS = (ConnectionError, TimeoutError) + tuple(
    getattr(module, name)
    for module in (httpx, httpx2)
    if module is not None
    for name in ("TimeoutException", "NetworkError", "RemoteProtocolError")
)


class GenerationDeadlineExceeded(TimeoutError):
    """The time budget set with deadline() ran out."""


_deadline_at: ContextVar[float | None] = ContextVar("gemini_deadline_at", default=None)


@contextmanager
def deadline(seconds: float | None):
    """Share one time budget across every Gemini call made inside this block. None or 0 means
    no limit. A pipeline makes several calls, so per-call limits cannot bound a request."""
    if not seconds or seconds <= 0:
        yield
        return
    token = _deadline_at.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _deadline_at.reset(token)


def remaining_seconds() -> float | None:
    """Time left in the current deadline() block, or None when there is no limit."""
    deadline_at = _deadline_at.get()
    return None if deadline_at is None else deadline_at - time.monotonic()


# One list per active collect_usage() block (innermost last), so nested blocks all see the calls.
_usage_sinks: ContextVar[tuple[list[dict], ...]] = ContextVar("gemini_usage_sinks", default=())


@contextmanager
def collect_usage():
    """Collect one record per successful generate_text() call made inside this block:
    {"prompt_token_count", "candidates_token_count", "thoughts_token_count", "model_version"}.
    A value the response does not carry is None. generate_text keeps returning a plain str."""
    records: list[dict] = []
    token = _usage_sinks.set(_usage_sinks.get() + (records,))
    try:
        yield records
    finally:
        _usage_sinks.reset(token)


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _record_usage(response: object) -> None:
    sinks = _usage_sinks.get()
    if not sinks:
        return
    metadata = getattr(response, "usage_metadata", None)
    model_version = getattr(response, "model_version", None)
    record = {
        "prompt_token_count": _count(getattr(metadata, "prompt_token_count", None)),
        "candidates_token_count": _count(getattr(metadata, "candidates_token_count", None)),
        "thoughts_token_count": _count(getattr(metadata, "thoughts_token_count", None)),
        "model_version": model_version if isinstance(model_version, str) else None,
    }
    for sink in sinks:
        sink.append(dict(record))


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


def _env_deadline(name: str, default: float) -> float:
    seconds = _env_number(name, default, 0)
    return max(MIN_DEADLINE_SECONDS, seconds) if seconds else 0


def get_sync_deadline_seconds() -> float:
    """Budget for the synchronous /api/v1/generate request. 0 disables it."""
    return _env_deadline("SYNC_GENERATION_DEADLINE_SECONDS", DEFAULT_SYNC_DEADLINE_SECONDS)


def get_job_deadline_seconds() -> float:
    """Budget for one asynchronous generation job, counted from when it runs. 0 disables it."""
    return _env_deadline("GENERATION_JOB_DEADLINE_SECONDS", DEFAULT_JOB_DEADLINE_SECONDS)


def is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, errors.APIError):
        code = exc.code
        return isinstance(code, int) and (code in (408, 429) or 500 <= code < 600)
    return isinstance(exc, _TRANSIENT_TRANSPORT_ERRORS)


def _requested_retry_delay(exc: BaseException) -> float | None:
    """The wait a 429 response asks for (google.rpc.RetryInfo), in seconds."""
    if not isinstance(exc, errors.APIError) or exc.code != 429 or not isinstance(exc.details, dict):
        return None
    error = exc.details.get("error", exc.details)
    details = error.get("details") if isinstance(error, dict) else None
    for detail in details if isinstance(details, list) else []:
        if isinstance(detail, dict) and str(detail.get("@type", "")).endswith("google.rpc.RetryInfo"):
            match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)s", str(detail.get("retryDelay", "")))
            return float(match.group(1)) if match else None
    return None


def _http_options(timeout_seconds: float) -> types.HttpOptions:
    options = {
        "timeout": int(timeout_seconds * 1000),
        # generate_text owns retries. SDK retries would multiply attempts, ignore the deadline
        # and could retry statuses we treat as permanent.
        "retry_options": types.HttpRetryOptions(attempts=1),
    }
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

    A 429 that names a wait (RetryInfo) is retried no sooner than that, and is not retried
    when the wait is longer than RETRY_MAX_DELAY_SECONDS.

    Inside deadline(), attempts are shortened to the remaining budget and retries that
    cannot fit are skipped. When the budget runs out, GenerationDeadlineExceeded is raised,
    except that an HTTP error already received is still re-raised as APIError (a 408 or 504
    that used up the budget counts as running out).
    """
    model = get_model_name()
    max_retries = get_max_retries()

    retries = 0
    while True:
        timeout = get_timeout_seconds()
        remaining = remaining_seconds()
        if remaining is not None:
            if remaining < MIN_TIMEOUT_SECONDS:
                raise GenerationDeadlineExceeded("No time left to start another Gemini call.")
            timeout = min(timeout, remaining)
        client_options = {"http_options": _http_options(timeout)}
        if api_key:
            client_options["api_key"] = api_key
        try:
            # Keep the client referenced until the call returns: it closes its connection when collected.
            client = genai.Client(**client_options)
            response = client.models.generate_content(model=model, contents=contents, config=config)
            text = response.text or ""
            _record_usage(response)
            return text
        except Exception as exc:
            if not is_transient_error(exc):
                raise
            remaining = remaining_seconds()
            out_of_time = remaining is not None and remaining < MIN_TIMEOUT_SECONDS
            if retries >= max_retries and not out_of_time:
                raise
            requested = _requested_retry_delay(exc) or 0.0
            if requested > RETRY_MAX_DELAY_SECONDS:
                # Longer than we are willing to wait, and retrying sooner would only fail
                # again, so report the 429 now.
                raise
            # Never retry sooner than a 429 asks. A wait that does not fit in the budget
            # is handled below.
            delay = max(_retry_delay(retries + 1), requested)
            if out_of_time or (remaining is not None and remaining - delay < MIN_TIMEOUT_SECONDS):
                if isinstance(exc, errors.APIError) and not (out_of_time and exc.code in (408, 504)):
                    raise
                raise GenerationDeadlineExceeded("Gemini did not answer within the time budget.") from exc
            retries += 1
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
