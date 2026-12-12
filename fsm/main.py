"""Server entry point: ``fsm-server`` (or ``python -m fsm``).

    fsm-server --config fsm.toml
    fsm-server --machines machines --store sqlite --database fsm.db --port 8000
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Sequence
from dataclasses import replace

from .config import Config, build_runtime


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="fsm-server", description="Run the FSM server.")
    parser.add_argument("--config", help="TOML config file (see docs/configuration.md)")
    parser.add_argument("--machines", action="append", help="machines directory; repeat for several")
    parser.add_argument("--store", choices=["memory", "sqlite"], help="event store adapter")
    parser.add_argument("--database", help="SQLite file, with --store sqlite")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--log-level", default="info", choices=["debug", "info", "warning", "error"])
    parser.add_argument("--log-format", default="text", choices=["text", "json"])
    return parser.parse_args(argv)


def load_config(args: argparse.Namespace) -> Config:
    config = Config.from_toml(args.config) if args.config else Config()
    if args.machines:
        config = replace(config, machines=tuple(args.machines))
    if args.store:
        config = replace(config, store=args.store)
    if args.database:
        config = replace(config, database=args.database)
    return config


def main(argv: Sequence[str] | None = None) -> None:
    import uvicorn

    from .api.http import create_app
    from .observability import configure_logging, configure_tracing, enable_observability

    args = parse_args(argv)
    configure_logging(args.log_level, json_format=args.log_format == "json")
    config = load_config(args)
    runtime = build_runtime(config)
    if config.observability.metrics:
        enable_observability(runtime)
    configure_tracing(config.observability.tracing)
    logging.getLogger("fsm").info("starting on http://%s:%d", args.host, args.port)
    uvicorn.run(create_app(runtime), host=args.host, port=args.port, log_level=args.log_level)


if __name__ == "__main__":
    main()
