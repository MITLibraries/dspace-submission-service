import logging
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from submitter.config import Config
from submitter.errors import DSpaceRateLimitError

if TYPE_CHECKING:
    import requests
    from urllib3.response import BaseHTTPResponse

logger = logging.getLogger(__name__)
CONFIG = Config()

HTTP_TOO_MANY_REQUESTS = 429


def compute_backoff(attempt: int) -> float:
    """Seconds to wait before specified retry attempt (1-based).

    The wait starts at RATE_LIMIT_BACKOFF_BASE_SECONDS and doubles with each retry,
    and is capped at RATE_LIMIT_MAX_WAIT_SECONDS.
    """
    if attempt < 1:
        return 0.0
    return min(
        CONFIG.rate_limit_backoff_base_seconds * 2 ** (attempt - 1),
        CONFIG.rate_limit_max_wait_seconds,
    )


class DSpaceRetry(Retry):
    """Retry only HTTP 429 responses with doubling waits.

    urllib3 does not copy custom attributes in Retry.new(), so the settings are
    read from the application config rather than stored on the instance.
    """

    def get_backoff_time(self) -> float:
        # urllib3's default returns 0 for the first retry
        return compute_backoff(len(self.history))

    def sleep(self, response: "BaseHTTPResponse | None" = None) -> None:
        wait = self.get_backoff_time()
        if wait <= 0:
            return
        retry_after = response.headers.get("Retry-After") if response else None
        url = getattr(response, "url", None)
        logger.warning(
            f"DSpace rate limited request (HTTP 429): retry {len(self.history)} of "
            f"{CONFIG.rate_limit_max_retries} in {wait:.0f} seconds "
            f"(Retry-After header: {retry_after}, not used) url={url}"
        )
        time.sleep(wait)


def mount_retry_adapter(session: "requests.Session") -> None:
    """Mount an adapter on the session that retries HTTP 429 responses.

    Does nothing if RATE_LIMIT_MAX_RETRIES is 0.  Other failures keep the requests
    default behavior: connection errors and timeouts are not retried.
    """
    max_retries = CONFIG.rate_limit_max_retries
    if max_retries <= 0:
        return
    retry = DSpaceRetry(
        total=max_retries,
        connect=0,
        read=False,
        status_forcelist=[HTTP_TOO_MANY_REQUESTS],
        allowed_methods=None,  # retry every method; the WAF rejects before DSpace acts
        raise_on_status=False,  # return the final 429 instead of raising
        respect_retry_after_header=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)


@contextmanager
def raise_on_rate_limit(session: "requests.Session", context: str) -> Generator[None]:
    """Raise DSpaceRateLimitError for any 429 response that reaches the session.

    With retries enabled, a 429 only reaches the session once retries are exhausted.
    Does nothing if retries are disabled (RATE_LIMIT_MAX_RETRIES=0).
    """

    def hook(response: "requests.Response", **_kwargs: Any) -> None:  # noqa: ANN401
        if response.status_code == HTTP_TOO_MANY_REQUESTS:
            raise DSpaceRateLimitError(response.url, context)

    if CONFIG.rate_limit_max_retries <= 0:
        yield
        return

    session.hooks["response"].append(hook)
    try:
        yield
    finally:
        session.hooks["response"].remove(hook)
