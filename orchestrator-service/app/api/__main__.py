"""
app/api/__main__.py  –  python -m app.api
─────────────────────────────────────────
Starts the API with as many HTTP processes as the settings say (app/api/options.py): VARTRACK_API_PROCESSES, then
config.cue's api.processes, then 1. The gRPC server and the admin port run in the first process only (app/api/leader.py).

    python -m app.api

With one process this is `python main.py` without the reload; for more it is uvicorn's own supervisor, which also starts
a process again when one stops.
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Mapping

logger = logging.getLogger(__name__)


def main(env: Mapping[str, str] | None = None) -> int:
    import uvicorn

    from app.api import leader, options
    from app.config import settings
    from app.tls import uvicorn_tls_options

    environment: Mapping[str, str] = os.environ if env is None else env
    try:
        chosen = options.resolve(environment, settings.API)
    except options.ApiOptionError as exc:
        print(f"api: {exc}", file=sys.stderr)
        return 2
    processes = chosen.processes.value
    print(chosen.describe(), flush=True)
    if processes > 1:
        os.environ[leader.LOCK_ENV] = leader.lock_path(settings.PORT)
    uvicorn.run(
        "main:app",
        host=settings.HOST,
        port=settings.PORT,
        workers=processes,
        log_level="debug" if settings.DEBUG else "info",
        **uvicorn_tls_options(),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
