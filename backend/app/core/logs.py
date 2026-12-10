"""Logging for the whole app: one place sets the format and level.

Every module does:   log = logging.getLogger(__name__)   and then log.info("..."), log.warning("...") etc.
A line looks like:
    2026-12-10 14:03:11 INFO  [req 3f9a1c2e] app.services.service: approved proposal=ab12cd34 user=1 dashboard=4

The [req ...] part is the same for every line written while handling one web request, so all lines of one
click can be found together (the browser also gets it back in the X-Request-ID header).

Never log passwords, tokens, API keys, secrets or the text users type in the chat.
LOG_LEVEL in .env chooses how much is written: DEBUG, INFO (default), WARNING or ERROR.
"""

import contextvars
import logging
import os

request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

FORMAT = "%(asctime)s %(levelname)-5s [req %(request_id)s] %(name)s: %(message)s"


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id.get()
        return True


def setup_logging(level: str | None = None) -> None:
    """Send the app's log lines to the console (where uvicorn prints too). Safe to call more than once."""
    level = (level or os.environ.get("LOG_LEVEL") or "INFO").upper()
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(FORMAT, datefmt="%Y-%m-%d %H:%M:%S"))
    handler.addFilter(_RequestIdFilter())
    app_log = logging.getLogger("app")
    app_log.handlers = [handler]
    app_log.setLevel(level)
    app_log.propagate = False
