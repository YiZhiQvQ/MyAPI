"""Local / deployment host entry point: single-process uvicorn (low memory)."""

from __future__ import annotations

import argparse
import logging
import os
import sys

import uvicorn

from myapi.app import ProductionDemoError, create_app, production_demo_guard
from myapi.config import load_settings


def main() -> None:
    parser = argparse.ArgumentParser(description="Run MyAPI")
    parser.add_argument("--host", default=None, help="bind host (default from MYAPI_HOST)")
    parser.add_argument("--port", type=int, default=None, help="bind port (default from MYAPI_PORT)")
    parser.add_argument("--log-level", default=os.environ.get("MYAPI_LOG_LEVEL", "info"))
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = load_settings()
    # Production data-isolation pre-flight: refuse to boot uvicorn on a demo DB
    # with a clean message instead of a lifespan traceback.  The lifespan guard
    # in myapi.app still protects `uvicorn myapi.app:app` (Docker CMD) too.
    try:
        production_demo_guard(settings)
    except ProductionDemoError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2)
    host = args.host or settings.host
    port = args.port or settings.port
    app = create_app(settings)
    uvicorn.run(
        app,
        host=host,
        port=port,
        workers=1,
        log_level=str(args.log_level).lower(),
        access_log=True,
        server_header=False,
        date_header=False,
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
