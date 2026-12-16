"""Entry point: ``python -m harness.main`` / ``harness``."""

from __future__ import annotations

import argparse
import sys

import uvicorn
from pydantic import ValidationError

from harness.app import create_app
from harness.config import Settings


def cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the Forge Verified Delivery Harness front door.")
    parser.add_argument("--host", default=None, help="Bind host (default: HOST env or 0.0.0.0)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default: PORT env or 8000)")
    args = parser.parse_args(argv)

    try:
        settings = Settings()
    except ValidationError as exc:
        missing = ", ".join(".".join(str(p) for p in err["loc"]) for err in exc.errors())
        print(
            f"Configuration error: {missing or exc}. "
            "Set SIMHOURS_REGISTRATION_SECRET (or SIMHOURS_SIGNING_SECRET; see .env.example) and retry.",
            file=sys.stderr,
        )
        raise SystemExit(2)

    host = args.host or settings.host
    port = args.port or settings.port
    app = create_app(settings)
    uvicorn.run(app, host=host, port=port, log_config=None, access_log=False)


if __name__ == "__main__":
    cli()
