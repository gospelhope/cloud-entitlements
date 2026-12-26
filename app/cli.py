"""Local operator commands; no HTTP endpoints for provisioning or plan changes."""
import argparse
import os
import re
import sqlite3

from app.entitlements import Entitlements, PLANS, UnknownTenant


def tenant_id(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", value):
        raise argparse.ArgumentTypeError("use 1-63 lowercase letters, digits and hyphens")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.getenv("ENTITLEMENTS_DB", "entitlements.db"))
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("create", "set-plan"):
        sub = commands.add_parser(command)
        sub.add_argument("tenant", type=tenant_id)
        sub.add_argument("plan", choices=PLANS)
    args = parser.parse_args()
    store = Entitlements(args.db)
    try:
        if args.command == "create":
            key = store.create_tenant(args.tenant, args.plan)
            print("Save this API key securely; it is printed only once:")
            print(key)
        else:
            store.set_plan(args.tenant, args.plan)
            print(f"{args.tenant}: {args.plan}")
    except (sqlite3.IntegrityError, UnknownTenant):
        parser.exit(1, "tenant already exists or was not found\n")


if __name__ == "__main__":
    main()
