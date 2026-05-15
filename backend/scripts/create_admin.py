"""Create the first admin user for a fresh Loan Manager database."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from sqlalchemy import select

from app.core.security import hash_password
from app.db.session import SessionLocal
from app.models.user import User


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Create an active admin user. Passwords should normally be provided "
            "through ADMIN_PASSWORD or an interactive prompt."
        )
    )
    parser.add_argument(
        "--email",
        default=os.getenv("ADMIN_EMAIL"),
        help="Admin email address. Defaults to ADMIN_EMAIL.",
    )
    parser.add_argument(
        "--full-name",
        default=os.getenv("ADMIN_FULL_NAME", "System Admin"),
        help="Admin display name. Defaults to ADMIN_FULL_NAME or 'System Admin'.",
    )
    return parser.parse_args()


def read_password() -> str:
    password = os.getenv("ADMIN_PASSWORD")
    if password:
        return password

    if sys.stdin.isatty():
        first = getpass.getpass("Admin password: ")
        second = getpass.getpass("Confirm admin password: ")
        if first != second:
            raise SystemExit("Passwords do not match.")
        return first

    raise SystemExit(
        "ADMIN_PASSWORD is required when create_admin.py is run non-interactively."
    )


def main() -> int:
    args = parse_args()
    email = (args.email or "").strip().lower()
    full_name = (args.full_name or "").strip()
    password = read_password()

    if not email:
        raise SystemExit("--email or ADMIN_EMAIL is required.")
    if not full_name:
        raise SystemExit("--full-name or ADMIN_FULL_NAME must not be empty.")
    if len(password) < 8:
        raise SystemExit("Admin password must be at least 8 characters.")

    db = SessionLocal()
    try:
        existing_user = db.scalar(select(User).where(User.email == email))
        if existing_user is not None:
            if existing_user.role == "admin" and existing_user.is_active:
                print(f"Admin user already exists: {email}")
                return 0
            raise SystemExit(
                f"User already exists but is not an active admin: {email}"
            )

        user = User(
            full_name=full_name,
            email=email,
            password_hash=hash_password(password),
            role="admin",
            is_active=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        print(f"Created admin user {email} with id {user.id}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
