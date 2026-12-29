"""Command line entry point."""

from __future__ import annotations

import argparse
import asyncio
import logging
import secrets
import signal
import sys

from cryptography.fernet import Fernet
from pydantic import ValidationError

from hookline.api import hash_key
from hookline.db import make_pool, migrate
from hookline.settings import Settings
from hookline.worker import Worker


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser("hookline", description="Sends webhooks that arrive.")
    commands = parser.add_subparsers(required=True, dest="command", metavar="command")
    commands.add_parser("new-key", help="print a new encryption key")
    commands.add_parser("migrate", help="create or update the database tables")
    commands.add_parser("worker", help="send deliveries until stopped")
    api = commands.add_parser("api", help="serve the HTTP API")
    api.add_argument("--host", default="127.0.0.1")
    api.add_argument("--port", type=int, default=8000)
    tenant = commands.add_parser("add-tenant", help="add a customer and print their API key")
    tenant.add_argument("name")
    prune = commands.add_parser("prune", help="delete events whose deliveries finished long ago")
    prune.add_argument("--days", type=int, default=30)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    if args.command == "new-key":
        print(Fernet.generate_key().decode())
        return 0
    try:
        settings = Settings()  # type: ignore[call-arg]  # filled from the environment
    except ValidationError as error:
        # Print names and reasons only. The default message repeats the value, which may be a password.
        for e in error.errors():
            print(f"HOOKLINE_{str(e['loc'][0]).upper()}: {e['msg']}", file=sys.stderr)
        return 2
    if args.command == "api":
        import uvicorn

        uvicorn.run("hookline.api:create_app", factory=True, host=args.host, port=args.port)
        return 0
    asyncio.run(_run(args, settings))
    return 0


async def _run(args: argparse.Namespace, settings: Settings) -> None:
    async with make_pool(settings) as pool:
        if args.command == "migrate":
            print("\n".join(await migrate(pool)) or "Nothing to do")
        elif args.command == "add-tenant":
            key = "hk_" + secrets.token_urlsafe(32)
            async with pool.connection() as conn:
                await conn.execute("INSERT INTO tenants (name, key_hash) VALUES (%s, %s)", [args.name, hash_key(key)])
            print(key)
        elif args.command == "prune":
            async with pool.connection() as conn:
                gone = await conn.execute(
                    """DELETE FROM events e
                       WHERE created_at < now() - make_interval(days => %s) AND NOT EXISTS (
                           SELECT FROM deliveries d
                           WHERE d.event_id = e.id AND d.state IN ('waiting', 'sending'))""",
                    [args.days],
                )
            print(f"Deleted {gone.rowcount} events")
        elif args.command == "worker":
            worker = Worker(settings, pool)
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, worker.stop)
            await worker.run()


if __name__ == "__main__":
    sys.exit(main())
