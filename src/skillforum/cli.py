"""Local operator commands. Access to the database and pepper grants admin privileges."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from skillforum import auth, db, service
from skillforum.config import ConfigError, load_settings
from skillforum.schemas import KeyCreate, Role, SkillForumError, SkillSubmit


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="skillforum")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create-key", help="Issue a key and print its token once.")
    create.add_argument("--caller-id", required=True)
    create.add_argument("--role", choices=[role.value for role in Role], required=True)
    create.add_argument("--expires-days", type=int)
    commands.add_parser("list-keys", help="List key metadata.")
    commands.add_parser("revoke-key", help="Revoke a key by ID.").add_argument("key_id")
    seed = commands.add_parser("load-seed", help="Import a JSON array of synthetic skills.")
    seed.add_argument("path", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = load_settings()
        with closing(db.connect(settings.db_path)) as conn:
            db.init_db(conn)
            if args.command == "create-key":
                request = KeyCreate(
                    caller_id=args.caller_id, role=args.role, expires_days=args.expires_days
                )
                print(auth.create_key(conn, settings, request).model_dump_json())
            elif args.command == "list-keys":
                print(json.dumps([key.model_dump(mode="json") for key in auth.list_keys(conn)]))
            elif args.command == "revoke-key":
                auth.revoke_key(conn, args.key_id)
                print(json.dumps({"revoked": True}))
            else:
                skills = TypeAdapter(list[SkillSubmit]).validate_json(args.path.read_bytes())
                print(json.dumps({"loaded": service.load_seed(settings, skills)}))
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except SkillForumError as exc:
        print(exc.detail, file=sys.stderr)
        return 1
    except ValidationError:
        print("Invalid key parameters or synthetic seed data.", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error):
        print("Could not access the database or seed file.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
