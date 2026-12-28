"""Firebase (Cloud Firestore) backend tests, against an in-memory fake client.

The whole Flask app is exercised through its public API with
DATABASE_PROVIDER=firebase, proving the same flows as the SQL suite
(auth, seeded fleet, quote, booking, payment, cancellation, admin) work on
Firestore documents.  The migration script is tested from a real seeded
SQLite database into the fake.
"""
from datetime import timedelta

import pytest

from backend.app import create_app
from backend.db import local_now
from backend.migrate_to_firebase import migrate
from backend.seed import seed_data
from backend.store import FirestoreStore, SqlStore, ConflictError
from tests.fake_firestore import FakeFirestoreClient


@pytest.fixture
def firebase_app(tmp_path):
    client = FakeFirestoreClient()
    app = create_app({
        'TESTING': True,
        'SECRET_KEY': 'test-secret-not-for-production',
        'DATABASE_PROVIDER': 'firebase',
        'FIRESTORE_CLIENT': client,
        'PAYMENT_MODE': 'mock',
        'SHOW_RESET_LINK': True,
        'SEED_DEMO': True,
        'UPLOAD_DIR': str(tmp_path / 'uploads'),
        'KYC_UPLOAD_DIR': str(tmp_path / 'kyc'),
    })
    yield app, client


class Client:
    def __init__(self, app):
        self.c = app.test_client()
        self.csrf = self.c.get('/api/session').get_json()['csrf']

    def request(self, method, path, data=None, **kwargs):
        headers = kwargs.pop('headers', {})
        headers['X-CSRF-Token'] = self.csrf
        resp = self.c.open(path, method=method, json=data, headers=headers, **kwargs)
        body = resp.get_json(silent=True)
        if isinstance(body, dict) and body.get('csrf'):
            self.csrf = body['csrf']
        return resp

    def login(self, email='customer@roam.test', password='Customer123!'):
        resp = self.request('POST', '/api/auth/login', {'email': email, 'password': password})
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()['user']


def trip(vehicle_id, days_ahead=40, duration=2):
    start = (local_now() + timedelta(days=days_ahead)).replace(hour=10, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=duration)
    return {'vehicle_id': vehicle_id, 'pickup_at': start.isoformat(), 'return_at': end.isoformat(),
            'pickup_location': 'Park Street, Kolkata', 'return_location': 'Park Street, Kolkata'}


def test_firebase_health_and_seeded_fleet(firebase_app):
    app, client = firebase_app
    assert client.count('users') >= 6
    assert client.count('vehicles') >= 12
    c = Client(app)
    health = c.c.get('/api/health')
    assert health.status_code == 200
    assert health.get_json()['database'] == 'firestore'
    vehicles = c.c.get('/api/vehicles').get_json()
    assert len(vehicles) >= 12
    # Firestore document ids are opaque strings, carried through URLs/JSON.
    assert all(isinstance(v['id'], str) for v in vehicles)
    cars = c.c.get('/api/vehicles?category=cars').get_json()
    bikes = c.c.get('/api/vehicles?category=bike').get_json()
    assert all(v['category_slug'] != 'bike' for v in cars)
    assert len(bikes) >= 4
    detail = c.c.get(f"/api/vehicles/{bikes[0]['id']}").get_json()
    assert detail['id'] == bikes[0]['id']


def test_firebase_booking_payment_and_cancel_flow(firebase_app):
    app, _client = firebase_app
    c = Client(app)
    user = c.login()
    assert user['kyc_status'] == 'Verified'
    vehicle = next(v for v in c.c.get('/api/vehicles?category=bike').get_json() if v['status'] == 'Available')
    form = trip(vehicle['id'])
    quote = c.request('POST', '/api/quote', form).get_json()
    assert quote['available'] and quote['days'] == 2

    booked = c.request('POST', '/api/bookings', form)
    assert booked.status_code == 201, booked.get_json()
    booking = booked.get_json()['booking']
    assert isinstance(booking['id'], str)
    assert booking['reference'].startswith('RM-')
    assert booking['total'] == quote['total']

    # Overlapping re-booking of the same vehicle/dates is refused.
    assert c.request('POST', '/api/bookings', form).status_code == 409
    quote_after = c.request('POST', '/api/quote', form).get_json()
    assert not quote_after['available']

    paid = c.request('POST', f"/api/bookings/{booking['id']}/payment", {'method': 'Card'})
    assert paid.status_code == 200, paid.get_json()
    booking = paid.get_json()['booking']
    assert booking['status'] == 'Confirmed' and booking['payments'][0]['status'] == 'Paid'

    cancelled = c.request('POST', f"/api/bookings/{booking['id']}/cancel")
    assert cancelled.status_code == 200, cancelled.get_json()
    assert cancelled.get_json()['booking']['payments'][0]['status'] == 'Refunded'


def test_firebase_register_and_admin_vehicle_crud(firebase_app):
    app, client = firebase_app
    c = Client(app)
    registered = c.request('POST', '/api/auth/register', {
        'name': 'Firebase Traveler', 'email': 'firebase@example.com',
        'password': 'Secure123!', 'phone': '1234567890'})
    assert registered.status_code == 201, registered.get_json()
    new_user_id = registered.get_json()['user']['id']
    assert isinstance(new_user_id, str)
    # Customer profile is keyed by user id in Firestore (one-to-one modelling).
    assert new_user_id in client.documents('customers')

    admin = Client(app)
    admin.login('admin@roam.test', 'Admin123!')
    categories = admin.c.get('/api/categories').get_json()
    branches = admin.c.get('/api/branches').get_json()
    suv = next(cat for cat in categories if cat['slug'] == 'suv')
    payload = {
        'brand': 'TestBrand', 'model': 'Firestore SUV', 'registration': 'WB-99-FS-9999',
        'category_id': suv['id'], 'branch_id': branches[0]['id'], 'year': 2024,
        'fuel_type': 'Petrol', 'transmission': 'Automatic', 'seats': 5,
        'daily_rate': '3000', 'driver_available': True, 'driver_daily_rate': '700',
        'image_url': '/images/car-suv.jpg', 'description': 'Added through the API on Firestore.',
        'featured': False,
    }
    created = admin.request('POST', '/api/admin/vehicles', payload)
    assert created.status_code == 201, created.get_json()
    vehicle = created.get_json()['vehicle']
    assert vehicle['registration'] == 'WB-99-FS-9999'
    assert client.documents('vehicles')[vehicle['id']]['brand'] == 'TestBrand'

    duplicate = admin.request('POST', '/api/admin/vehicles', payload)
    assert duplicate.status_code == 409

    updated = admin.request('PUT', f"/api/admin/vehicles/{vehicle['id']}",
                            {**payload, 'daily_rate': '3200'})
    assert updated.status_code == 200, updated.get_json()
    assert updated.get_json()['vehicle']['daily_rate'] == 3200

    removed = admin.request('DELETE', f"/api/admin/vehicles/{vehicle['id']}")
    assert removed.status_code == 200, removed.get_json()
    assert admin.c.get(f"/api/vehicles/{vehicle['id']}").status_code == 404


def test_firestore_store_uniqueness_and_sessions():
    store = FirestoreStore(FakeFirestoreClient())
    tx = store.begin()
    user = tx.create_user(name='One', email='one@example.com', password_hash='x', created_at=local_now())
    tx.commit()
    with pytest.raises(ConflictError):
        tx.create_user(name='Two', email='one@example.com', password_hash='y', created_at=local_now())
    tx.rollback()
    assert tx.get_user_by_email('one@example.com').id == user.id
    customer = tx.create_customer(user_id=user.id, phone='1')
    tx.commit()
    # One customer profile per user, enforced by the document id itself.
    with pytest.raises(ConflictError):
        tx.create_customer(user_id=user.id, phone='2')
    tx.rollback()
    assert tx.get_customer_by_user_id(user.id).phone == '1'
    assert customer.id == str(user.id)
    tx.close()


def test_migration_from_sqlite_to_firestore(tmp_path):
    sql_app = create_app({
        'TESTING': True, 'SECRET_KEY': 'test-secret-not-for-production',
        'DATABASE_URL': 'sqlite:///' + str(tmp_path / 'source.db'),
        'PAYMENT_MODE': 'mock', 'SHOW_RESET_LINK': True, 'SEED_DEMO': True,
    })
    source_store = sql_app.extensions['roam_store']
    assert isinstance(source_store, SqlStore)
    fake = FakeFirestoreClient()
    target_store = FirestoreStore(fake)

    source_tx = source_store.begin()
    target_tx = target_store.begin()
    counts = migrate(source_tx, target_tx)
    target_tx.commit()
    target_tx.close()
    source_tx.close()
    sql_app.extensions['roam_engine'].dispose()

    assert counts['users'] >= 6
    assert counts['vehicles'] >= 12
    assert counts['bookings'] >= 1
    assert fake.count('users') == counts['users']
    assert fake.count('vehicles') == counts['vehicles']
    assert fake.count('bookings') == counts['bookings']

    # References were remapped to Firestore ids that exist in the target.
    check_tx = target_store.begin()
    bookings = check_tx.list_bookings()
    assert bookings
    for booking in bookings:
        assert check_tx.get_vehicle(booking.vehicle_id) is not None
        assert check_tx.get_user(booking.user_id) is not None
    vehicle = next(v for v in check_tx.list_vehicles() if v.registration == 'WB-01-AB-1201')
    assert vehicle.brand == 'Hyundai'
    admin = check_tx.get_user_by_email('admin@roam.test')
    assert admin.role == 'admin'
    check_tx.close()


def test_seed_is_idempotent_on_firestore(tmp_path):
    store = FirestoreStore(FakeFirestoreClient())
    tx = store.begin()
    assert seed_data(tx) is True
    tx.close()
    tx = store.begin()
    assert seed_data(tx) is False
    tx.close()
