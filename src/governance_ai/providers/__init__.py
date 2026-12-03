"""Ticket-provider write-back services."""

from governance_ai.core.validation import positive_float_env, positive_int_env

DEFAULT_WRITEBACK_TIMEOUT = 30.0
DEFAULT_WRITEBACK_PAGE_SIZE = 100
DEFAULT_WRITEBACK_MAX_PAGES = 100


def writeback_pagination(page_size: int | None = None, max_pages: int | None = None) -> tuple[int, int]:
    values = []
    for name, value, default, maximum in (
            ("GOVAI_WRITEBACK_PAGE_SIZE", page_size, DEFAULT_WRITEBACK_PAGE_SIZE, 100),
            ("GOVAI_WRITEBACK_MAX_PAGES", max_pages, DEFAULT_WRITEBACK_MAX_PAGES, 1000)):
        values.append(positive_int_env(name, default, maximum=maximum,
                                      env=None if value is None else {name: str(value)}))
    return values[0], values[1]


def writeback_timeout(value: float | None = None) -> float:
    """HTTP timeout shared by built-in Jira/Trello, without changing process env."""
    return positive_float_env(
        "GOVAI_WRITEBACK_TIMEOUT", DEFAULT_WRITEBACK_TIMEOUT,
        env=None if value is None else {"GOVAI_WRITEBACK_TIMEOUT": str(value)})
