"""Retry policy for the requests sent to Microsoft Graph.

- Throttled requests (429, 503) are always retried after the delay given by
  the Retry-After header, and all the requests of the process for the same
  application and tenant wait meanwhile.
- Errors raised before the request is sent are always retried.
- Errors after which the request may have been processed (timeouts, 500, 502,
  504) are retried only for idempotent requests.

see https://learn.microsoft.com/en-us/graph/throttling
"""

import asyncio
import datetime
import email.utils
import logging
import random
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
from httpx import HTTPStatusError, Response

_logger = logging.getLogger(__name__)

# Methods considered idempotent (RFC 9110). A request using one of these methods
# can be replayed safely even if the outcome of the previous attempt is unknown.
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})

# Errors raised before the request reached the server: always safe to retry.
HTTPX_NOT_SENT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ProxyError,
)

# Errors raised after the request may have been sent: the server may have
# processed it. Only retried for idempotent requests.
HTTPX_UNCERTAIN_ERRORS = (
    asyncio.TimeoutError,
    httpx.NetworkError,
    httpx.TimeoutException,
    httpx.RemoteProtocolError,
)

# Throttling responses: the request was not processed and must be retried after
# the delay given by the Retry-After header.
HTTPX_THROTTLING_HTTP_STATUS_CODES = frozenset({429, 503})

# Server errors for which the request may or may not have been processed. Only
# retried for idempotent requests.
HTTPX_UNCERTAIN_HTTP_STATUS_CODES = frozenset({500, 502, 504})

# Default maximum number of attempts for a request
DEFAULT_RETRIES = 5

# Default maximum delay (in seconds) we accept to wait before retrying a request.
DEFAULT_MAX_RETRY_WAIT = 60.0

# Exponential backoff used when the server gives no Retry-After header
RETRY_BACKOFF_BASE = 1.0
RETRY_BACKOFF_MAX = 30.0

# Random delay added at the end of a throttling, so that the requests waiting
# for it, including those of other processes which received the same
# Retry-After, don't all resume at the same time: up to 10% of the delay, and
# at least up to 0.5 second.
THROTTLING_JITTER = 0.1
THROTTLING_JITTER_MIN = 0.5

# Monotonic time until which the requests of an application on a tenant must
# wait because Microsoft Graph throttled it. Shared by all the filesystems and
# threads of the process: throttled requests still count against the limits,
# so the concurrent requests must not each get their own 429.
_THROTTLED_UNTIL: dict[str, float] = {}
_THROTTLED_UNTIL_LOCK = threading.Lock()


def parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header value into a delay in seconds.

    Microsoft Graph sends a number of seconds, but RFC 9110 also allows
    an HTTP-date. Returns None if the value is missing or invalid.
    """
    if not value:
        return None
    try:
        return max(float(value), 0.0)
    except ValueError:
        pass
    try:
        retry_at = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=datetime.timezone.utc)
    now = datetime.datetime.now(datetime.timezone.utc)
    return max((retry_at - now).total_seconds(), 0.0)


def is_uncertain_failure(error: Exception) -> bool:
    """Return True if the request may have been processed despite the error."""
    if isinstance(error, HTTPX_NOT_SENT_ERRORS):
        return False
    if isinstance(error, HTTPX_UNCERTAIN_ERRORS):
        return True
    return (
        isinstance(error, HTTPStatusError)
        and error.response.status_code in HTTPX_UNCERTAIN_HTTP_STATUS_CODES
    )


async def _sleep(delay: float):
    await asyncio.sleep(delay)


@dataclass
class RetryPolicy:
    """Retry policy for the requests of an application on a tenant.

    retries: maximum number of attempts for a request.
    max_retry_wait: maximum delay in seconds to wait before retrying a
        request. If the server asks to wait longer, the error is raised.
    throttling_key: key identifying the application and the tenant, whose
        requests wait together when one of them is throttled.
    """

    retries: int = DEFAULT_RETRIES
    max_retry_wait: float = DEFAULT_MAX_RETRY_WAIT
    throttling_key: str = ""

    def backoff_delay(self, attempt: int) -> float:
        """Exponential backoff with jitter, when the server gives no delay."""
        delay = min(RETRY_BACKOFF_BASE * 2**attempt, RETRY_BACKOFF_MAX)
        return min(delay, self.max_retry_wait) * random.uniform(0.5, 1.0)

    async def backoff(self, attempt: int):
        """Wait before the next attempt."""
        await _sleep(self.backoff_delay(attempt))

    def throttling_jitter(self, delay: float) -> float:
        """Random delay added at the end of a throttling, so that the requests waiting
        for it don't all resume at the same time."""
        return random.uniform(0, max(THROTTLING_JITTER_MIN, delay * THROTTLING_JITTER))

    async def wait_if_throttled(self):
        """Wait until the throttling of the application is over.

        The throttling may be extended by another request meanwhile: wait
        again in this case, otherwise this request would be throttled too.
        """
        waited_until = None
        while True:
            until = _THROTTLED_UNTIL.get(self.throttling_key)
            if until is None or until == waited_until:
                return
            remaining = min(until - time.monotonic(), self.max_retry_wait)
            if remaining <= 0:
                return
            remaining += self.throttling_jitter(remaining)
            _logger.debug("Throttled by Microsoft Graph, waiting %.1fs", remaining)
            await _sleep(remaining)
            waited_until = until

    def register_throttling(self, delay: float):
        """Make all the requests of the application wait for ``delay`` seconds."""
        until = time.monotonic() + delay
        with _THROTTLED_UNTIL_LOCK:
            now = time.monotonic()
            # drop expired entries to keep the registry small
            for key in [k for k, v in _THROTTLED_UNTIL.items() if v <= now]:
                del _THROTTLED_UNTIL[key]
            current = _THROTTLED_UNTIL.get(self.throttling_key, 0.0)
            _THROTTLED_UNTIL[self.throttling_key] = max(current, until)

    async def send(  # noqa: C901
        self,
        request: Callable[[], Awaitable[Response]],
        http_method: str,
        idempotent: bool | None = None,
    ) -> Response:
        """Send a request, retrying it according to the policy.

        request: function sending the request.
        http_method: method of the request, used to know if it is idempotent.
        idempotent: override the idempotency derived from the method.

        Raises the last error if the request can't be retried anymore.
        """
        http_method = http_method.upper()
        if idempotent is None:
            idempotent = http_method in IDEMPOTENT_METHODS
        # True if a previous attempt may have been processed by the server
        maybe_processed = False
        for attempt in range(self.retries):
            last_attempt = attempt == self.retries - 1
            await self.wait_if_throttled()
            try:
                response = await request()
                response.raise_for_status()
                return response
            except HTTPX_NOT_SENT_ERRORS as e:
                if last_attempt:
                    raise
                _logger.debug("Retryable error: %r", e)
            except HTTPX_UNCERTAIN_ERRORS as e:
                if not idempotent or last_attempt:
                    raise
                maybe_processed = True
                _logger.debug("Retryable error: %r", e)
            except HTTPStatusError as e:
                status_code = e.response.status_code
                if status_code in HTTPX_THROTTLING_HTTP_STATUS_CODES:
                    retry_after = parse_retry_after(
                        e.response.headers.get("Retry-After")
                    )
                    delay = (
                        retry_after
                        if retry_after is not None
                        else self.backoff_delay(attempt)
                    )
                    if delay > self.max_retry_wait:
                        _logger.warning(
                            "Throttled by Microsoft Graph (HTTP %s): retry after "
                            "%.1fs exceeds max_retry_wait (%.1fs)",
                            status_code,
                            delay,
                            self.max_retry_wait,
                        )
                        raise
                    self.register_throttling(delay)
                    if last_attempt:
                        raise
                    _logger.debug(
                        "Throttled by Microsoft Graph (HTTP %s), retry in %.1fs",
                        status_code,
                        delay,
                    )
                    # the delay is waited by wait_if_throttled
                    continue
                if status_code == 404 and http_method == "DELETE" and maybe_processed:
                    # a previous attempt deleted the resource
                    _logger.debug("Resource already deleted by a previous attempt")
                    return e.response
                if (
                    status_code in HTTPX_UNCERTAIN_HTTP_STATUS_CODES
                    and idempotent
                    and not last_attempt
                ):
                    maybe_processed = True
                    _logger.debug("Retryable HTTP status code: %s", status_code)
                else:
                    if status_code != 404:
                        _logger.error(
                            "HTTP error %s: %s", status_code, e.response.content
                        )
                    raise
            await self.backoff(attempt)
