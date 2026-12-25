"""Command line: `sav-mcp serve`, `sav-mcp db upgrade|seed`, `sav-mcp tokens create`.

Everything here logs to stderr: in stdio mode, stdout belongs to the protocol.
"""

import argparse
import logging
import sys
from datetime import date
from importlib.resources import files

from sav_mcp.config import get_settings


def configure_logging(level: str) -> None:
    logging.basicConfig(
        stream=sys.stderr,
        level=level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )
    logging.getLogger("sqlalchemy").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def db_upgrade(revision: str = "head") -> None:
    from alembic import command
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", str(files("sav_mcp.db") / "migrations"))
    command.upgrade(config, revision)


def db_init(anchor: date | None) -> None:
    """Idempotent start-up for containers: never reseeds a database that already has data."""
    from sqlalchemy import text

    from sav_mcp.db.seed import DEFAULT_ANCHOR, seed
    from sav_mcp.db.session import get_sync_engine

    db_upgrade()
    engine = get_sync_engine()
    with engine.connect() as conn:
        has_data = conn.execute(text("SELECT EXISTS (SELECT 1 FROM orders)")).scalar()
    engine.dispose()
    log = logging.getLogger("sav_mcp")
    if has_data:
        log.info("Database already has data; not seeding.")
        return
    log.info("Empty database: seeding (anchor %s).", anchor or DEFAULT_ANCHOR)
    log.info("Seeded: %s", seed(anchor=anchor or DEFAULT_ANCHOR))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="sav-mcp", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="Run the MCP server")
    serve.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    serve.add_argument("--host", default=None, help="HTTP bind address (default 127.0.0.1)")
    serve.add_argument("--port", type=int, default=None)

    db = sub.add_parser("db", help="Database tasks")
    db_sub = db.add_subparsers(dest="db_command", required=True)
    db_sub.add_parser("upgrade", help="Apply migrations")
    db_sub.add_parser("init", help="Apply migrations, then seed if the database has no orders")
    seed = db_sub.add_parser("seed", help="Replace all data with the synthetic dataset")
    seed.add_argument(
        "--anchor",
        type=date.fromisoformat,
        default=None,
        help="The dataset's 'today' (default: SAV_TODAY or 2026-12-15)",
    )
    seed.add_argument("--customers", type=int, default=5000)
    seed.add_argument("--orders", type=int, default=50000)
    seed.add_argument("--seed", type=int, default=42)

    tokens = sub.add_parser("tokens", help="Bearer tokens for HTTP mode")
    tokens_sub = tokens.add_subparsers(dest="tokens_command", required=True)
    create = tokens_sub.add_parser(
        "create", help="Create a token; it is shown once, only its hash is kept"
    )
    create.add_argument("--subject", required=True, help="Who uses the token, e.g. support-bot")
    create.add_argument("--role", choices=["viewer", "agent", "admin"], required=True)

    args = parser.parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)

    if args.command == "serve":
        from sav_mcp.server import run

        run(args.transport, host=args.host, port=args.port)
    elif args.command == "db" and args.db_command == "upgrade":
        db_upgrade()
    elif args.command == "db" and args.db_command == "init":
        db_init(settings.today)
    elif args.command == "db" and args.db_command == "seed":
        from sav_mcp.db.seed import DEFAULT_ANCHOR
        from sav_mcp.db.seed import seed as run_seed

        anchor = args.anchor or settings.today or DEFAULT_ANCHOR
        counts = run_seed(
            anchor=anchor, customers=args.customers, orders=args.orders, random_seed=args.seed
        )
        logging.getLogger("sav_mcp").info("Seeded (anchor %s): %s", anchor, counts)
    elif args.command == "tokens":
        from sav_mcp.auth import create_token

        token = create_token(settings.tokens_file, args.subject, args.role)
        # The one place a secret is printed, on purpose: the person asked for a new token.
        print(token)
        print(
            f"Saved the hash for {args.subject} ({args.role}) in {settings.tokens_file}",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
