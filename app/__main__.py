"""Run the controller with ``python -m app``."""

from __future__ import annotations

import logging

import uvicorn

from app.config import ConfigError, load_config
from app.main import create_app


class AccessLogRedactor(logging.Filter):
    """Strip query strings from uvicorn access log lines.

    uvicorn logs ``'%s - "%s %s HTTP/%s" %d'`` where the third argument is the
    request path *with* its query string, so anything passed in a URL (e.g.
    ``/ws?token=...``) would be written to the log verbatim. Redact it here as
    defense in depth; nothing sensitive should ever be in a query string anyway.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args and len(record.args) >= 3:
            path = record.args[2]
            if isinstance(path, str) and "?" in path:
                record.args = (*record.args[:2], path.split("?", 1)[0], *record.args[3:])
        return True


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.addFilter(AccessLogRedactor())
    try:
        config = load_config()
    except ConfigError as exc:
        raise SystemExit(f"configuration error: {exc}") from exc

    app = create_app(config)
    uvicorn.run(
        app,
        host=config.server.host,
        port=config.server.port,
        log_level="info",
        timeout_graceful_shutdown=config.server.shutdown_timeout,
    )


if __name__ == "__main__":
    main()
