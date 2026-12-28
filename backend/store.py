"""Storage layer for Roam: one interface over SQLAlchemy (SQLite/MySQL) and
Cloud Firestore (Firebase).

Handlers in ``backend/app.py`` talk to a *transaction* object (``Tx``) obtained
from a store instead of a SQLAlchemy session.  That keeps every route, status
code and JSON shape identical while the underlying database can be either:

* ``SqlStore``     -- the original relational backend (SQLite demo / MySQL).
* ``FirestoreStore`` -- Cloud Firestore through the Firebase Admin SDK
  (``backend/firebase_db.py``).  The Flask server is the only client; it uses
  the Admin SDK, which bypasses Firestore security rules, so the shipped
  ``firestore.rules`` can safely deny all direct client access.

Records are plain objects with attribute access (``user.name``,
``vehicle.daily_rate`` ...).  On the SQL backend they are the SQLAlchemy
model instances from ``backend/models.py``; on Firestore they are lightweight
:class:`Record` objects materialised from documents.  Money stays ``Decimal``,
timestamps stay naive ``datetime`` and the licence expiry stays a ``date`` on
both backends -- the Firestore store converts to/from storage types
(ISO-8601 strings for dates, floats for money) at the boundary.

Transactions: handlers mutate records and call ``tx.save(record)`` (a no-op
book-keeping call on SQL, where the session dirty-tracks, and an explicit
"treat as dirty" marker on Firestore).  ``tx.commit()`` persists a SQL
session transaction, or flushes buffered Firestore writes as atomic batches.
Booking creation additionally goes through ``create_booking_atomic`` which is
genuinely transactional on both backends (row lock on SQL, a Firestore
transaction on Firebase) so two customers cannot reserve the same vehicle for
overlapping dates.
"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import select

from .models import (AuthSession, Booking, Branch, ContactMessage, Customer,
                     Maintenance, Notification, Payment, Review, User, Vehicle,
                     VehicleCategory, VehicleReturn)

ACTIVE_BOOKING = ('Pending', 'Confirmed', 'Active')

# Collection (Firestore) / table (SQL) name -> SQLAlchemy model.
COLLECTIONS = {
    'users': User,
    'auth_sessions': AuthSession,
    'customers': Customer,
    'vehicle_categories': VehicleCategory,
    'branches': Branch,
    'vehicles': Vehicle,
    'bookings': Booking,
    'payments': Payment,
    'vehicle_returns': VehicleReturn,
    'maintenance': Maintenance,
    'reviews': Review,
    'notifications': Notification,
    'contact_messages': ContactMessage,
}
MODEL_TO_COLLECTION = {model: name for name, model in COLLECTIONS.items()}

# Column order per collection, used by the Firebase migration script.
COLLECTION_FIELDS = {
    'users': ('name', 'email', 'password_hash', 'role', 'active', 'created_at'),
    'auth_sessions': ('user_id', 'expires_at'),
    'customers': ('user_id', 'phone', 'license_number', 'license_expiry', 'kyc_status',
                  'license_document', 'kyc_rejection_reason', 'kyc_submitted_at',
                  'kyc_reviewed_at', 'kyc_reviewed_by', 'kyc_reminder_sent_at'),
    'vehicle_categories': ('name', 'slug'),
    'branches': ('name', 'city', 'address'),
    'vehicles': ('category_id', 'branch_id', 'brand', 'model', 'registration', 'year',
                 'fuel_type', 'transmission', 'seats', 'daily_rate', 'driver_available',
                 'driver_daily_rate', 'status', 'image_url', 'description', 'featured',
                 'is_deleted', 'created_at'),
    'bookings': ('user_id', 'vehicle_id', 'pickup_at', 'return_at', 'pickup_location',
                 'return_location', 'days', 'daily_rate', 'with_driver', 'driver_daily_rate',
                 'driver_amount', 'rental_amount', 'service_fee', 'tax', 'late_fee',
                 'extra_charge', 'total', 'status', 'hold_expires_at', 'created_at'),
    'payments': ('booking_id', 'amount', 'method', 'status', 'provider', 'reference',
                 'gateway_order_id', 'gateway_payment_id', 'refund_reference', 'paid_at',
                 'created_at'),
    'vehicle_returns': ('booking_id', 'actual_return_at', 'vehicle_condition', 'late_fee',
                        'additional_charges', 'notes'),
    'maintenance': ('vehicle_id', 'description', 'starts_at', 'ends_at', 'cost', 'status',
                    'completed_at'),
    'reviews': ('booking_id', 'user_id', 'vehicle_id', 'rating', 'comment', 'created_at'),
    'notifications': ('user_id', 'title', 'message', 'is_read', 'created_at'),
    'contact_messages': ('name', 'email', 'subject', 'message', 'created_at'),
}

# Field types that need conversion at the Firestore boundary.  Datetimes are
# stored as ISO-8601 strings holding the naive local wall time the app has
# always used, dates as ``YYYY-MM-DD`` and money as a JSON number.
DATETIME_FIELDS = {
    'users': {'created_at'},
    'auth_sessions': {'expires_at'},
    'customers': {'kyc_submitted_at', 'kyc_reviewed_at', 'kyc_reminder_sent_at'},
    'vehicles': {'created_at'},
    'bookings': {'pickup_at', 'return_at', 'hold_expires_at', 'created_at'},
    'payments': {'paid_at', 'created_at'},
    'vehicle_returns': {'actual_return_at'},
    'maintenance': {'starts_at', 'ends_at', 'completed_at'},
    'reviews': {'created_at'},
    'notifications': {'created_at'},
    'contact_messages': {'created_at'},
}
DATE_FIELDS = {'customers': {'license_expiry'}}
DECIMAL_FIELDS = {
    'vehicles': {'daily_rate', 'driver_daily_rate'},
    'bookings': {'daily_rate', 'driver_daily_rate', 'driver_amount', 'rental_amount',
                 'service_fee', 'tax', 'late_fee', 'extra_charge', 'total'},
    'payments': {'amount'},
    'vehicle_returns': {'late_fee', 'additional_charges'},
    'maintenance': {'cost'},
}

# Defaults applied on create so Firestore documents always carry every field
# (older documents that predate a field also read back as None -- see Record).
FIELD_DEFAULTS = {
    'users': {'role': 'customer', 'active': True},
    'customers': {'phone': '', 'license_number': '', 'license_expiry': None,
                  'kyc_status': 'Not submitted', 'license_document': None,
                  'kyc_rejection_reason': '', 'kyc_submitted_at': None,
                  'kyc_reviewed_at': None, 'kyc_reviewed_by': None,
                  'kyc_reminder_sent_at': None},
    'vehicles': {'driver_available': False, 'driver_daily_rate': Decimal('0'),
                 'status': 'Available', 'description': '', 'featured': False,
                 'is_deleted': False},
    'bookings': {'with_driver': False, 'driver_daily_rate': Decimal('0'),
                 'driver_amount': Decimal('0'), 'late_fee': Decimal('0'),
                 'extra_charge': Decimal('0'), 'status': 'Pending',
                 'hold_expires_at': None},
    'payments': {'method': '', 'status': 'Pending', 'provider': '', 'reference': '',
                 'gateway_order_id': None, 'gateway_payment_id': None,
                 'refund_reference': None, 'paid_at': None},
    'vehicle_returns': {'notes': ''},
    'maintenance': {'ends_at': None, 'cost': Decimal('0'), 'status': 'Scheduled',
                    'completed_at': None},
    'notifications': {'is_read': False},
}

# Unique fields enforced in Python on both backends (the SQL tables also carry
# database constraints).  Mode: 'exact' or 'casefold' (vehicle registrations).
UNIQUE_FIELDS = {
    'users': (('email', 'exact'),),
    'customers': (('user_id', 'exact'),),
    'vehicle_categories': (('name', 'exact'), ('slug', 'exact')),
    'vehicles': (('registration', 'casefold'),),
    'payments': (('gateway_order_id', 'exact'), ('gateway_payment_id', 'exact'),
                 ('refund_reference', 'exact')),
    'vehicle_returns': (('booking_id', 'exact'),),
    'reviews': (('booking_id', 'exact'),),
}

# Firestore-only modelling: these collections are keyed by a natural unique
# field instead of a random document id, which makes the uniqueness durable
# even under concurrent writes.  (Sessions are keyed by token hash on both
# backends, mirroring the SQL primary key.)
DOC_ID_FIELD = {
    'auth_sessions': 'token_hash',
    'customers': 'user_id',
    'vehicle_returns': 'booking_id',
    'reviews': 'booking_id',
}

# Fields that hold another record's id (normalised per backend on the way in).
ID_FIELDS = {'user_id', 'vehicle_id', 'booking_id', 'category_id', 'branch_id',
             'kyc_reviewed_by'}


class ConflictError(Exception):
    """A uniqueness or overlap rule was violated (mapped to HTTP 409)."""


class NotFoundError(Exception):
    """The requested record does not exist (mapped to HTTP 404 by handlers)."""


class Record:
    """A Firestore document materialised as attribute-accessible fields."""

    def __init__(self, collection, record_id, fields):
        object.__setattr__(self, '_collection', collection)
        object.__setattr__(self, 'id', record_id)
        self.__dict__.update(fields)

    @property
    def collection(self):
        return self._collection

    def __getattr__(self, name):
        # Documents written before a field existed read back as None instead
        # of raising AttributeError (the Firestore analogue of the additive
        # ALTER TABLE upgrades in db.py).
        if name.startswith('_'):
            raise AttributeError(name)
        return None

    def to_dict(self):
        return {k: v for k, v in self.__dict__.items() if not k.startswith('_')}

    def __repr__(self):
        return f"<Record {self._collection}/{self.id}>"


def _to_storage(collection, fields):
    out = {}
    datetimes = DATETIME_FIELDS.get(collection, set())
    dates = DATE_FIELDS.get(collection, set())
    decimals = DECIMAL_FIELDS.get(collection, set())
    for key, value in fields.items():
        if value is None:
            out[key] = None
        elif key in datetimes and isinstance(value, datetime):
            out[key] = value.isoformat()
        elif key in dates and isinstance(value, date) and not isinstance(value, datetime):
            out[key] = value.isoformat()
        elif key in decimals and isinstance(value, Decimal):
            out[key] = float(value)
        else:
            out[key] = value
    return out


def _from_storage(collection, data):
    out = {}
    datetimes = DATETIME_FIELDS.get(collection, set())
    dates = DATE_FIELDS.get(collection, set())
    decimals = DECIMAL_FIELDS.get(collection, set())
    for key, value in (data or {}).items():
        if value is None:
            out[key] = None
        elif key in datetimes and isinstance(value, str):
            try:
                out[key] = datetime.fromisoformat(value)
            except ValueError:
                out[key] = value
        elif key in dates and isinstance(value, str):
            try:
                out[key] = date.fromisoformat(value)
            except ValueError:
                out[key] = value
        elif key in decimals and isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = Decimal(str(value))
        else:
            out[key] = value
    return out


def _id_key(value):
    """Comparable sort key for int (SQL) or str (Firestore) ids."""
    if value is None:
        return (-1, 0, '')
    if isinstance(value, int) and not isinstance(value, bool):
        return (0, value, '')
    return (1, 0, str(value))


def maintenance_blocks(item, start, end):
    """True if a maintenance record blocks [start, end) availability checks."""
    if item.status == 'In progress':
        return True
    return (item.status == 'Scheduled' and item.starts_at < end
            and (item.ends_at is None or item.ends_at > start))


class Tx:
    """Unit of work shared by both backends; subclasses supply primitives."""

    # -- primitives (implemented by SqlTx / FirestoreTx) --------------------
    def _get_raw(self, collection, record_id):
        raise NotImplementedError

    def _all_raw(self, collection):
        raise NotImplementedError

    def _create_raw(self, collection, fields):
        raise NotImplementedError

    def _delete_raw(self, record):
        raise NotImplementedError

    def _save_raw(self, record):
        pass

    def _commit(self):
        raise NotImplementedError

    def _rollback(self):
        raise NotImplementedError

    def _close(self):
        pass

    def _norm_id(self, value, collection=None):
        return value

    def begin_immediate(self):
        """SQLite write-lock hook; a no-op everywhere else."""

    # -- lifecycle -----------------------------------------------------------
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.rollback()
        self.close()
        return False

    def commit(self):
        self._commit()

    def rollback(self):
        self._rollback()

    def close(self):
        self._close()

    # -- generic record access ----------------------------------------------
    @staticmethod
    def _collection_name(collection):
        if isinstance(collection, str):
            return collection
        return MODEL_TO_COLLECTION[collection]

    def normalize_id(self, value, collection=None):
        return self._norm_id(value, collection)

    def _norm_field(self, field, value, collection=None):
        if value is not None and field in ID_FIELDS:
            return self._norm_id(value, collection)
        return value

    def get(self, collection, record_id):
        name = self._collection_name(collection)
        if record_id is None:
            return None
        return self._get_raw(name, self._norm_id(record_id, name))

    def get_for_update(self, collection, record_id):
        return self.get(collection, record_id)

    def all(self, collection):
        return list(self._all_raw(self._collection_name(collection)))

    def find(self, collection, **filters):
        name = self._collection_name(collection)
        filters = {k: self._norm_field(k, v, name) for k, v in filters.items()}
        return [r for r in self._all_raw(name)
                if all(getattr(r, k, None) == v for k, v in filters.items())]

    def find_one(self, collection, **filters):
        rows = self.find(collection, **filters)
        return rows[0] if rows else None

    def find_one_for_update(self, collection, **filters):
        row = self.find_one(collection, **filters)
        if row is None:
            return None
        return self.get_for_update(collection, row.id) or row

    def count(self, collection, **filters):
        return len(self.find(collection, **filters)) if filters else len(self.all(collection))

    def find_between(self, collection, field, start, end):
        return [r for r in self.all(collection)
                if getattr(r, field, None) is not None and start <= getattr(r, field) <= end]

    def sorted_by_id(self, records, reverse=False):
        return sorted(records, key=lambda r: _id_key(getattr(r, 'id', None)), reverse=reverse)

    def create(self, collection, **fields):
        name = self._collection_name(collection)
        for field, default in FIELD_DEFAULTS.get(name, {}).items():
            fields.setdefault(field, default)
        fields = {k: self._norm_field(k, v, name) for k, v in fields.items()}
        for field, mode in UNIQUE_FIELDS.get(name, ()):
            value = fields.get(field)
            if value is None:
                continue
            for existing in self._all_raw(name):
                other = getattr(existing, field, None)
                if other is None:
                    continue
                if mode == 'casefold':
                    clash = str(other).casefold() == str(value).casefold()
                else:
                    clash = self._norm_field(field, other, name) == value
                if clash:
                    raise ConflictError(f"A record with that {field.replace('_', ' ')} already exists.")
        return self._create_raw(name, fields)

    def save(self, record):
        if record is not None:
            self._save_raw(record)

    def delete(self, record):
        if record is not None:
            self._delete_raw(record)

    # -- users / customers / sessions ----------------------------------------
    def get_user(self, user_id):
        return self.get('users', user_id)

    def get_user_by_email(self, email):
        return self.find_one('users', email=email)

    def list_users(self):
        return self.all('users')

    def list_users_by_role(self, role):
        return self.find('users', role=role)

    def count_users(self, role=None):
        return self.count('users', role=role) if role else self.count('users')

    def create_user(self, **fields):
        return self.create('users', **fields)

    def get_customer_by_user_id(self, user_id):
        return self.find_one('customers', user_id=self._norm_id(user_id, 'customers'))

    def create_customer(self, **fields):
        return self.create('customers', **fields)

    def get_session(self, token_hash):
        return self.get('auth_sessions', token_hash)

    def create_session(self, token_hash, user_id, expires_at):
        return self.create('auth_sessions', token_hash=token_hash,
                           user_id=self._norm_id(user_id, 'auth_sessions'),
                           expires_at=expires_at)

    def delete_session_by_hash(self, token_hash):
        ticket = self.get_session(token_hash)
        if ticket:
            self.delete(ticket)

    def delete_sessions_for_user(self, user_id, except_token_hash=None):
        for ticket in self.find('auth_sessions', user_id=self._norm_id(user_id, 'auth_sessions')):
            if except_token_hash is None or getattr(ticket, 'token_hash', ticket.id) != except_token_hash:
                self.delete(ticket)

    def delete_expired_sessions(self, now):
        for ticket in self.all('auth_sessions'):
            if ticket.expires_at is not None and ticket.expires_at <= now:
                self.delete(ticket)

    # -- catalogue ------------------------------------------------------------
    def list_categories(self):
        return self.sorted_by_id(self.all('vehicle_categories'))

    def get_category(self, category_id):
        return self.get('vehicle_categories', category_id)

    def create_category(self, **fields):
        return self.create('vehicle_categories', **fields)

    def list_branches(self):
        return self.sorted_by_id(self.all('branches'))

    def get_branch(self, branch_id):
        return self.get('branches', branch_id)

    def create_branch(self, **fields):
        return self.create('branches', **fields)

    def get_vehicle(self, vehicle_id):
        return self.get('vehicles', vehicle_id)

    def list_vehicles(self):
        return self.all('vehicles')

    def create_vehicle(self, **fields):
        return self.create('vehicles', **fields)

    def vehicle_registration_taken(self, registration, exclude_id=None):
        for vehicle in self.all('vehicles'):
            if exclude_id is not None and str(vehicle.id) == str(exclude_id):
                continue
            if vehicle.registration and vehicle.registration.casefold() == str(registration).casefold():
                return True
        return False

    # -- bookings -------------------------------------------------------------
    def get_booking(self, booking_id):
        return self.get('bookings', booking_id)

    def create_booking_record(self, **fields):
        return self.create('bookings', **fields)

    def list_bookings(self, status=None):
        rows = self.find('bookings', status=status) if status else self.all('bookings')
        return sorted(rows, key=lambda b: (b.created_at or datetime.min, _id_key(b.id)),
                      reverse=True)

    def list_bookings_by_user(self, user_id):
        rows = self.find('bookings', user_id=self._norm_id(user_id, 'bookings'))
        return sorted(rows, key=lambda b: (b.created_at or datetime.min, _id_key(b.id)),
                      reverse=True)

    def recent_bookings(self, limit=6):
        return self.list_bookings()[:limit]

    def count_bookings(self, status=None):
        return self.count('bookings', status=status) if status else self.count('bookings')

    def expired_pending_holds(self, now):
        return [b for b in self.all('bookings')
                if b.status == 'Pending' and b.hold_expires_at is not None
                and b.hold_expires_at < now]

    def bookings_created_between(self, start, end):
        return self.find_between('bookings', 'created_at', start, end)

    def active_overdue_bookings(self, now):
        return [b for b in self.all('bookings')
                if b.status == 'Active' and b.return_at < now]

    def has_active_booking(self, vehicle_id):
        vehicle_id = self._norm_id(vehicle_id, 'bookings')
        return any(b.status == 'Active' and self._norm_id(b.vehicle_id, 'bookings') == vehicle_id
                   for b in self.all('bookings'))

    def booking_overlaps(self, vehicle_id, start, end, exclude_booking_id=None):
        vehicle_id = self._norm_id(vehicle_id, 'bookings')
        for b in self.find('bookings', vehicle_id=vehicle_id):
            if exclude_booking_id is not None and str(b.id) == str(exclude_booking_id):
                continue
            if b.status in ACTIVE_BOOKING and b.pickup_at < end and b.return_at > start:
                return True
        return False

    def blocking_maintenance_exists(self, vehicle_id, start, end):
        """Availability semantics: any In-progress work blocks, as does
        Scheduled work overlapping the period."""
        for item in self.maintenance_for_vehicle(vehicle_id):
            if maintenance_blocks(item, start, end):
                return True
        return False

    def vehicle_block_reason(self, vehicle, start, end, exclude_booking_id=None):
        if vehicle.is_deleted or vehicle.status != 'Available':
            return f"This vehicle is currently {vehicle.status.lower()}."
        if self.booking_overlaps(vehicle.id, start, end, exclude_booking_id):
            return "This vehicle is already reserved for those dates."
        if self.blocking_maintenance_exists(vehicle.id, start, end):
            return "This vehicle has maintenance scheduled during those dates."
        return None

    def create_booking_atomic(self, vehicle_id, user_id, amounts, start, end,
                              pickup_location, return_location, created_at,
                              hold_expires_at):
        """Check availability and insert booking + payment atomically.

        The base implementation is used by the SQL backend without an explicit
        vehicle lock (its request-scoped transaction serialises writers);
        SqlTx overrides it to take a row lock, FirestoreTx to run a real
        Firestore transaction.
        """
        vehicle = self.get_vehicle(vehicle_id)
        if not vehicle or vehicle.is_deleted:
            raise NotFoundError('Vehicle not found.')
        reason = self.vehicle_block_reason(vehicle, start, end)
        if reason:
            raise ConflictError(reason)
        booking = self.create_booking_record(
            user_id=self._norm_id(user_id, 'bookings'), vehicle_id=vehicle.id,
            pickup_at=start, return_at=end, pickup_location=pickup_location,
            return_location=return_location, status='Pending',
            hold_expires_at=hold_expires_at, created_at=created_at, **amounts)
        self.create_payment(booking_id=booking.id, amount=booking.total,
                            status='Pending', method='', provider='',
                            created_at=created_at)
        return booking

    # -- payments -------------------------------------------------------------
    def get_payment(self, payment_id):
        return self.get('payments', payment_id)

    def create_payment(self, **fields):
        return self.create('payments', **fields)

    def payments_by_booking(self, booking_id):
        rows = self.find('payments', booking_id=self._norm_id(booking_id, 'payments'))
        return sorted(rows, key=lambda p: (p.created_at or datetime.min, _id_key(p.id)))

    def list_payments(self):
        return sorted(self.all('payments'),
                      key=lambda p: (p.created_at or datetime.min, _id_key(p.id)),
                      reverse=True)

    def outstanding_payment(self, booking_id):
        for payment in self.payments_by_booking(booking_id):
            if payment.status in ('Pending', 'Failed'):
                return payment
        return None

    def paid_payments(self):
        return self.find('payments', status='Paid')

    def payments_paid_between(self, start, end):
        return [p for p in self.find_between('payments', 'paid_at', start, end)
                if p.status == 'Paid']

    def payments_created_between(self, start, end):
        return self.find_between('payments', 'created_at', start, end)

    # -- returns / maintenance / reviews ---------------------------------------
    def get_return_by_booking(self, booking_id):
        return self.find_one('vehicle_returns',
                             booking_id=self._norm_id(booking_id, 'vehicle_returns'))

    def create_return(self, **fields):
        return self.create('vehicle_returns', **fields)

    def get_maintenance(self, maintenance_id):
        return self.get('maintenance', maintenance_id)

    def create_maintenance_record(self, **fields):
        return self.create('maintenance', **fields)

    def list_maintenance(self):
        return sorted(self.all('maintenance'),
                      key=lambda m: (m.starts_at or datetime.min, _id_key(m.id)),
                      reverse=True)

    def maintenance_for_vehicle(self, vehicle_id):
        return self.find('maintenance', vehicle_id=self._norm_id(vehicle_id, 'maintenance'))

    def due_maintenance(self, now):
        return [m for m in self.all('maintenance')
                if m.status == 'Scheduled' and m.starts_at <= now]

    def has_in_progress_maintenance(self, vehicle_id, exclude_id=None):
        vehicle_id = self._norm_id(vehicle_id, 'maintenance')
        for item in self.maintenance_for_vehicle(vehicle_id):
            if exclude_id is not None and str(item.id) == str(exclude_id):
                continue
            if item.status == 'In progress':
                return True
        return False

    def maintenance_overlaps(self, vehicle_id, start, end):
        for item in self.maintenance_for_vehicle(vehicle_id):
            if item.status in ('Scheduled', 'In progress') and maintenance_blocks(item, start, end):
                return True
        return False

    def maintenance_between(self, start, end):
        return self.find_between('maintenance', 'starts_at', start, end)

    def get_review_by_booking(self, booking_id):
        return self.find_one('reviews', booking_id=self._norm_id(booking_id, 'reviews'))

    def create_review(self, **fields):
        return self.create('reviews', **fields)

    def reviews_for_vehicle(self, vehicle_id):
        rows = self.find('reviews', vehicle_id=self._norm_id(vehicle_id, 'reviews'))
        return sorted(rows, key=lambda r: (r.created_at or datetime.min, _id_key(r.id)),
                      reverse=True)

    def recent_reviews(self, limit=8):
        rows = sorted(self.all('reviews'),
                      key=lambda r: (r.created_at or datetime.min, _id_key(r.id)),
                      reverse=True)
        return rows[:limit]

    def review_stats(self, vehicle_id):
        rows = self.reviews_for_vehicle(vehicle_id)
        if not rows:
            return None, 0
        return sum(r.rating for r in rows) / len(rows), len(rows)

    # -- notifications / contact ------------------------------------------------
    def create_notification(self, user_id, title, message, created_at):
        return self.create('notifications', user_id=self._norm_id(user_id, 'notifications'),
                           title=title, message=message, is_read=False,
                           created_at=created_at)

    def notifications_for_user(self, user_id, limit=40):
        rows = self.find('notifications', user_id=self._norm_id(user_id, 'notifications'))
        rows = sorted(rows, key=lambda n: (n.created_at or datetime.min, _id_key(n.id)),
                      reverse=True)
        return rows[:limit]

    def get_notification(self, notification_id):
        return self.get('notifications', notification_id)

    def create_contact(self, **fields):
        return self.create('contact_messages', **fields)

    def list_contacts(self):
        return sorted(self.all('contact_messages'),
                      key=lambda m: (m.created_at or datetime.min, _id_key(m.id)),
                      reverse=True)


class SqlTx(Tx):
    """SQLAlchemy-backed transaction (SQLite demo or MySQL)."""

    def __init__(self, session):
        self.session = session

    # SQL primary keys are integers except auth_sessions (token hash).
    def _norm_id(self, value, collection=None):
        if value is None or collection == 'auth_sessions':
            return value
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            text = value.strip()
            if text.lstrip('-').isdigit():
                return int(text)
            return value
        return value

    def _get_raw(self, collection, record_id):
        if collection != 'auth_sessions' and isinstance(record_id, str):
            return None  # a non-numeric id can never match an integer PK
        return self.session.get(COLLECTIONS[collection], record_id)

    def _all_raw(self, collection):
        return list(self.session.scalars(select(COLLECTIONS[collection])))

    def _create_raw(self, collection, fields):
        record = COLLECTIONS[collection](**fields)
        self.session.add(record)
        self.session.flush()
        return record

    def _delete_raw(self, record):
        self.session.delete(record)
        self.session.flush()

    def _save_raw(self, record):
        self.session.flush()

    def _commit(self):
        self.session.commit()

    def _rollback(self):
        self.session.rollback()

    def _close(self):
        self.session.close()

    def begin_immediate(self):
        self.session.connection().exec_driver_sql('BEGIN IMMEDIATE')

    def get_for_update(self, collection, record_id):
        name = self._collection_name(collection)
        record_id = self._norm_id(record_id, name)
        if name != 'auth_sessions' and isinstance(record_id, str):
            return None
        stmt = select(COLLECTIONS[name]).where(
            getattr(COLLECTIONS[name], 'token_hash' if name == 'auth_sessions' else 'id') == record_id)
        return self.session.scalar(stmt.with_for_update())

    def create_booking_atomic(self, vehicle_id, user_id, amounts, start, end,
                              pickup_location, return_location, created_at,
                              hold_expires_at):
        vehicle = self.get_for_update('vehicles', vehicle_id)
        if not vehicle or vehicle.is_deleted:
            raise NotFoundError('Vehicle not found.')
        reason = self.vehicle_block_reason(vehicle, start, end)
        if reason:
            raise ConflictError(reason)
        booking = self.create_booking_record(
            user_id=self._norm_id(user_id, 'bookings'), vehicle_id=vehicle.id,
            pickup_at=start, return_at=end, pickup_location=pickup_location,
            return_location=return_location, status='Pending',
            hold_expires_at=hold_expires_at, created_at=created_at, **amounts)
        self.create_payment(booking_id=booking.id, amount=booking.total,
                            status='Pending', method='', provider='',
                            created_at=created_at)
        return booking


class FirestoreTx(Tx):
    """Firestore-backed transaction.

    Reads reflect writes staged in this transaction (read-your-writes);
    ``commit()`` flushes created/dirty/deleted documents as atomic batches
    (chunked under Firestore's 500-write batch limit).  Booking creation is
    the exception: it runs in a real Firestore transaction so the
    availability check and the insert commit or fail together.
    """

    def __init__(self, client):
        self.client = client
        self._identity = {}    # (collection, id) -> Record
        self._created = {}     # (collection, id) -> Record
        self._deleted = set()  # (collection, id)
        self._dirty = set()    # id(record) explicitly saved
        self._snapshots = {}   # id(record) -> field dict at load/last commit

    # -- helpers ---------------------------------------------------------------
    def _norm_id(self, value, collection=None):
        if value is None:
            return None
        return str(value)

    def _track(self, record):
        self._identity[(record.collection, str(record.id))] = record
        self._snapshots[id(record)] = dict(record.to_dict())
        return record

    def _record_from_snap(self, collection, snap):
        return Record(collection, snap.id, _from_storage(collection, snap.to_dict()))

    def _ref(self, collection, record_id):
        return self.client.collection(collection).document(str(record_id))

    # -- primitives --------------------------------------------------------------
    def _get_raw(self, collection, record_id):
        key = (collection, str(record_id))
        if key in self._deleted:
            return None
        if key in self._identity:
            return self._identity[key]
        if key in self._created:
            return self._created[key]
        snap = self._ref(collection, record_id).get()
        if not snap.exists:
            return None
        return self._track(self._record_from_snap(collection, snap))

    def _all_raw(self, collection):
        results = {}
        for snap in self.client.collection(collection).get():
            key = (collection, snap.id)
            if key in self._deleted:
                continue
            results[snap.id] = self._identity.get(key) or self._track(
                self._record_from_snap(collection, snap))
        for (name, doc_id), record in self._created.items():
            if name == collection and (name, doc_id) not in self._deleted:
                results[doc_id] = record
        return list(results.values())

    def _create_raw(self, collection, fields):
        doc_field = DOC_ID_FIELD.get(collection)
        if doc_field and fields.get(doc_field) is not None:
            doc_id = str(fields[doc_field])
            key = (collection, doc_id)
            if key in self._created or key in self._identity or self._ref(collection, doc_id).get().exists:
                raise ConflictError(f"A record with that {doc_field.replace('_', ' ')} already exists.")
            ref = self._ref(collection, doc_id)
        else:
            ref = self.client.collection(collection).document()
            doc_id = ref.id
        record = Record(collection, doc_id, dict(fields))
        # Records must expose every known field (defaults were filled by Tx.create).
        for field in COLLECTION_FIELDS[collection]:
            if field not in record.__dict__:
                record.__dict__[field] = FIELD_DEFAULTS.get(collection, {}).get(field)
        self._created[(collection, doc_id)] = record
        self._identity[(collection, doc_id)] = record
        self._snapshots[id(record)] = dict(record.to_dict())
        return record

    def _delete_raw(self, record):
        if not isinstance(record, Record):
            raise TypeError('FirestoreTx can only delete its own Record objects.')
        key = (record.collection, str(record.id))
        self._created.pop(key, None)
        self._identity.pop(key, None)
        self._snapshots.pop(id(record), None)
        self._deleted.add(key)

    def _save_raw(self, record):
        if isinstance(record, Record):
            self._dirty.add(id(record))

    def _commit(self):
        writes = []  # (ref, data-or-None-for-delete)
        for (collection, doc_id), record in self._created.items():
            writes.append((self._ref(collection, doc_id),
                           _to_storage(collection, record.to_dict())))
        for key, record in list(self._identity.items()):
            if key in self._created or key in self._deleted:
                continue
            if id(record) in self._dirty or self._snapshots.get(id(record)) != record.to_dict():
                writes.append((self._ref(key[0], key[1]),
                               _to_storage(key[0], record.to_dict())))
        for collection, doc_id in self._deleted:
            if (collection, doc_id) not in self._created:
                writes.append((self._ref(collection, doc_id), None))
        for index in range(0, len(writes), 400):
            batch = self.client.batch()
            for ref, data in writes[index:index + 400]:
                if data is None:
                    batch.delete(ref)
                else:
                    batch.set(ref, data)
            batch.commit()
        for record in self._identity.values():
            if id(record) not in self._deleted:
                self._snapshots[id(record)] = dict(record.to_dict())
        self._created.clear()
        self._deleted.clear()
        self._dirty.clear()

    def _rollback(self):
        self._identity.clear()
        self._created.clear()
        self._deleted.clear()
        self._dirty.clear()
        self._snapshots.clear()

    def _close(self):
        self._rollback()

    # -- atomic booking ----------------------------------------------------------
    def create_booking_atomic(self, vehicle_id, user_id, amounts, start, end,
                              pickup_location, return_location, created_at,
                              hold_expires_at):
        client = self.client
        vehicle_id = str(vehicle_id)
        vehicle_ref = client.collection('vehicles').document(vehicle_id)
        bookings_query = client.collection('bookings').where('vehicle_id', '==', vehicle_id)
        maintenance_query = client.collection('maintenance').where('vehicle_id', '==', vehicle_id)
        booking_ref = client.collection('bookings').document()
        payment_ref = client.collection('payments').document()

        booking_fields = {
            'user_id': str(user_id), 'vehicle_id': vehicle_id,
            'pickup_at': start, 'return_at': end,
            'pickup_location': pickup_location, 'return_location': return_location,
            'status': 'Pending', 'hold_expires_at': hold_expires_at,
            'created_at': created_at, **amounts,
        }
        for field, default in FIELD_DEFAULTS['bookings'].items():
            booking_fields.setdefault(field, default)
        payment_fields = {
            'booking_id': booking_ref.id, 'amount': booking_fields['total'],
            'status': 'Pending', 'method': '', 'provider': '', 'reference': '',
            'gateway_order_id': None, 'gateway_payment_id': None,
            'refund_reference': None, 'paid_at': None, 'created_at': created_at,
        }

        txn = client.transaction()
        txn.begin()
        try:
            vehicle_snap = txn.get(vehicle_ref)
            if not vehicle_snap.exists:
                raise NotFoundError('Vehicle not found.')
            vehicle = self._record_from_snap('vehicles', vehicle_snap)
            if vehicle.is_deleted:
                raise NotFoundError('Vehicle not found.')
            if vehicle.status != 'Available':
                raise ConflictError(f"This vehicle is currently {vehicle.status.lower()}.")
            for snap in txn.get(bookings_query):
                other = self._record_from_snap('bookings', snap)
                if other.status in ACTIVE_BOOKING and other.pickup_at < end and other.return_at > start:
                    raise ConflictError("This vehicle is already reserved for those dates.")
            for snap in txn.get(maintenance_query):
                item = self._record_from_snap('maintenance', snap)
                if item.status in ('Scheduled', 'In progress') and maintenance_blocks(item, start, end):
                    raise ConflictError("This vehicle has maintenance scheduled during those dates.")
            txn.create(booking_ref, _to_storage('bookings', booking_fields))
            txn.create(payment_ref, _to_storage('payments', payment_fields))
            txn.commit()
        except Exception:
            txn.rollback()
            raise
        booking = Record('bookings', booking_ref.id, dict(booking_fields))
        payment = Record('payments', payment_ref.id, dict(payment_fields))
        for record in (booking, payment):
            self._identity[(record.collection, record.id)] = record
            self._snapshots[id(record)] = dict(record.to_dict())
        return booking


class SqlStore:
    """Store over the existing SQLAlchemy engines (SQLite / MySQL)."""

    provider = 'sql'

    def __init__(self, session_factory, engine=None):
        self.session_factory = session_factory
        self.engine = engine

    @property
    def label(self):
        if self.engine is None:
            return 'sql'
        return self.engine.url.get_dialect().name

    def begin(self, session=None):
        return SqlTx(session if session is not None else self.session_factory())

    def reset(self):
        from .db import upgrade_existing_schema
        from .models import Base
        Base.metadata.drop_all(self.engine)
        Base.metadata.create_all(self.engine)
        upgrade_existing_schema(self.engine)


class FirestoreStore:
    """Store over Cloud Firestore via a firebase-admin client."""

    provider = 'firebase'
    label = 'firestore'

    def __init__(self, client):
        self.client = client

    def begin(self, session=None):
        return FirestoreTx(self.client)

    def reset(self):
        for collection in COLLECTIONS:
            refs = [snap.reference for snap in self.client.collection(collection).get()]
            for index in range(0, len(refs), 400):
                batch = self.client.batch()
                for ref in refs[index:index + 400]:
                    batch.delete(ref)
                batch.commit()
