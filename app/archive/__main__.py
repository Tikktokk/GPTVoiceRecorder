"""Entry point: python -m app.archive  (the gateway container)."""

from __future__ import annotations

import logging
import os

from aiohttp import web

from app.archive.web import GatewaySettings, build_app


def main() -> None:
    logging.basicConfig(level=os.environ.get("VOICEREC_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    gs = GatewaySettings.from_env()
    host, _, port = os.environ.get("VOICEREC_GATEWAY_LISTEN", "0.0.0.0:8080").rpartition(":")
    web.run_app(build_app(gs), host=host or "0.0.0.0", port=int(port), access_log=None,
                handle_signals=True, shutdown_timeout=10)


if __name__ == "__main__":
    main()
