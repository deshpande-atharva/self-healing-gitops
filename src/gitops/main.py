"""Entry point: run the control plane + reconciler together.

Usage:
    python -m gitops.main            # control plane on :8080, reconciler loop in background
    GITOPS_DRY_RUN=1 python -m gitops.main   # dry-run (fake cluster), the default
"""

from __future__ import annotations

import logging
import threading

import uvicorn

from .config import Settings
from .control_plane import create_app
from .reconciler import build_reconciler
from .state import State

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main() -> None:
    settings = Settings.from_env()
    state = State()
    reconciler = build_reconciler(settings, state)
    thread = threading.Thread(target=reconciler.run_forever, daemon=True)
    thread.start()
    app = create_app(settings, reconciler)
    uvicorn.run(app, host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
