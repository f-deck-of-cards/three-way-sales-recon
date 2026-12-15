"""Command line: `uv run recon <command>`."""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import sys

from recon.config import ROOT, SOURCES, get_paths, load_dotenv


def _session():
    from recon.db import init_db, make_engine, make_session_factory

    engine = make_engine()
    init_db(engine)
    return make_session_factory(engine)()


def cmd_seed(args) -> int:
    """Create the database, the two demo users and .env (if missing)."""
    env = ROOT / ".env"
    if not env.exists():
        text = (ROOT / ".env.example").read_text(encoding="utf-8")
        text = text.replace("RECON_SECRET_KEY=change-me", f"RECON_SECRET_KEY={secrets.token_hex(32)}")
        env.write_text(text, encoding="utf-8")
        print("Created .env with a random RECON_SECRET_KEY")
    load_dotenv()
    from recon.auth import hash_password
    from recon.models import User

    session = _session()
    users = [
        ("finance@recon.local", "Fran Finance", "finance", os.environ.get("RECON_FINANCE_PASSWORD", "finance-demo-2026")),
        ("support@recon.local", "Sam Support", "support", os.environ.get("RECON_SUPPORT_PASSWORD", "support-demo-2026")),
    ]
    for email, name, role, password in users:
        digest, salt = hash_password(password)
        user = session.query(User).filter_by(email=email).one_or_none()
        if user is None:
            session.add(User(email=email, name=name, role=role, password_hash=digest, salt=salt))
            print(f"Created {role} user {email}")
        else:
            user.password_hash, user.salt, user.role = digest, salt, role
            print(f"Reset password for {email}")
    session.commit()
    return 0


def cmd_import(args) -> int:
    from recon.importer import run_drop_folder

    session = _session()
    results = run_drop_folder(session, get_paths(), user=args.user)
    if not results:
        print("Inbox is empty.")
    failed = 0
    for res in results:
        print(res.summary_line())
        failed += res.status == "failed"
    return 1 if failed else 0


def cmd_reconcile(args) -> int:
    from recon.service import reconcile_all

    session = _session()
    n = reconcile_all(session)
    session.commit()
    print(f"Reconciled {n} orders.")
    return 0


def cmd_load_samples(args) -> int:
    """Copy the generated sample files into the inbox."""
    paths = get_paths()
    count = 0
    for source in SOURCES:
        src_dir = ROOT / "samples" / "data" / source
        for f in sorted(src_dir.glob("*.csv")):
            shutil.copy2(f, paths.inbox / source / f.name)
            count += 1
    print(f"Copied {count} sample files into inbox/. Next: uv run recon import")
    return 0


def cmd_serve(args) -> int:
    import uvicorn

    uvicorn.run("recon.web.app:app", host=args.host, port=args.port, reload=False)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="recon", description="Three-way sales reconciliation")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("seed", help="create database, demo users and .env").set_defaults(func=cmd_seed)
    p = sub.add_parser("import", help="import every file in inbox/<source>/")
    p.add_argument("--user", default="drop-folder")
    p.set_defaults(func=cmd_import)
    sub.add_parser("reconcile", help="re-run reconciliation for all orders").set_defaults(func=cmd_reconcile)
    sub.add_parser("load-samples", help="copy samples/data into inbox/").set_defaults(func=cmd_load_samples)
    p = sub.add_parser("serve", help="start the web app")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.set_defaults(func=cmd_serve)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
