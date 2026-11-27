"""Serve Dev-Cockpit with one WSGI process and shared background syncs."""

import logging
import os
import sys

from waitress import serve

from .accounts import AccountError, github_preflight
from .config import load_config, remove_legacy_credentials
from .web import create_app


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        host = os.getenv("HOST", "127.0.0.1")
        port = int(os.getenv("PORT", "7777"))
        if not 1 <= port <= 65535:
            raise ValueError("PORT must be between 1 and 65535")
        github_preflight()
        load_config()
        remove_legacy_credentials()
        app = create_app()
    except (ValueError, FileNotFoundError, AccountError, OSError) as exc:
        sys.exit(f"Cannot start Dev-Cockpit: {exc}")
    # Multiple processes would duplicate sync schedulers and their in-memory locks.
    serve(app, host=host, port=port, threads=4)


if __name__ == '__main__':
    main()
