from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar


T = TypeVar("T")


def retry_pre_send(
    operation: Callable[[], T],
    *,
    retry_count: int,
    interval_seconds: float,
    sleep: Callable[[float], None],
    is_retryable: Callable[[Exception], bool],
) -> T:
    """Repeat only when the caller's exception check permits another attempt."""
    total_attempts = retry_count + 1
    last_error: Exception | None = None
    for attempt in range(total_attempts):
        try:
            return operation()
        except Exception as error:
            last_error = error
            if attempt == total_attempts - 1 or not is_retryable(error):
                raise
            sleep(interval_seconds)
    assert last_error is not None
    raise last_error
