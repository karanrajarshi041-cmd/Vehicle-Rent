"""Copy an existing Roam database (SQLite/MySQL) into Cloud Firestore.

Usage::

    # Firebase credentials / project in .env (see .env.example), source is the
    # DATABASE_URL already configured (SQLite file by default):
    python -m backend.migrate_to_firebase [--dry-run] [--no-sessions]

Record ids change in the move (SQL integers become Firestore document ids),
so every foreign key is remapped through an old-id -> new-id table built as
records are copied, in dependency order.  One-to-one collections that are
keyed by their parent's id on Firestore (customers, vehicle returns,
reviews) keep working because the remapped parent id becomes the document
id.  Auth sessions are copied too (pass ``--no-sessions`` to skip them and
force everyone to log in again); note their token hashes remain valid only
with the same Flask ``SECRET_KEY`` cookie signing setup.

The target must be an empty Firestore database for a clean copy -- run the
command against a fresh project/database, or ``--reset-target`` to delete
the target collections first (destructive).
"""
import argparse
import os
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

# Copy order + foreign-key fields remapped through the id table.
COPY_ORDER = [
    ('vehicle_categories', {}),
    ('branches', {}),
    ('users', {}),
    ('auth_sessions', {'user_id': 'users'}),
    ('customers', {'user_id': 'users', 'kyc_reviewed_by': 'users'}),
    ('vehicles', {'category_id': 'vehicle_categories', 'branch_id': 'branches'}),
    ('bookings', {'user_id': 'users', 'vehicle_id': 'vehicles'}),
    ('payments', {'booking_id': 'bookings'}),
    ('vehicle_returns', {'booking_id': 'bookings'}),
    ('maintenance', {'vehicle_id': 'vehicles'}),
    ('reviews', {'booking_id': 'bookings', 'user_id': 'users', 'vehicle_id': 'vehicles'}),
    ('notifications', {'user_id': 'users'}),
    ('contact_messages', {}),
]


def record_fields(collection, record, field_names):
    """Field dict for a record, honouring auth_sessions' token-hash key."""
    fields = {name: getattr(record, name, None) for name in field_names}
    if collection == 'auth_sessions':
        fields['token_hash'] = getattr(record, 'token_hash', record.id)
    return fields


def migrate(source_tx, target_tx, dry_run=False, include_sessions=True):
    """Copy every collection from source_tx to target_tx. Returns per-collection counts."""
    from .store import COLLECTION_FIELDS
    id_map = {name: {} for name, _ in COPY_ORDER}
    counts = {}
    for collection, references in COPY_ORDER:
        if collection == 'auth_sessions' and not include_sessions:
            counts[collection] = 0
            continue
        records = source_tx.sorted_by_id(source_tx.all(collection))
        counts[collection] = len(records)
        if dry_run:
            for record in records:
                id_map[collection][str(record.id)] = str(record.id)
            continue
        fields_for_collection = COLLECTION_FIELDS[collection]
        if collection == 'auth_sessions':
            fields_for_collection = tuple(fields_for_collection) + ('token_hash',)
        for record in records:
            fields = record_fields(collection, record, fields_for_collection)
            missing = False
            for field, target_collection in references.items():
                value = fields.get(field)
                if value is None:
                    continue
                mapped = id_map[target_collection].get(str(value))
                if mapped is None:
                    missing = True
                    break
                fields[field] = mapped
            if missing:
                counts[collection] -= 1
                continue
            created = target_tx.create(collection, **fields)
            if collection != 'auth_sessions':
                id_map[collection][str(record.id)] = str(created.id)
            else:
                id_map[collection][str(record.id)] = str(created.id)
    return counts


def main():
    load_dotenv(ROOT / '.env')
    parser = argparse.ArgumentParser(description='Copy the configured SQL database into Cloud Firestore.')
    parser.add_argument('--dry-run', action='store_true', help='Count records in the source; write nothing')
    parser.add_argument('--no-sessions', action='store_true', help='Skip auth_sessions (users must log in again)')
    parser.add_argument('--reset-target', action='store_true', help='Delete all Roam collections in Firestore first')
    parser.add_argument('--project', default='', help='Firebase project id (default: FIREBASE_PROJECT_ID)')
    args = parser.parse_args()

    from .db import create_database, default_database_url
    from .store import SqlTx

    source_url = os.environ.get('DATABASE_URL', default_database_url())
    if source_url.startswith(('firestore://', 'firebase://')):
        raise SystemExit('DATABASE_URL already points at Firestore; set it to the SQL source (or unset it for SQLite).')
    _engine, Session = create_database(source_url)
    source = SqlTx(Session())

    target = None
    try:
        if args.dry_run:
            # Counting the source needs no Firebase credentials.
            counts = migrate(source, None, dry_run=True, include_sessions=not args.no_sessions)
        else:
            from .firebase_db import get_firestore_client
            from .store import FirestoreStore
            client = get_firestore_client(project_id=args.project or None)
            target_store = FirestoreStore(client)
            if args.reset_target:
                print('Resetting target Firestore collections...')
                target_store.reset()
            target = target_store.begin()
            counts = migrate(source, target, dry_run=False, include_sessions=not args.no_sessions)
            target.commit()
    finally:
        if target is not None:
            target.close()
        source.close()

    for collection, _references in COPY_ORDER:
        print(f"{collection}: {counts[collection]} record(s){' (dry-run)' if args.dry_run else ''}")
    if not args.dry_run:
        print('Migration complete. Point the app at Firebase with DATABASE_PROVIDER=firebase (see .env.example).')


if __name__ == '__main__':
    main()
