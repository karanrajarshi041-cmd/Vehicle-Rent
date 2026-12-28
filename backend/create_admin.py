"""Create an administrator without exposing a public privileged-registration endpoint.

Works on whichever database backend is configured (SQL by default,
``DATABASE_PROVIDER=firebase`` for Cloud Firestore).
"""
from getpass import getpass
from pathlib import Path
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash
import re

ROOT = Path(__file__).resolve().parent.parent
from .db import create_store_from_env, local_now


def main():
    load_dotenv(ROOT / '.env')
    name = input('Administrator name: ').strip()
    email = input('Administrator email: ').strip().lower()
    password = getpass('Password (at least 8 characters): ')
    confirm = getpass('Confirm password: ')
    if len(name) < 2 or len(name) > 100 or len(email) > 254 or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
        raise SystemExit('Enter a valid name and email.')
    if len(password) < 8 or len(password) > 128 or password != confirm:
        raise SystemExit('Passwords must match and be 8–128 characters long.')
    store, _engine, _Session = create_store_from_env()
    tx = store.begin()
    try:
        if tx.get_user_by_email(email):
            raise SystemExit('An account with that email already exists.')
        tx.create_user(name=name, email=email, password_hash=generate_password_hash(password),
                       role='admin', active=True, created_at=local_now())
        tx.commit()
    finally:
        tx.close()
    print('Administrator created. You may now log in.')


if __name__ == '__main__':
    main()
