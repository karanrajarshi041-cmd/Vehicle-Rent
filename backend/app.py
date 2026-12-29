"""Roam REST API.

The database backend is selected by ``DATABASE_PROVIDER`` / ``DATABASE_URL``
(see backend/db.py): the original SQLAlchemy backend (SQLite by default,
MySQL via DATABASE_URL) or Cloud Firestore on Firebase
(``DATABASE_PROVIDER=firebase``).  Every handler talks to the storage
transaction in ``backend/store.py`` (``g.tx``), so routes and JSON contracts
are identical on either backend; only the id type differs (integers on SQL,
Firestore document ids on Firebase), and ids are treated as opaque values
throughout.
"""
import csv
import hashlib
import hmac
import io
import math
import os
import re
import secrets
import smtplib
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.message import EmailMessage
from functools import wraps
from pathlib import Path
from urllib.parse import quote as urlquote

import requests
from dotenv import load_dotenv
from flask import Flask, abort, g, jsonify, request, send_file, send_from_directory, session
from flask.sessions import SecureCookieSessionInterface
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from PIL import Image, ImageOps, UnidentifiedImageError
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from sqlalchemy.exc import IntegrityError
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from .db import create_store, default_database_url, local_now
from .seed import seed_data
from .store import ConflictError, NotFoundError

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / '.env')
ACTIVE_BOOKING = ('Pending', 'Confirmed', 'Active')
MAX_RENTAL_DAYS = 90
MONEY = Decimal('0.01')
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def money(x):
    return Decimal(str(x)).quantize(MONEY, rounding=ROUND_HALF_UP)


def parse_money(value, label, minimum=Decimal('0'), maximum=Decimal('10000000')):
    try:
        value = money(value)
        if not value.is_finite() or value < minimum or value > maximum:
            raise ValueError()
        return value
    except (InvalidOperation, ValueError, TypeError):
        abort(400, description=f"Enter a valid {label}.")


def parse_date(value, label):
    try:
        if not isinstance(value, str) or len(value) > 40:
            raise ValueError()
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            # Accept UTC offsets but normalize to the configured rental timezone.
            from zoneinfo import ZoneInfo
            parsed = parsed.astimezone(ZoneInfo(os.environ.get('RENTAL_TIMEZONE', 'Asia/Kolkata'))).replace(tzinfo=None)
        return parsed.replace(microsecond=0)
    except (ValueError, TypeError, OverflowError):
        abort(400, description=f"Enter a valid {label}.")


def text(value, label, max_length=180, minimum=1):
    if not isinstance(value, str):
        abort(400, description=f"{label} is required.")
    value = value.strip()
    if len(value) < minimum or len(value) > max_length:
        abort(400, description=f"{label} must be between {minimum} and {max_length} characters.")
    return value


def email_address(value):
    value = text(value, 'Email', 254).lower()
    if not EMAIL_RE.fullmatch(value):
        abort(400, description="Enter a valid email address.")
    return value


def password_value(value):
    if not isinstance(value, str) or len(value) < 8 or len(value) > 128:
        abort(400, description="Password must be between 8 and 128 characters.")
    return value


def json_data():
    value = request.get_json(silent=True)
    if not isinstance(value, dict):
        abort(400, description="A JSON object is required.")
    return value


def parse_id(value, message):
    """Accept an integer (SQL) or string (Firestore) id from JSON/form data."""
    if isinstance(value, bool) or value is None:
        abort(400, description=message)
    if isinstance(value, str):
        value = value.strip()
        if not value or len(value) > 200:
            abort(400, description=message)
        return value
    if isinstance(value, int):
        return value
    abort(400, description=message)


def same_id(a, b):
    return a is not None and b is not None and str(a) == str(b)


def _ref_id(obj_or_id):
    return getattr(obj_or_id, 'id', obj_or_id)


def booking_reference(booking_or_id):
    record_id = _ref_id(booking_or_id)
    if isinstance(record_id, int):
        return f"RM-{record_id:05d}"
    return f"RM-{str(record_id)[:8].upper()}"


def payment_reference(prefix, payment_or_id):
    record_id = _ref_id(payment_or_id)
    if isinstance(record_id, int):
        return f"{prefix}-{record_id:05d}"
    return f"{prefix}-{str(record_id)[:10].upper()}"


def effective_kyc_status(customer):
    if not customer:
        return 'Not submitted'
    if customer.kyc_status == 'Verified' and customer.license_expiry and customer.license_expiry < local_now().date():
        return 'Expired'
    return customer.kyc_status


def serialize_user(tx, u):
    c = tx.get_customer_by_user_id(u.id)
    return dict(id=u.id, name=u.name, email=u.email, role=u.role, active=u.active,
                phone=c.phone if c else '', license_number=c.license_number if c else '',
                license_expiry=c.license_expiry.isoformat() if c and c.license_expiry else None,
                kyc_status=effective_kyc_status(c), kyc_rejection_reason=c.kyc_rejection_reason if c else '',
                has_license_document=bool(c and c.license_document),
                kyc_submitted_at=c.kyc_submitted_at.isoformat() if c and c.kyc_submitted_at else None,
                kyc_reviewed_at=c.kyc_reviewed_at.isoformat() if c and c.kyc_reviewed_at else None,
                created_at=u.created_at.isoformat())


def serialize_vehicle(tx, v):
    category = tx.get_category(v.category_id)
    branch = tx.get_branch(v.branch_id)
    avg, count = tx.review_stats(v.id)
    return dict(id=v.id, brand=v.brand, model=v.model, name=f"{v.brand} {v.model}", registration=v.registration,
                category=category.name, category_slug=category.slug, category_id=v.category_id,
                branch_id=v.branch_id, branch=branch.name, city=branch.city, location=f"{branch.name}, {branch.city}",
                year=v.year, fuel_type=v.fuel_type, transmission=v.transmission, seats=v.seats,
                daily_rate=float(v.daily_rate), driver_available=v.driver_available,
                driver_daily_rate=float(v.driver_daily_rate), status=v.status, image_url=v.image_url,
                description=v.description, featured=v.featured,
                rating=round(float(avg), 1) if avg else None, review_count=int(count))


def serialize_payment(p):
    return dict(id=p.id, booking_id=p.booking_id, amount=float(p.amount), method=p.method,
                status=p.status, provider=p.provider, reference=p.reference,
                gateway_order_id=p.gateway_order_id, refund_reference=p.refund_reference,
                paid_at=p.paid_at.isoformat() if p.paid_at else None,
                created_at=p.created_at.isoformat())


def serialize_booking(tx, b, include_user=False):
    v = tx.get_vehicle(b.vehicle_id)
    payments = tx.payments_by_booking(b.id)
    review = tx.get_review_by_booking(b.id)
    can_cancel = b.status in ('Pending', 'Confirmed') and b.pickup_at - local_now() >= timedelta(hours=24)
    outstanding = sum((p.amount for p in payments if p.status in ('Pending', 'Failed')), Decimal('0'))
    paid = sum((p.amount for p in payments if p.status == 'Paid'), Decimal('0'))
    data = dict(id=b.id, reference=booking_reference(b), vehicle=serialize_vehicle(tx, v),
                pickup_at=b.pickup_at.isoformat(), return_at=b.return_at.isoformat(),
                pickup_location=b.pickup_location, return_location=b.return_location,
                days=b.days, daily_rate=float(b.daily_rate), rental_amount=float(b.rental_amount),
                with_driver=b.with_driver, driver_daily_rate=float(b.driver_daily_rate), driver_amount=float(b.driver_amount),
                service_fee=float(b.service_fee), tax=float(b.tax), late_fee=float(b.late_fee),
                extra_charge=float(b.extra_charge), total=float(b.total), status=b.status,
                created_at=b.created_at.isoformat(), hold_expires_at=b.hold_expires_at.isoformat() if b.hold_expires_at else None, can_cancel=can_cancel,
                overdue=b.status == 'Active' and b.return_at < local_now(),
                payments=[serialize_payment(p) for p in payments], paid_amount=float(paid),
                outstanding=float(outstanding), reviewed=bool(review))
    if include_user:
        user = tx.get_user(b.user_id)
        data['customer'] = dict(id=user.id, name=user.name, email=user.email) if user else dict(id=b.user_id, name='', email='')
    return data


def notify(tx, user_id, title, message):
    tx.create_notification(user_id, title, message, local_now())


def availability(tx, vehicle, start, end, exclude_booking=None):
    reason = tx.vehicle_block_reason(vehicle, start, end, exclude_booking)
    if reason:
        return False, reason
    return True, "Available for your dates."


def quote_for(vehicle, start, end, with_driver=False):
    if not isinstance(with_driver, bool):
        abort(400, description="Choose whether you need a driver.")
    if with_driver and (not vehicle.driver_available or vehicle.driver_daily_rate <= 0):
        abort(400, description="A driver is not available for this vehicle.")
    seconds = (end - start).total_seconds()
    days = max(1, math.ceil(seconds / 86400))
    if seconds <= 0:
        abort(400, description="Return must be after pickup.")
    if days > MAX_RENTAL_DAYS:
        abort(400, description="Rentals can be up to 90 days. Please contact us for longer trips.")
    rental = money(vehicle.daily_rate * days)
    driver_rate = money(vehicle.driver_daily_rate) if with_driver else Decimal('0.00')
    driver_amount = money(driver_rate * days)
    subtotal = rental + driver_amount
    fee = money(subtotal * Decimal('0.05'))
    tax = money((subtotal + fee) * Decimal('0.05'))
    return dict(days=days, daily_rate=vehicle.daily_rate, rental_amount=rental,
                with_driver=with_driver, driver_daily_rate=driver_rate, driver_amount=driver_amount,
                service_fee=fee, tax=tax, total=subtotal + fee + tax)


def ensure_self_drive_eligible(tx, user, return_at):
    """A chauffeur-driven booking bypasses this; self-drive requires valid KYC."""
    customer = tx.get_customer_by_user_id(user.id)
    if not customer or customer.kyc_status != 'Verified':
        abort(403, description="Upload your driving licence and have it verified before booking a self-drive vehicle. You can book an eligible car with a driver instead.")
    if not customer.license_number or not customer.license_expiry:
        abort(403, description="Your verified licence details are incomplete. Please submit your licence again.")
    if customer.license_expiry < local_now().date():
        abort(403, description="Your driving licence has expired. Submit your renewed licence for verification, or choose a car with a driver.")
    if customer.license_expiry < return_at.date():
        abort(403, description="Your driving licence must remain valid through the return date. Submit a renewed licence or choose a car with a driver.")


def remind_about_license_expiry(tx, user):
    if user.role != 'customer':
        return
    customer = tx.get_customer_by_user_id(user.id)
    if not customer or customer.kyc_status != 'Verified' or not customer.license_expiry or customer.kyc_reminder_sent_at:
        return
    days_left = (customer.license_expiry - local_now().date()).days
    if days_left > 30:
        return
    title = 'Your driving licence has expired' if days_left < 0 else 'Your driving licence expires soon'
    message = (f'Your licence expired on {customer.license_expiry.strftime("%d %b %Y")}. Submit your renewed licence before a self-drive trip.'
               if days_left < 0 else
               f'Your licence expires on {customer.license_expiry.strftime("%d %b %Y")} ({days_left} days left). Renew it before your next self-drive trip.')
    notify(tx, user.id, title, message)
    customer.kyc_reminder_sent_at = local_now()
    tx.save(customer)
    tx.commit()


def validate_period(data, future=True):
    start = parse_date(data.get('pickup_at'), 'pickup date and time')
    end = parse_date(data.get('return_at'), 'return date and time')
    if end <= start:
        abort(400, description="Return must be after pickup.")
    # Search, quotes and bookings must all enforce the same maximum period.
    if end - start > timedelta(days=MAX_RENTAL_DAYS):
        abort(400, description="Rentals can be up to 90 days. Please contact us for longer trips.")
    if future and start < local_now():
        abort(400, description="Choose a pickup date and time in the future.")
    if start > local_now() + timedelta(days=366):
        abort(400, description="Pickup must be within the next year.")
    return start, end


def current_user(tx):
    token = session.get('auth_token')
    user_id = session.get('user_id')
    if not isinstance(token, str) or not user_id:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    ticket = tx.get_session(digest)
    user = tx.get_user(user_id)
    if not ticket or not same_id(ticket.user_id, user_id) or ticket.expires_at <= local_now() or not user or not user.active:
        session.pop('auth_token', None)
        session.pop('user_id', None)
        return None
    return user


def establish_session(tx, user):
    # The browser receives a random, signed, HttpOnly token; only its digest is stored server-side.
    old_token = session.get('auth_token')
    if isinstance(old_token, str):
        tx.delete_session_by_hash(hashlib.sha256(old_token.encode()).hexdigest())
    tx.delete_expired_sessions(local_now())
    token = secrets.token_urlsafe(32)
    tx.create_session(token_hash=hashlib.sha256(token.encode()).hexdigest(), user_id=user.id,
                      expires_at=local_now() + timedelta(hours=12))
    tx.commit()
    session.clear()
    session.permanent = True
    session['user_id'] = user.id
    session['auth_token'] = token
    session['csrf'] = secrets.token_urlsafe(32)


def require(*roles):
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            user = current_user(g.tx)
            if not user or not user.active:
                abort(401, description="Please log in to continue.")
            if roles and user.role not in roles:
                abort(403, description="You don't have permission to do that.")
            g.user = user
            return fn(*args, **kwargs)
        return wrapped
    return decorate


def cancel_booking(tx, b, status='Cancelled'):
    b.status = status
    b.hold_expires_at = None
    tx.save(b)
    message = 'Your booking has been ' + status.lower() + '.'
    for payment in tx.payments_by_booking(b.id):
        if payment.status == 'Pending':
            payment.status = 'Failed'
        elif payment.status == 'Paid' and payment.provider == 'mock':
            payment.status = 'Refunded'
            message += ' Your simulated payment was refunded.'
        elif payment.status == 'Paid':
            message += ' A refund requires administrator review.'
        else:
            continue
        tx.save(payment)
    notify(tx, b.user_id, f"Booking {status.lower()}", f"{booking_reference(b)}: {message}")
    return message


def activate_due_maintenance(tx, commit=True):
    due = tx.due_maintenance(local_now())
    changed = False
    for item in due:
        vehicle = tx.get_vehicle(item.vehicle_id)
        if vehicle and vehicle.status == 'Available':
            item.status = 'In progress'
            vehicle.status = 'Under Maintenance'
            tx.save(item)
            tx.save(vehicle)
            changed = True
    if changed and commit:
        tx.commit()


class SchemeAwareSessionInterface(SecureCookieSessionInterface):
    """Cookie flags that follow the scheme the browser actually uses.

    Behind a TLS-terminating proxy (hosted previews, PaaS) Flask only sees plain
    HTTP, so ProxyFix is applied and `request.is_secure` reports the public scheme.
    Over HTTPS in non-production the cookie is also marked SameSite=None, because a
    preview that is embedded in a cross-site iframe never sends a Lax cookie.
    State-changing API calls remain protected by the CSRF token.
    """

    def get_cookie_secure(self, app):
        return request.is_secure or app.config['SESSION_COOKIE_SECURE']

    def get_cookie_samesite(self, app):
        configured = app.config['SESSION_COOKIE_SAMESITE']
        if request.is_secure and app.config['APP_ENV'] != 'production':
            return 'None'
        return configured or None


def create_app(config=None):
    app = Flask(__name__, static_folder=None)
    app.config.update(
        APP_ENV=os.environ.get('APP_ENV', 'development'),
        SECRET_KEY=os.environ.get('SECRET_KEY', 'development-only-change-this-secret'),
        DATABASE_URL=os.environ.get('DATABASE_URL', default_database_url()),
        DATABASE_PROVIDER=os.environ.get('DATABASE_PROVIDER', ''),
        FIREBASE_PROJECT_ID=os.environ.get('FIREBASE_PROJECT_ID', ''),
        FIREBASE_SERVICE_ACCOUNT_JSON=os.environ.get('FIREBASE_SERVICE_ACCOUNT_JSON', ''),
        FIRESTORE_CLIENT=None,
        PAYMENT_MODE=os.environ.get('PAYMENT_MODE', 'mock'),
        RAZORPAY_KEY_ID=os.environ.get('RAZORPAY_KEY_ID', ''),
        RAZORPAY_KEY_SECRET=os.environ.get('RAZORPAY_KEY_SECRET', ''),
        SHOW_RESET_LINK=os.environ.get('SHOW_RESET_LINK', '1') == '1',
        PUBLIC_BASE_URL=os.environ.get('PUBLIC_BASE_URL', 'http://localhost:3000').rstrip('/'),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE=os.environ.get('SESSION_COOKIE_SAMESITE', 'Lax'),
        SESSION_COOKIE_SECURE=os.environ.get('SESSION_COOKIE_SECURE', '0') == '1',
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12), MAX_CONTENT_LENGTH=5 * 1024 * 1024,
        SEED_DEMO=os.environ.get('SEED_DEMO', '1') == '1', UPLOAD_DIR=os.environ.get('UPLOAD_DIR', ''),
        KYC_UPLOAD_DIR=os.environ.get('KYC_UPLOAD_DIR', ''),
        # CSP frame-ancestors source list. Empty = 'self' in production, '*' in development
        # (so local previews and hosted sandboxes can embed the app in an iframe).
        FRAME_ANCESTORS=os.environ.get('FRAME_ANCESTORS', '').strip(),
    )
    if config:
        app.config.update(config)
    app.session_interface = SchemeAwareSessionInterface()
    if os.environ.get('TRUST_PROXY', '1') == '1':
        # Honour X-Forwarded-Proto/Host from the TLS-terminating preview proxy.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
    if app.config['APP_ENV'] == 'production':
        if len(app.config['SECRET_KEY']) < 32 or app.config['SECRET_KEY'] in ('development-only-change-this-secret', 'replace-with-a-long-random-secret-before-deploying'):
            raise RuntimeError('Production requires a long, random SECRET_KEY.')
        if not app.config['SESSION_COOKIE_SECURE'] or app.config['SHOW_RESET_LINK'] or app.config['SEED_DEMO']:
            raise RuntimeError('Production requires secure cookies, disabled demo reset links, and disabled demo seeding.')
        if app.config['PAYMENT_MODE'] == 'mock':
            raise RuntimeError('Simulated payment mode is not allowed in production.')
    store, engine, Session = create_store(app.config)
    app.extensions['roam_store'] = store
    app.extensions['roam_engine'] = engine
    app.extensions['roam_session'] = Session
    app.extensions['roam_firestore_client'] = getattr(store, 'client', None)
    if app.config.get('SEED_DEMO'):
        seed_tx = store.begin()
        try:
            seed_data(seed_tx)
            seed_tx.commit()
        finally:
            seed_tx.close()
    reset_serializer = URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='roam-password-reset')
    login_attempts = defaultdict(list)
    upload_dir = Path(app.config['UPLOAD_DIR']) if app.config.get('UPLOAD_DIR') else ROOT / 'backend' / 'instance' / 'uploads'
    upload_dir.mkdir(parents=True, exist_ok=True)
    kyc_dir = Path(app.config['KYC_UPLOAD_DIR']) if app.config.get('KYC_UPLOAD_DIR') else ROOT / 'backend' / 'instance' / 'kyc'
    kyc_dir.mkdir(parents=True, exist_ok=True)

    @app.before_request
    def prepare_request():
        g.tx = store.begin()
        if request.path.startswith('/api/') and request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            expected = session.get('csrf', '')
            received = request.headers.get('X-CSRF-Token', '')
            if not expected or not received or not hmac.compare_digest(expected, received):
                abort(403, description='Your session expired. Please refresh and try again.')
            # SQLite ignores FOR UPDATE. An immediate write lock serializes all booking,
            # vehicle and maintenance mutations; other backends lock per record/transaction.
            if store.provider == 'sql' and app.config['DATABASE_URL'].startswith('sqlite'):
                g.tx.begin_immediate()
        # Expire abandoned 15-minute checkout holds. In a mutating request the
        # changes stay in the same transaction as the operation and its lock.
        if request.path.startswith('/api/') and request.path != '/api/health':
            stale = g.tx.expired_pending_holds(local_now())
            for booking in stale:
                cancel_booking(g.tx, booking)
            if stale and request.method == 'GET':
                g.tx.commit()

    @app.teardown_request
    def close_db(exc):
        tx = g.pop('tx', None)
        if tx:
            if exc:
                tx.rollback()
            tx.close()

    @app.after_request
    def secure_headers(resp):
        resp.headers['X-Content-Type-Options'] = 'nosniff'
        resp.headers['Referrer-Policy'] = 'same-origin'
        ancestors = app.config['FRAME_ANCESTORS'] or ("'self'" if app.config['APP_ENV'] == 'production' else '*')
        if ancestors == "'self'":
            resp.headers['X-Frame-Options'] = 'SAMEORIGIN'
        else:
            # An explicit allow-list replaces X-Frame-Options; browsers honour frame-ancestors.
            resp.headers['Content-Security-Policy'] = f"frame-ancestors {ancestors}"
        if request.path.startswith('/api/'):
            resp.headers['Cache-Control'] = 'no-store'
        return resp

    @app.errorhandler(HTTPException)
    def http_error(err):
        if request.path.startswith('/api/'):
            return jsonify(error=err.description), err.code
        return err

    @app.errorhandler(IntegrityError)
    def integrity_error(err):
        if hasattr(g, 'tx'):
            g.tx.rollback()
        return jsonify(error='This record conflicts with existing data. Please check your entries.'), 409

    @app.errorhandler(ConflictError)
    def conflict_error(err):
        if hasattr(g, 'tx'):
            g.tx.rollback()
        return jsonify(error=str(err) or 'This record conflicts with existing data. Please check your entries.'), 409

    @app.errorhandler(NotFoundError)
    def not_found_error(err):
        return jsonify(error=str(err) or 'Not found.'), 404

    @app.errorhandler(413)
    def too_large(err):
        return jsonify(error='Upload is too large. The limit is 5 MB.'), 413

    @app.get('/api/health')
    def health():
        return jsonify(ok=True, database=store.label)

    @app.get('/api/session')
    def get_session():
        if not session.get('csrf'):
            session['csrf'] = secrets.token_urlsafe(32)
        u = current_user(g.tx)
        if u:
            remind_about_license_expiry(g.tx, u)
        return jsonify(user=serialize_user(g.tx, u) if u else None, csrf=session['csrf'], payment_mode=app.config['PAYMENT_MODE'])

    @app.post('/api/auth/register')
    def register():
        data = json_data()
        name = text(data.get('name'), 'Name', 100, 2)
        email = email_address(data.get('email'))
        password = password_value(data.get('password'))
        phone = text(data.get('phone', ''), 'Phone', 24, 0)
        if g.tx.get_user_by_email(email):
            abort(409, description='An account with that email already exists.')
        user = g.tx.create_user(name=name, email=email, password_hash=generate_password_hash(password), role='customer', created_at=local_now())
        g.tx.create_customer(user_id=user.id, phone=phone, license_number='')
        notify(g.tx, user.id, 'Welcome to Roam', 'Your account is ready. Your next journey starts here.')
        establish_session(g.tx, user)
        return jsonify(user=serialize_user(g.tx, user), csrf=session['csrf']), 201

    @app.post('/api/auth/login')
    def login():
        data = json_data()
        email = email_address(data.get('email'))
        password = data.get('password', '')
        # Simple process-local rate limiting is a demo safeguard; use a shared limiter in production.
        key = (request.remote_addr or 'unknown', email)
        now = local_now()
        login_attempts[key] = [t for t in login_attempts[key] if t > now - timedelta(minutes=15)]
        if len(login_attempts[key]) >= 10:
            abort(429, description='Too many attempts. Please try again in 15 minutes.')
        user = g.tx.get_user_by_email(email)
        if not user or not isinstance(password, str) or len(password) > 128 or not check_password_hash(user.password_hash, password) or not user.active:
            login_attempts[key].append(now)
            abort(401, description='Incorrect email or password, or account is disabled.')
        login_attempts.pop(key, None)
        establish_session(g.tx, user)
        return jsonify(user=serialize_user(g.tx, user), csrf=session['csrf'])

    @app.post('/api/auth/logout')
    def logout():
        token = session.get('auth_token')
        if isinstance(token, str):
            g.tx.delete_session_by_hash(hashlib.sha256(token.encode()).hexdigest())
            g.tx.commit()
        session.clear()
        session['csrf'] = secrets.token_urlsafe(32)
        return jsonify(ok=True, csrf=session['csrf'])

    @app.post('/api/auth/forgot')
    def forgot():
        data = json_data()
        email = email_address(data.get('email'))
        key = ('forgot', request.remote_addr or 'unknown')
        now = local_now()
        login_attempts[key] = [t for t in login_attempts[key] if t > now - timedelta(minutes=15)]
        if len(login_attempts[key]) >= 5:
            abort(429, description='Too many reset requests. Please try again in 15 minutes.')
        login_attempts[key].append(now)
        u = g.tx.get_user_by_email(email)
        if u and not u.active:
            u = None
        response = {'message': 'If an account exists for that email, a reset link has been sent.'}
        if u:
            fingerprint = hashlib.sha256(u.password_hash.encode()).hexdigest()[:20]
            token = reset_serializer.dumps({'id': u.id, 'fingerprint': fingerprint})
            link = f"{app.config['PUBLIC_BASE_URL']}/reset-password?token={urlquote(token)}"
            if app.config['SHOW_RESET_LINK']:
                response['demo_reset_link'] = link
            elif os.environ.get('SMTP_HOST') and os.environ.get('SMTP_FROM'):
                msg = EmailMessage()
                msg['Subject'] = 'Reset your Roam password'
                msg['From'] = os.environ['SMTP_FROM']
                msg['To'] = u.email
                msg.set_content(f'Use this link within one hour to reset your password:\n\n{link}\n\nIf you did not request this, ignore this email.')
                try:
                    with smtplib.SMTP(os.environ['SMTP_HOST'], int(os.environ.get('SMTP_PORT', '587')), timeout=10) as smtp:
                        smtp.starttls()
                        if os.environ.get('SMTP_USERNAME'):
                            smtp.login(os.environ['SMTP_USERNAME'], os.environ.get('SMTP_PASSWORD', ''))
                        smtp.send_message(msg)
                except (OSError, smtplib.SMTPException):
                    app.logger.exception('Reset email could not be sent')
        return jsonify(response)

    @app.post('/api/auth/reset')
    def reset_password():
        data = json_data()
        token = text(data.get('token'), 'Reset token', 2048)
        password = password_value(data.get('password'))
        try:
            payload = reset_serializer.loads(token, max_age=3600)
        except (BadSignature, SignatureExpired):
            abort(400, description='This reset link is invalid or has expired.')
        u = g.tx.get_user(payload.get('id'))
        if not u or not u.active or not hmac.compare_digest(payload.get('fingerprint', ''), hashlib.sha256(u.password_hash.encode()).hexdigest()[:20]):
            abort(400, description='This reset link is invalid or has already been used.')
        u.password_hash = generate_password_hash(password)
        g.tx.save(u)
        g.tx.delete_sessions_for_user(u.id)
        g.tx.commit()
        return jsonify(message='Password updated. You can now log in.')

    @app.put('/api/profile')
    @require()
    def update_profile():
        data = json_data()
        g.user.name = text(data.get('name'), 'Name', 100, 2)
        g.tx.save(g.user)
        c = g.tx.get_customer_by_user_id(g.user.id)
        if c:
            c.phone = text(data.get('phone', ''), 'Phone', 24, 0)
            g.tx.save(c)
        if data.get('new_password'):
            current_password = data.get('current_password', '')
            if not isinstance(current_password, str) or len(current_password) > 128 or not check_password_hash(g.user.password_hash, current_password):
                abort(400, description='Current password is incorrect.')
            g.user.password_hash = generate_password_hash(password_value(data['new_password']))
            g.tx.save(g.user)
            current_digest = hashlib.sha256(session['auth_token'].encode()).hexdigest()
            g.tx.delete_sessions_for_user(g.user.id, except_token_hash=current_digest)
        g.tx.commit()
        return jsonify(user=serialize_user(g.tx, g.user))

    def private_kyc_document(customer):
        if not customer or not customer.license_document:
            abort(404, description='Licence document not found.')
        filename = customer.license_document
        if Path(filename).name != filename:
            abort(404, description='Licence document not found.')
        path = kyc_dir / filename
        if not path.is_file():
            abort(404, description='Licence document not found.')
        mimetype = 'application/pdf' if filename.lower().endswith('.pdf') else 'image/jpeg'
        # Re-encoded images are safe to preview. PDFs download instead of opening
        # active document content in the application's origin.
        return send_file(path, mimetype=mimetype, as_attachment=mimetype == 'application/pdf',
                         download_name='driving-licence' + Path(filename).suffix)

    @app.get('/api/kyc/document')
    @require('customer')
    def my_kyc_document():
        customer = g.tx.get_customer_by_user_id(g.user.id)
        return private_kyc_document(customer)

    @app.post('/api/kyc')
    @require('customer')
    def submit_kyc():
        customer = g.tx.get_customer_by_user_id(g.user.id)
        if not customer:
            abort(404, description='Customer profile not found.')
        number = text(request.form.get('license_number'), 'Driving licence number', 50, 5).upper()
        try:
            expiry = date.fromisoformat(request.form.get('license_expiry', ''))
        except (TypeError, ValueError):
            abort(400, description='Enter a valid licence expiry date.')
        if expiry <= local_now().date():
            abort(400, description='Your driving licence must have a future expiry date.')
        file = request.files.get('document')
        if not file or not file.filename:
            abort(400, description='Select a JPG, PNG, WebP, or PDF licence document.')
        new_name = None
        try:
            header = file.stream.read(5)
            file.stream.seek(0)
            if header == b'%PDF-':
                new_name = secrets.token_hex(16) + '.pdf'
                file.save(kyc_dir / new_name)
            else:
                Image.MAX_IMAGE_PIXELS = 24_000_000
                image = Image.open(file.stream)
                image.verify()
                file.stream.seek(0)
                image = Image.open(file.stream)
                if image.format not in ('JPEG', 'PNG', 'WEBP'):
                    abort(400, description='Only JPG, PNG, WebP, and PDF documents are supported.')
                image = ImageOps.exif_transpose(image).convert('RGB')
                image.thumbnail((2200, 2200))
                new_name = secrets.token_hex(16) + '.jpg'
                image.save(kyc_dir / new_name, 'JPEG', quality=88, optimize=True)
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
            if new_name:
                (kyc_dir / new_name).unlink(missing_ok=True)
            abort(400, description='That file is not a valid licence image or PDF.')
        old_document = customer.license_document
        customer.license_number = number
        customer.license_expiry = expiry
        customer.license_document = new_name
        customer.kyc_status = 'Pending'
        customer.kyc_rejection_reason = ''
        customer.kyc_submitted_at = local_now()
        customer.kyc_reviewed_at = None
        customer.kyc_reviewed_by = None
        customer.kyc_reminder_sent_at = None
        g.tx.save(customer)
        for admin in g.tx.list_users_by_role('admin'):
            if admin.active:
                notify(g.tx, admin.id, 'Licence ready for review', f'{g.user.name} submitted a driving licence for KYC verification.')
        notify(g.tx, g.user.id, 'Licence submitted', 'Your driving licence is pending administrator review. We will notify you after verification.')
        g.tx.commit()
        if old_document and old_document != new_name and Path(old_document).name == old_document:
            (kyc_dir / old_document).unlink(missing_ok=True)
        return jsonify(message='Licence submitted for verification.', user=serialize_user(g.tx, g.user)), 201

    @app.get('/api/categories')
    def categories():
        counts = {}
        for v in g.tx.list_vehicles():
            if not v.is_deleted:
                counts[str(v.category_id)] = counts.get(str(v.category_id), 0) + 1
        items = []
        for c in g.tx.list_categories():
            items.append(dict(id=c.id, name=c.name, slug=c.slug, count=counts.get(str(c.id), 0)))
        return jsonify(items)

    @app.get('/api/branches')
    def branches():
        return jsonify([dict(id=b.id, name=b.name, city=b.city, address=b.address) for b in g.tx.list_branches()])

    @app.get('/api/vehicles')
    def vehicle_list():
        activate_due_maintenance(g.tx)
        vehicles = [v for v in g.tx.list_vehicles() if not v.is_deleted]
        category = request.args.get('category', '').strip().lower()
        if category and category != 'all':
            slug_by_id = {str(c.id): c.slug for c in g.tx.list_categories()}
            # "Cars" groups all non-bike categories while keeping bikes separate.
            if category == 'cars':
                vehicles = [v for v in vehicles if slug_by_id.get(str(v.category_id)) not in (None, 'bike')]
            else:
                vehicles = [v for v in vehicles if slug_by_id.get(str(v.category_id)) == category]
        keyword = request.args.get('q', '').strip()[:100]
        if keyword:
            term = keyword.lower()
            vehicles = [v for v in vehicles
                        if term in v.brand.lower() or term in v.model.lower()
                        or term in f"{v.brand} {v.model}".lower()]
        branch = request.args.get('branch', '').strip()
        if branch:
            try:
                branch = str(int(branch))
            except ValueError:
                abort(400, description='Invalid location.')
            vehicles = [v for v in vehicles if str(v.branch_id) == branch]
        city = request.args.get('city', '').strip()
        if city:
            branch_by_id = {str(b.id): b for b in g.tx.list_branches()}
            vehicles = [v for v in vehicles
                        if str(v.branch_id) in branch_by_id and city.lower() in branch_by_id[str(v.branch_id)].city.lower()]
        if request.args.get('min_price'):
            minimum = parse_money(request.args['min_price'], 'minimum price')
            vehicles = [v for v in vehicles if v.daily_rate >= minimum]
        if request.args.get('max_price'):
            maximum = parse_money(request.args['max_price'], 'maximum price')
            vehicles = [v for v in vehicles if v.daily_rate <= maximum]
        if request.args.get('featured') == 'true':
            vehicles = [v for v in vehicles if v.featured]
        vehicles = g.tx.sorted_by_id(vehicles)
        sort = request.args.get('sort', 'featured')
        if sort == 'price_asc':
            vehicles = sorted(vehicles, key=lambda v: v.daily_rate)
        elif sort == 'price_desc':
            vehicles = sorted(vehicles, key=lambda v: v.daily_rate, reverse=True)
        elif sort == 'name':
            vehicles = sorted(vehicles, key=lambda v: (v.brand, v.model))
        else:
            vehicles = sorted(vehicles, key=lambda v: not v.featured)
        start = request.args.get('pickup_at')
        end = request.args.get('return_at')
        if bool(start) != bool(end):
            abort(400, description='Select both pickup and return dates.')
        if start:
            start, end = validate_period({'pickup_at': start, 'return_at': end})
            vehicles = [v for v in vehicles if availability(g.tx, v, start, end)[0]]
        elif request.args.get('available') == 'true':
            # Without dates, show vehicles available for immediate pickup.
            now = local_now()
            vehicles = [v for v in vehicles if availability(g.tx, v, now, now + timedelta(days=1))[0]]
        return jsonify([serialize_vehicle(g.tx, v) for v in vehicles])

    @app.get('/api/vehicles/<vehicle_id>')
    def vehicle_details(vehicle_id):
        activate_due_maintenance(g.tx)
        v = g.tx.get_vehicle(vehicle_id)
        if not v or v.is_deleted:
            abort(404, description='Vehicle not found.')
        out = serialize_vehicle(g.tx, v)
        reviews = g.tx.reviews_for_vehicle(v.id)
        out['reviews'] = []
        for r in reviews:
            reviewer = g.tx.get_user(r.user_id)
            out['reviews'].append(dict(id=r.id, rating=r.rating, comment=r.comment,
                                       name=reviewer.name if reviewer else '', created_at=r.created_at.isoformat()))
        return jsonify(out)

    @app.get('/api/reviews')
    def reviews():
        result = []
        for r in g.tx.recent_reviews(8):
            reviewer = g.tx.get_user(r.user_id)
            vehicle = g.tx.get_vehicle(r.vehicle_id)
            result.append(dict(id=r.id, rating=r.rating, comment=r.comment,
                               name=reviewer.name if reviewer else '',
                               vehicle=f"{vehicle.brand} {vehicle.model}" if vehicle else '',
                               created_at=r.created_at.isoformat()))
        return jsonify(result)

    @app.post('/api/contact')
    def contact():
        d = json_data()
        g.tx.create_contact(name=text(d.get('name'), 'Name', 100, 2), email=email_address(d.get('email')),
                            subject=text(d.get('subject'), 'Subject', 150, 2),
                            message=text(d.get('message'), 'Message', 4000, 10), created_at=local_now())
        g.tx.commit()
        return jsonify(message='Thanks for reaching out. Your message has been received.'), 201

    @app.post('/api/quote')
    def get_quote():
        activate_due_maintenance(g.tx)
        d = json_data()
        vehicle_id = parse_id(d.get('vehicle_id'), 'Choose a vehicle.')
        v = g.tx.get_vehicle(vehicle_id)
        if not v or v.is_deleted:
            abort(404, description='Vehicle not found.')
        start, end = validate_period(d)
        amounts = quote_for(v, start, end, d.get('with_driver', False))
        available, reason = availability(g.tx, v, start, end)
        return jsonify({**{k: float(x) if isinstance(x, Decimal) else x for k, x in amounts.items()},
                        'available': available, 'message': reason, 'requires_kyc': not amounts['with_driver']})

    @app.post('/api/bookings')
    @require('customer')
    def create_booking():
        d = json_data()
        vehicle_id = parse_id(d.get('vehicle_id'), 'Choose a vehicle.')
        start, end = validate_period(d)
        activate_due_maintenance(g.tx, commit=False)
        v = g.tx.get_vehicle(vehicle_id)
        if not v or v.is_deleted:
            abort(404, description='Vehicle not found.')
        amounts = quote_for(v, start, end, d.get('with_driver', False))
        ok, reason = availability(g.tx, v, start, end)
        if not ok:
            abort(409, description=reason)
        if not amounts['with_driver']:
            ensure_self_drive_eligible(g.tx, g.user, end)
        pickup = text(d.get('pickup_location'), 'Pickup location', 180, 2)
        ret = text(d.get('return_location'), 'Return location', 180, 2)
        # Atomic check-and-insert: a row lock on SQL, a Firestore transaction
        # on Firebase -- concurrent requests cannot double-book the vehicle.
        b = g.tx.create_booking_atomic(
            vehicle_id=v.id, user_id=g.user.id, amounts=amounts, start=start, end=end,
            pickup_location=pickup, return_location=ret, created_at=local_now(),
            hold_expires_at=local_now() + timedelta(minutes=15))
        service = 'with a driver' if b.with_driver else 'self-drive'
        notify(g.tx, g.user.id, 'Your booking is reserved', f'Booking {booking_reference(b)} ({service}) is awaiting payment.')
        g.tx.commit()
        return jsonify(booking=serialize_booking(g.tx, b)), 201

    @app.get('/api/bookings')
    @require('customer')
    def my_bookings():
        items = g.tx.list_bookings_by_user(g.user.id)
        return jsonify([serialize_booking(g.tx, b) for b in items])

    @app.get('/api/bookings/<booking_id>')
    @require()
    def booking_detail(booking_id):
        b = g.tx.get_booking(booking_id)
        if not b or (g.user.role == 'customer' and not same_id(b.user_id, g.user.id)):
            abort(404, description='Booking not found.')
        return jsonify(serialize_booking(g.tx, b, include_user=g.user.role != 'customer'))

    @app.post('/api/bookings/<booking_id>/cancel')
    @require('customer')
    def cancel(booking_id):
        b = g.tx.get_for_update('bookings', booking_id)
        if not b or not same_id(b.user_id, g.user.id):
            abort(404, description='Booking not found.')
        if b.status not in ('Pending', 'Confirmed'):
            abort(400, description='This booking cannot be cancelled.')
        if b.pickup_at - local_now() < timedelta(hours=24):
            abort(400, description='Bookings can be cancelled up to 24 hours before pickup. Please contact support.')
        msg = cancel_booking(g.tx, b)
        g.tx.commit()
        return jsonify(message=msg, booking=serialize_booking(g.tx, b))

    @app.post('/api/bookings/<booking_id>/payment')
    @require('customer')
    def pay(booking_id):
        d = json_data()
        method = d.get('method')
        if method not in ('UPI', 'Card', 'Cash', 'Net banking'):
            abort(400, description='Choose a valid payment method.')
        b = g.tx.get_for_update('bookings', booking_id)
        if not b or not same_id(b.user_id, g.user.id):
            abort(404, description='Booking not found.')
        if b.status in ('Cancelled', 'Rejected'):
            abort(400, description='This booking is no longer payable.')
        if b.status == 'Pending' and not b.with_driver:
            ensure_self_drive_eligible(g.tx, g.user, b.return_at)
        p = g.tx.outstanding_payment(b.id)
        if p:
            p = g.tx.get_for_update('payments', p.id) or p
        if not p:
            abort(400, description='There is no outstanding payment for this booking.')
        p.method = method
        p.status = 'Pending'
        g.tx.save(p)
        if method == 'Cash':
            p.provider = 'cash'
            p.reference = payment_reference('CASH', p)
            g.tx.save(p)
            if b.status == 'Pending':
                b.status = 'Confirmed'
                b.hold_expires_at = None
                g.tx.save(b)
            notify(g.tx, b.user_id, 'Booking confirmed', f'{booking_reference(b)} is confirmed. Your cash payment is pending.')
            g.tx.commit()
            return jsonify(message='Cash payment is pending. Please pay the team in person.', booking=serialize_booking(g.tx, b))
        mode = app.config['PAYMENT_MODE']
        if mode == 'mock':
            p.provider = 'mock'
            p.status = 'Paid'
            p.paid_at = local_now()
            p.reference = 'TEST-' + secrets.token_hex(5).upper()
            g.tx.save(p)
            if b.status == 'Pending':
                b.status = 'Confirmed'
                b.hold_expires_at = None
                g.tx.save(b)
            notify(g.tx, b.user_id, 'Booking confirmed', f'{booking_reference(b)} is confirmed. Your test payment was recorded.')
            g.tx.commit()
            return jsonify(message='Test payment successful. No real money was charged.', booking=serialize_booking(g.tx, b))
        if mode != 'razorpay_test':
            abort(503, description='Payments are not configured. Please contact support.')
        key = app.config['RAZORPAY_KEY_ID']
        secret = app.config['RAZORPAY_KEY_SECRET']
        if not key.startswith('rzp_test_') or not secret:
            abort(503, description='A Razorpay test key and secret must be configured. Live keys are not accepted.')
        # Reuse the same order until it is paid, preventing accidental duplicate orders.
        if not p.gateway_order_id:
            try:
                response = requests.post('https://api.razorpay.com/v1/orders', auth=(key, secret),
                                         json={'amount': int(p.amount * 100), 'currency': 'INR',
                                               'receipt': f'roam-{str(b.id)[:12]}-{str(p.id)[:8]}'}, timeout=10)
                if not response.ok:
                    raise requests.RequestException('Gateway rejected the order')
                p.gateway_order_id = response.json()['id']
            except (requests.RequestException, ValueError, KeyError):
                abort(502, description='Could not create a test payment order. Please try again.')
        p.provider = 'razorpay_test'
        g.tx.save(p)
        g.tx.commit()
        return jsonify(checkout={'key': key, 'amount': int(p.amount * 100), 'currency': 'INR', 'order_id': p.gateway_order_id,
                                 'name': 'Roam Rentals', 'description': f'Booking {booking_reference(b)}', 'payment_id': p.id,
                                 'prefill': {'name': g.user.name, 'email': g.user.email}})

    @app.post('/api/payments/<payment_id>/verify')
    @require('customer')
    def verify_payment(payment_id):
        d = json_data()
        p = g.tx.get_for_update('payments', payment_id)
        b = g.tx.get_booking(p.booking_id) if p else None
        if not p or not b or not same_id(b.user_id, g.user.id):
            abort(404, description='Payment not found.')
        if p.status == 'Paid':
            return jsonify(message='Payment already confirmed.', booking=serialize_booking(g.tx, b))
        order = d.get('razorpay_order_id', '')
        payment_id_gateway = d.get('razorpay_payment_id', '')
        signature = d.get('razorpay_signature', '')
        if p.provider != 'razorpay_test' or not p.gateway_order_id or order != p.gateway_order_id or not isinstance(payment_id_gateway, str) or not re.fullmatch(r'pay_[A-Za-z0-9]{1,90}', payment_id_gateway) or not isinstance(signature, str):
            abort(400, description='Payment verification failed.')
        expected = hmac.new(app.config['RAZORPAY_KEY_SECRET'].encode(), f'{order}|{payment_id_gateway}'.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            abort(400, description='Payment verification failed.')
        if b.status in ('Cancelled', 'Rejected'):
            abort(409, description='This booking was cancelled; contact support for a refund.')
        # A valid checkout signature alone does not prove capture. Fetch the payment
        # using server credentials and verify its order, amount, currency and status.
        key = app.config['RAZORPAY_KEY_ID']
        secret = app.config['RAZORPAY_KEY_SECRET']
        if not key.startswith('rzp_test_') or not secret:
            abort(503, description='Razorpay test credentials are not configured.')
        try:
            response = requests.get(f'https://api.razorpay.com/v1/payments/{payment_id_gateway}', auth=(key, secret), timeout=10)
            if not response.ok:
                raise requests.RequestException('Payment lookup failed')
            gateway = response.json()
            if gateway.get('id') != payment_id_gateway or gateway.get('order_id') != order or gateway.get('amount') != int(p.amount * 100) or gateway.get('currency') != 'INR':
                abort(400, description='Gateway payment details do not match this booking.')
            if gateway.get('status') != 'captured':
                abort(409, description='The test payment is not captured yet. Please contact support to reconcile it.')
        except (requests.RequestException, ValueError, KeyError):
            abort(502, description='Could not verify the payment with the test gateway.')
        p.status = 'Paid'
        p.gateway_payment_id = payment_id_gateway
        p.reference = payment_id_gateway
        p.paid_at = local_now()
        g.tx.save(p)
        if b.status == 'Pending':
            b.status = 'Confirmed'
            b.hold_expires_at = None
            g.tx.save(b)
        notify(g.tx, b.user_id, 'Booking confirmed', f'Your test payment for {booking_reference(b)} was verified.')
        g.tx.commit()
        return jsonify(message='Test payment verified.', booking=serialize_booking(g.tx, b))

    @app.get('/api/bookings/<booking_id>/receipt')
    @require()
    def receipt(booking_id):
        b = g.tx.get_booking(booking_id)
        if not b or (g.user.role == 'customer' and not same_id(b.user_id, g.user.id)):
            abort(404, description='Booking not found.')
        v = g.tx.get_vehicle(b.vehicle_id)
        user = g.tx.get_user(b.user_id)
        payments = g.tx.payments_by_booking(b.id)
        buffer = io.BytesIO()
        pdf = canvas.Canvas(buffer, pagesize=A4)
        pdf.setFillColorRGB(.09, .20, .38)
        pdf.setFont('Helvetica-Bold', 24)
        pdf.drawString(48, 790, 'roam.')
        pdf.setFont('Helvetica', 10)
        pdf.drawString(48, 770, 'RENTAL RECEIPT / BOOKING SUMMARY')
        pdf.setFillColorRGB(.12, .15, .21)
        pdf.setFont('Helvetica-Bold', 16)
        pdf.drawString(48, 728, f'Booking {booking_reference(b)}')
        pdf.setFont('Helvetica', 11)
        y = 700
        rows = [('Customer', user.name), ('Vehicle', f'{v.brand} {v.model}'), ('Rental type', 'With driver' if b.with_driver else 'Self-drive'), ('Pickup', b.pickup_at.strftime('%d %b %Y, %I:%M %p')), ('Return', b.return_at.strftime('%d %b %Y, %I:%M %p')), ('Status', b.status), ('Vehicle rental', f'INR {b.rental_amount:,.2f}'), ('Driver charge', f'INR {b.driver_amount:,.2f}'), ('Service fee', f'INR {b.service_fee:,.2f}'), ('GST', f'INR {b.tax:,.2f}'), ('Late / additional charges', f'INR {b.late_fee + b.extra_charge:,.2f}'), ('Total', f'INR {b.total:,.2f}')]
        for label, value in rows:
            pdf.drawString(48, y, label)
            pdf.drawRightString(545, y, value)
            y -= 25
        y -= 15
        pdf.setFont('Helvetica-Bold', 12)
        pdf.drawString(48, y, 'Payment history')
        y -= 23
        pdf.setFont('Helvetica', 10)
        for p in payments:
            pdf.drawString(48, y, f'{p.method or "Not selected"}  /  {p.provider or "Pending"}  /  {p.status}')
            pdf.drawRightString(545, y, f'INR {p.amount:,.2f}')
            y -= 20
        pdf.setFont('Helvetica', 9)
        pdf.drawString(48, 60, 'Demo receipt. Test payments do not represent real charges.')
        pdf.showPage()
        pdf.save()
        buffer.seek(0)
        return send_file(buffer, mimetype='application/pdf', as_attachment=True, download_name=f'roam-receipt-{booking_reference(b)}.pdf')

    @app.post('/api/bookings/<booking_id>/review')
    @require('customer')
    def add_review(booking_id):
        b = g.tx.get_booking(booking_id)
        if not b or not same_id(b.user_id, g.user.id):
            abort(404, description='Booking not found.')
        if b.status != 'Completed':
            abort(400, description='Reviews are available after your trip is completed.')
        if g.tx.get_review_by_booking(b.id):
            abort(409, description='You have already reviewed this trip.')
        d = json_data()
        try:
            rating = int(d.get('rating'))
        except (ValueError, TypeError):
            abort(400, description='Select a rating from 1 to 5.')
        if rating < 1 or rating > 5:
            abort(400, description='Select a rating from 1 to 5.')
        g.tx.create_review(booking_id=b.id, user_id=g.user.id, vehicle_id=b.vehicle_id, rating=rating,
                           comment=text(d.get('comment'), 'Review', 600, 5), created_at=local_now())
        g.tx.commit()
        return jsonify(message='Thank you for sharing your experience.'), 201

    @app.get('/api/notifications')
    @require()
    def notifications():
        items = [dict(id=n.id, title=n.title, message=n.message, is_read=n.is_read, created_at=n.created_at.isoformat(), dynamic=False)
                 for n in g.tx.notifications_for_user(g.user.id, 40)]
        if g.user.role == 'customer':
            for b in g.tx.list_bookings_by_user(g.user.id):
                if b.status != 'Active':
                    continue
                delta = b.return_at - local_now()
                if delta <= timedelta(hours=24):
                    items.insert(0, dict(id=f'return-{b.id}', title='Return overdue' if delta.total_seconds() < 0 else 'Return coming up',
                                         message=f'Booking {booking_reference(b)} is due back {b.return_at.strftime("%d %b at %I:%M %p")}.', is_read=False, created_at=local_now().isoformat(), dynamic=True))
        else:
            overdue = len(g.tx.active_overdue_bookings(local_now()))
            if overdue:
                items.insert(0, dict(id='overdue', title='Overdue returns', message=f'{overdue} rental(s) need your attention.', is_read=False, created_at=local_now().isoformat(), dynamic=True))
        return jsonify(items)

    @app.patch('/api/notifications/<notification_id>')
    @require()
    def mark_notification(notification_id):
        n = g.tx.get_notification(notification_id)
        if not n or not same_id(n.user_id, g.user.id):
            abort(404, description='Notification not found.')
        n.is_read = True
        g.tx.save(n)
        g.tx.commit()
        return jsonify(ok=True)

    @app.get('/api/admin/summary')
    @require('admin', 'staff')
    def admin_summary():
        activate_due_maintenance(g.tx)
        now = local_now()
        total_vehicles = sum(1 for v in g.tx.list_vehicles() if not v.is_deleted)
        customers = g.tx.count_users(role='customer') if g.user.role == 'admin' else None
        active = g.tx.count_bookings(status='Active')
        overdue = len(g.tx.active_overdue_bookings(now))
        paid_payments = g.tx.paid_payments() if g.user.role == 'admin' else []
        revenue = sum((p.amount for p in paid_payments), Decimal('0')) if g.user.role == 'admin' else None
        all_payments = [p for p in paid_payments if p.paid_at is not None]
        chart = []
        for i in (range(5, -1, -1) if g.user.role == 'admin' else []):
            month_index = now.year * 12 + now.month - 1 - i
            year = month_index // 12
            month = month_index % 12 + 1
            value = sum((p.amount for p in all_payments if p.paid_at.year == year and p.paid_at.month == month), Decimal('0'))
            chart.append(dict(label=datetime(year, month, 1).strftime('%b'), value=float(value)))
        status_counts = {status: g.tx.count_bookings(status=status) for status in ('Pending', 'Confirmed', 'Active', 'Completed', 'Cancelled', 'Rejected')}
        recent = g.tx.recent_bookings(6)
        return jsonify(metrics=dict(vehicles=total_vehicles, customers=customers, active_rentals=active,
                                    revenue=float(revenue) if revenue is not None else None, overdue=overdue),
                       revenue_chart=chart, booking_counts=status_counts,
                       recent=[serialize_booking(g.tx, b, True) for b in recent])

    def vehicle_fields_from(d):
        fields = {}
        fields['brand'] = text(d.get('brand'), 'Brand', 80, 1)
        fields['model'] = text(d.get('model'), 'Model', 100, 1)
        fields['registration'] = text(d.get('registration'), 'Registration number', 32, 3).upper()
        try:
            category_id = parse_id(d.get('category_id'), 'Choose a category and location and enter a valid year and seating capacity.')
            branch_id = parse_id(d.get('branch_id'), 'Choose a category and location and enter a valid year and seating capacity.')
            year = int(d.get('year'))
            seats = int(d.get('seats'))
        except (TypeError, ValueError):
            abort(400, description='Choose a category and location and enter a valid year and seating capacity.')
        category = g.tx.get_category(category_id)
        branch = g.tx.get_branch(branch_id)
        if not category or not branch:
            abort(400, description='Invalid category or location.')
        if not (1990 <= year <= local_now().year + 1) or not (1 <= seats <= 60):
            abort(400, description='Enter a valid vehicle year and seating capacity.')
        fields['category_id'] = category.id
        fields['branch_id'] = branch.id
        fields['year'] = year
        fields['seats'] = seats
        fields['daily_rate'] = parse_money(d.get('daily_rate'), 'daily rate', Decimal('0.01'))
        driver_available = d.get('driver_available', False)
        if not isinstance(driver_available, bool):
            abort(400, description='Choose whether a driver is available for this vehicle.')
        fields['driver_available'] = driver_available
        fields['driver_daily_rate'] = parse_money(d.get('driver_daily_rate', 0), 'driver daily rate')
        if category.slug == 'bike' and fields['driver_available']:
            abort(400, description='Driver add-ons are only available for cars, not bikes.')
        if fields['driver_available'] and fields['driver_daily_rate'] <= 0:
            abort(400, description='Enter a driver daily rate greater than zero.')
        if not fields['driver_available']:
            fields['driver_daily_rate'] = Decimal('0.00')
        fuel_type = d.get('fuel_type')
        transmission = d.get('transmission')
        if fuel_type not in ('Petrol', 'Diesel', 'Electric', 'CNG', 'Hybrid'):
            abort(400, description='Select a valid fuel type.')
        if transmission not in ('Manual', 'Automatic'):
            abort(400, description='Select a valid transmission.')
        fields['fuel_type'] = fuel_type
        fields['transmission'] = transmission
        image = d.get('image_url', '/images/car-suv.jpg')
        if not isinstance(image, str) or len(image) > 255 or not (image.startswith('/images/') or image.startswith('/uploads/') or image.startswith('https://')) or '..' in image:
            abort(400, description='Choose a valid uploaded or demo image.')
        fields['image_url'] = image
        fields['description'] = text(d.get('description', ''), 'Description', 2000, 0)
        fields['featured'] = d.get('featured') is True
        return fields

    @app.get('/api/admin/vehicles')
    @require('admin', 'staff')
    def admin_vehicles():
        activate_due_maintenance(g.tx)
        vehicles = [v for v in g.tx.list_vehicles() if not v.is_deleted]
        return jsonify([serialize_vehicle(g.tx, v) for v in g.tx.sorted_by_id(vehicles)])

    @app.post('/api/admin/vehicles')
    @require('admin')
    def admin_add_vehicle():
        fields = vehicle_fields_from(json_data())
        if g.tx.vehicle_registration_taken(fields['registration']):
            abort(409, description='A vehicle with that registration number already exists.')
        fields.update(status='Available', created_at=local_now(), is_deleted=False)
        v = g.tx.create_vehicle(**fields)
        g.tx.commit()
        return jsonify(vehicle=serialize_vehicle(g.tx, v), message='Vehicle added to your fleet.'), 201

    @app.put('/api/admin/vehicles/<vehicle_id>')
    @require('admin')
    def admin_edit_vehicle(vehicle_id):
        v = g.tx.get_for_update('vehicles', vehicle_id)
        if not v or v.is_deleted:
            abort(404, description='Vehicle not found.')
        fields = vehicle_fields_from(json_data())
        if g.tx.vehicle_registration_taken(fields['registration'], exclude_id=v.id):
            abort(409, description='A vehicle with that registration number already exists.')
        for key, value in fields.items():
            setattr(v, key, value)
        g.tx.save(v)
        g.tx.commit()
        return jsonify(vehicle=serialize_vehicle(g.tx, v), message='Vehicle updated.')

    @app.delete('/api/admin/vehicles/<vehicle_id>')
    @require('admin')
    def admin_delete_vehicle(vehicle_id):
        v = g.tx.get_for_update('vehicles', vehicle_id)
        if not v or v.is_deleted:
            abort(404, description='Vehicle not found.')
        busy = any(b.status in ACTIVE_BOOKING for b in g.tx.find('bookings', vehicle_id=g.tx.normalize_id(v.id, 'bookings')))
        service = any(m.status in ('Scheduled', 'In progress') for m in g.tx.maintenance_for_vehicle(v.id))
        if busy or service:
            abort(409, description='Resolve active bookings and maintenance before removing this vehicle.')
        v.is_deleted = True
        g.tx.save(v)
        g.tx.commit()
        return jsonify(message='Vehicle removed from the fleet. Historical records were retained.')

    @app.post('/api/admin/uploads')
    @require('admin')
    def upload_image():
        file = request.files.get('image')
        if not file or not file.filename:
            abort(400, description='Select a JPG, PNG, or WebP image.')
        try:
            Image.MAX_IMAGE_PIXELS = 24_000_000
            image = Image.open(file.stream)
            image.verify()
            file.stream.seek(0)
            image = Image.open(file.stream)
            if image.format not in ('JPEG', 'PNG', 'WEBP'):
                abort(400, description='Only JPG, PNG, and WebP images are supported.')
            image = ImageOps.exif_transpose(image).convert('RGB')
            image.thumbnail((2000, 2000))
            name = secrets.token_hex(16) + '.jpg'
            image.save(upload_dir / name, 'JPEG', quality=87, optimize=True)
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
            abort(400, description='That file is not a valid image.')
        return jsonify(url='/uploads/' + name), 201

    @app.get('/uploads/<path:filename>')
    def uploaded_image(filename):
        return send_from_directory(upload_dir, filename)

    @app.get('/api/admin/customers')
    @require('admin')
    def admin_customers():
        users = sorted(g.tx.list_users_by_role('customer'),
                       key=lambda u: (u.created_at or datetime.min), reverse=True)
        result = []
        for u in users:
            item = serialize_user(g.tx, u)
            item['bookings'] = g.tx.count('bookings', user_id=g.tx.normalize_id(u.id, 'bookings'))
            result.append(item)
        return jsonify(result)

    @app.patch('/api/admin/customers/<user_id>')
    @require('admin')
    def admin_customer_status(user_id):
        u = g.tx.get_user(user_id)
        if not u or u.role != 'customer':
            abort(404, description='Customer not found.')
        active = json_data().get('active')
        if not isinstance(active, bool):
            abort(400, description='A valid account status is required.')
        u.active = active
        g.tx.save(u)
        g.tx.commit()
        return jsonify(message='Customer account updated.', user=serialize_user(g.tx, u))

    @app.get('/api/admin/customers/<user_id>/kyc/document')
    @require('admin')
    def admin_kyc_document(user_id):
        customer = g.tx.get_customer_by_user_id(user_id)
        if not customer:
            abort(404, description='Customer not found.')
        return private_kyc_document(customer)

    @app.post('/api/admin/customers/<user_id>/kyc')
    @require('admin')
    def review_kyc(user_id):
        u = g.tx.get_user(user_id)
        customer = g.tx.get_customer_by_user_id(user_id)
        if not u or u.role != 'customer' or not customer:
            abort(404, description='Customer not found.')
        data = json_data()
        decision = data.get('status')
        if decision not in ('Verified', 'Rejected'):
            abort(400, description='Choose Verified or Rejected.')
        if customer.kyc_status != 'Pending' or not customer.license_document:
            abort(400, description='This customer does not have a licence awaiting review.')
        reason = text(data.get('reason', ''), 'Rejection reason', 500, 0)
        if decision == 'Verified':
            if not customer.license_number or not customer.license_expiry or customer.license_expiry <= local_now().date():
                abort(400, description='A valid licence number and future expiry date are required before approval.')
            reason = ''
            message = 'Your driving licence has been verified. You can now book self-drive vehicles for dates covered by its validity.'
        else:
            reason = text(reason, 'Rejection reason', 500, 3)
            message = f'Your driving licence was rejected: {reason} Please submit it again.'
        customer.kyc_status = decision
        customer.kyc_rejection_reason = reason
        customer.kyc_reviewed_at = local_now()
        customer.kyc_reviewed_by = g.user.id
        customer.kyc_reminder_sent_at = None
        g.tx.save(customer)
        notify(g.tx, u.id, f'Licence {decision.lower()}', message)
        g.tx.commit()
        return jsonify(message=f'Customer licence {decision.lower()}.', user=serialize_user(g.tx, u))

    @app.get('/api/admin/bookings')
    @require('admin', 'staff')
    def admin_bookings():
        status = request.args.get('status', '')
        items = g.tx.list_bookings(status=status or None)
        return jsonify([serialize_booking(g.tx, b, True) for b in items])

    @app.post('/api/admin/bookings/<booking_id>/status')
    @require('admin', 'staff')
    def admin_booking_status(booking_id):
        b = g.tx.get_for_update('bookings', booking_id)
        if not b:
            abort(404, description='Booking not found.')
        target = json_data().get('status')
        allowed = {'Pending': ('Confirmed', 'Rejected', 'Cancelled'), 'Confirmed': ('Active', 'Cancelled'), 'Active': (), 'Completed': (), 'Cancelled': (), 'Rejected': ()}
        if target not in allowed.get(b.status, ()):
            abort(400, description='That booking status change is not allowed.')
        if target in ('Confirmed', 'Active') and not b.with_driver:
            ensure_self_drive_eligible(g.tx, g.tx.get_user(b.user_id), b.return_at)
        if target in ('Cancelled', 'Rejected'):
            msg = cancel_booking(g.tx, b, target)
        elif target == 'Active':
            activate_due_maintenance(g.tx, commit=False)
            v = g.tx.get_for_update('vehicles', b.vehicle_id)
            if v.status != 'Available':
                abort(409, description='The vehicle is not available for pickup.')
            if b.pickup_at > local_now() + timedelta(hours=1):
                abort(400, description='A rental can be started within one hour of its scheduled pickup.')
            if b.return_at <= local_now():
                abort(400, description='This rental cannot be started after its scheduled return time.')
            if g.tx.has_in_progress_maintenance(v.id):
                abort(409, description='Complete vehicle maintenance before starting this rental.')
            v.status = 'Rented'
            g.tx.save(v)
            b.status = 'Active'
            g.tx.save(b)
            msg = 'Rental started.'
            notify(g.tx, b.user_id, 'Your rental has started', f'Enjoy your journey! {booking_reference(b)} is now active.')
        else:
            b.status = 'Confirmed'
            b.hold_expires_at = None
            g.tx.save(b)
            msg = 'Booking approved.'
            notify(g.tx, b.user_id, 'Booking approved', f'Booking {booking_reference(b)} is confirmed.')
        g.tx.commit()
        return jsonify(message=msg, booking=serialize_booking(g.tx, b, True))

    @app.get('/api/admin/payments')
    @require('admin')
    def admin_payments():
        result = []
        for p in g.tx.list_payments():
            b = g.tx.get_booking(p.booking_id)
            u = g.tx.get_user(b.user_id) if b else None
            v = g.tx.get_vehicle(b.vehicle_id) if b else None
            item = serialize_payment(p)
            item.update(booking_reference=booking_reference(b) if b else '',
                        customer=u.name if u else '',
                        vehicle=f'{v.brand} {v.model}' if v else '')
            result.append(item)
        return jsonify(result)

    @app.patch('/api/admin/payments/<payment_id>')
    @require('admin')
    def admin_payment_status(payment_id):
        p = g.tx.get_for_update('payments', payment_id)
        if not p:
            abort(404, description='Payment not found.')
        status = json_data().get('status')
        b = g.tx.get_booking(p.booking_id)
        if status not in ('Paid', 'Failed', 'Refunded'):
            abort(400, description='Invalid payment status.')
        if status == 'Paid':
            if p.status not in ('Pending', 'Failed') or p.provider == 'razorpay_test':
                abort(400, description='Gateway payments must be verified by the gateway; already paid payments cannot be paid again.')
            if b.status in ('Cancelled', 'Rejected'):
                abort(400, description='Cannot collect payment for a cancelled booking.')
            if b.status == 'Pending' and not b.with_driver:
                ensure_self_drive_eligible(g.tx, g.tx.get_user(b.user_id), b.return_at)
            p.status = 'Paid'
            p.paid_at = local_now()
            p.provider = p.provider or 'cash'
            p.method = p.method or 'Cash'
            p.reference = p.reference or payment_reference('MANUAL', p)
            g.tx.save(p)
            if b.status == 'Pending':
                b.status = 'Confirmed'
                b.hold_expires_at = None
                g.tx.save(b)
            notify(g.tx, b.user_id, 'Payment recorded', f'Payment for {booking_reference(b)} was marked paid.')
        elif status == 'Failed':
            if p.status != 'Pending':
                abort(400, description='Only pending payments can be marked failed.')
            p.status = 'Failed'
            g.tx.save(p)
        else:
            if p.status != 'Paid':
                abort(400, description='Only paid payments can be refunded.')
            if p.provider == 'razorpay_test':
                key = app.config['RAZORPAY_KEY_ID']
                secret = app.config['RAZORPAY_KEY_SECRET']
                if not key.startswith('rzp_test_') or not secret or not p.gateway_payment_id:
                    abort(503, description='Razorpay test credentials are not configured.')
                try:
                    if p.refund_reference:
                        response = requests.get(f'https://api.razorpay.com/v1/refunds/{p.refund_reference}', auth=(key, secret), timeout=10)
                    else:
                        response = requests.post(f'https://api.razorpay.com/v1/payments/{p.gateway_payment_id}/refund', auth=(key, secret), json={'amount': int(p.amount * 100)}, timeout=10)
                    if not response.ok:
                        raise requests.RequestException('Gateway rejected refund')
                    body = response.json()
                    p.refund_reference = body['id']
                    g.tx.save(p)
                    if body.get('status') != 'processed':
                        g.tx.commit()
                        return jsonify(message='Refund initiated at the gateway. It is still processing; use Refund again to check its status.', payment=serialize_payment(p))
                except (requests.RequestException, ValueError, KeyError):
                    abort(502, description='The test gateway could not process or check this refund.')
            p.status = 'Refunded'
            g.tx.save(p)
            notify(g.tx, b.user_id, 'Payment refunded', f'The payment for {booking_reference(b)} was marked refunded.')
        g.tx.commit()
        return jsonify(message='Payment updated.', payment=serialize_payment(p))

    @app.get('/api/admin/returns')
    @require('admin', 'staff')
    def admin_returns():
        items = sorted(g.tx.list_bookings(status='Active'), key=lambda b: b.return_at)
        return jsonify([serialize_booking(g.tx, b, True) for b in items])

    @app.post('/api/admin/returns/<booking_id>')
    @require('admin', 'staff')
    def record_return(booking_id):
        b = g.tx.get_for_update('bookings', booking_id)
        if not b or b.status != 'Active':
            abort(400, description='Only an active rental can be returned.')
        d = json_data()
        actual = parse_date(d.get('actual_return_at'), 'actual return time')
        if actual < b.pickup_at or actual > local_now() + timedelta(minutes=2):
            abort(400, description='Actual return must be after pickup and not in the future.')
        condition = text(d.get('condition'), 'Vehicle condition', 100, 2)
        notes = text(d.get('notes', ''), 'Notes', 1000, 0)
        extra = parse_money(d.get('additional_charges', 0), 'additional charges')
        late_days = max(0, math.ceil((actual - b.return_at).total_seconds() / 86400))
        late = money((b.daily_rate + (b.driver_daily_rate if b.with_driver else Decimal('0'))) * late_days)
        g.tx.create_return(booking_id=b.id, actual_return_at=actual, vehicle_condition=condition,
                           late_fee=late, additional_charges=extra, notes=notes)
        b.status = 'Completed'
        b.late_fee = late
        b.extra_charge = extra
        b.total = money(b.total + late + extra)
        g.tx.save(b)
        if late + extra > 0:
            g.tx.create_payment(booking_id=b.id, amount=late + extra, status='Pending', method='', provider='', created_at=local_now())
        v = g.tx.get_for_update('vehicles', b.vehicle_id)
        servicing = g.tx.has_in_progress_maintenance(v.id)
        v.status = 'Under Maintenance' if servicing else 'Available'
        g.tx.save(v)
        notify(g.tx, b.user_id, 'Your return is complete', f'{booking_reference(b)} has been returned. Additional charges: INR {late + extra:.2f}.')
        g.tx.commit()
        return jsonify(message='Return recorded. The fleet status has been updated.', late_days=late_days, late_fee=float(late), booking=serialize_booking(g.tx, b, True))

    @app.get('/api/admin/maintenance')
    @require('admin', 'staff')
    def admin_maintenance():
        activate_due_maintenance(g.tx)
        result = []
        for m in g.tx.list_maintenance():
            v = g.tx.get_vehicle(m.vehicle_id)
            result.append(dict(id=m.id, vehicle_id=v.id, vehicle=f'{v.brand} {v.model}', registration=v.registration,
                               description=m.description, starts_at=m.starts_at.isoformat(), ends_at=m.ends_at.isoformat() if m.ends_at else None,
                               cost=float(m.cost), status=m.status, completed_at=m.completed_at.isoformat() if m.completed_at else None))
        return jsonify(result)

    @app.post('/api/admin/maintenance')
    @require('admin', 'staff')
    def create_maintenance():
        d = json_data()
        vehicle_id = parse_id(d.get('vehicle_id'), 'Select a vehicle.')
        v = g.tx.get_for_update('vehicles', vehicle_id)
        if not v or v.is_deleted:
            abort(404, description='Vehicle not found.')
        start = parse_date(d.get('starts_at'), 'maintenance start')
        end = parse_date(d.get('ends_at'), 'maintenance end') if d.get('ends_at') else None
        if end and end <= start:
            abort(400, description='Maintenance end must be after the start.')
        if v.status == 'Rented':
            abort(409, description='Return this vehicle before scheduling maintenance.')
        far = end or datetime(9999, 12, 31, 23, 59, 59)
        if g.tx.booking_overlaps(v.id, start, far):
            abort(409, description='Maintenance overlaps an existing booking.')
        if g.tx.maintenance_overlaps(v.id, start, far):
            abort(409, description='This vehicle already has overlapping maintenance.')
        status = 'In progress' if start <= local_now() else 'Scheduled'
        if status == 'In progress':
            v.status = 'Under Maintenance'
            g.tx.save(v)
        m = g.tx.create_maintenance_record(vehicle_id=v.id, description=text(d.get('description'), 'Description', 255, 3),
                                           starts_at=start, ends_at=end, cost=parse_money(d.get('cost', 0), 'maintenance cost'), status=status)
        g.tx.commit()
        return jsonify(message='Maintenance scheduled.', id=m.id), 201

    @app.post('/api/admin/maintenance/<maintenance_id>/complete')
    @require('admin', 'staff')
    def complete_maintenance(maintenance_id):
        m = g.tx.get_for_update('maintenance', maintenance_id)
        if not m or m.status == 'Completed':
            abort(400, description='Maintenance record is not active.')
        d = json_data()
        m.cost = parse_money(d.get('cost', m.cost), 'maintenance cost')
        m.status = 'Completed'
        m.completed_at = local_now()
        g.tx.save(m)
        v = g.tx.get_for_update('vehicles', m.vehicle_id)
        other = g.tx.has_in_progress_maintenance(v.id, exclude_id=m.id)
        active = g.tx.has_active_booking(v.id)
        if not other and not active:
            v.status = 'Available'
            g.tx.save(v)
        g.tx.commit()
        return jsonify(message='Maintenance completed. Vehicle availability has been updated.')

    def report_data(period):
        now = local_now()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if period == 'daily':
            start = midnight
        elif period == 'weekly':
            start = midnight - timedelta(days=midnight.weekday())
        elif period == 'monthly':
            start = midnight.replace(day=1)
        elif period == 'yearly':
            start = midnight.replace(month=1, day=1)
        else:
            abort(400, description='Choose daily, weekly, monthly, or yearly.')
        bookings = g.tx.bookings_created_between(start, now)
        paid = g.tx.payments_paid_between(start, now)
        maintained = g.tx.maintenance_between(start, now)
        payment_all = g.tx.payments_created_between(start, now)
        counts = {}
        for b in bookings:
            if b.status not in ('Active', 'Completed'):
                continue
            v = g.tx.get_vehicle(b.vehicle_id)
            name = f'{v.brand} {v.model}'
            counts[name] = counts.get(name, 0) + 1
        totals = {s: sum(1 for p in payment_all if p.status == s) for s in ('Pending', 'Paid', 'Failed', 'Refunded')}
        all_vehicles = [v for v in g.tx.list_vehicles() if not v.is_deleted]
        return dict(period=period, start=start.isoformat(), end=now.isoformat(),
                    revenue=float(sum((p.amount for p in paid), Decimal('0'))), bookings=len(bookings),
                    maintenance_cost=float(sum((m.cost for m in maintained), Decimal('0'))),
                    overdue=len(g.tx.active_overdue_bookings(now)),
                    vehicle_counts={s: sum(1 for v in all_vehicles if v.status == s) for s in ('Available', 'Rented', 'Under Maintenance')},
                    payment_counts=totals, most_rented=[dict(name=n, count=c) for n, c in sorted(counts.items(), key=lambda x: (-x[1], x[0]))[:5]])

    @app.get('/api/admin/reports')
    @require('admin')
    def admin_reports():
        activate_due_maintenance(g.tx)
        return jsonify(report_data(request.args.get('period', 'monthly')))

    @app.get('/api/admin/reports/export')
    @require('admin')
    def export_report():
        report = report_data(request.args.get('period', 'monthly'))
        out = io.StringIO(newline='')
        writer = csv.writer(out)
        writer.writerow(['Roam report', report['period']])
        writer.writerow(['Period start', report['start']])
        writer.writerow(['Period end', report['end']])
        writer.writerow([])
        writer.writerow(['Metric', 'Value'])
        writer.writerow(['Revenue (INR)', report['revenue']])
        writer.writerow(['Bookings created', report['bookings']])
        writer.writerow(['Maintenance expenses (INR)', report['maintenance_cost']])
        writer.writerow(['Currently overdue', report['overdue']])
        writer.writerow([])
        writer.writerow(['Vehicle status', 'Count'])
        for k, v in report['vehicle_counts'].items():
            writer.writerow([k, v])
        writer.writerow([])
        writer.writerow(['Payment status', 'Count'])
        for k, v in report['payment_counts'].items():
            writer.writerow([k, v])
        writer.writerow([])
        writer.writerow(['Most rented vehicle', 'Bookings'])
        for item in report['most_rented']:
            name = item['name']
            name = "'" + name if name[:1] in ('=', '+', '-', '@') else name
            writer.writerow([name, item['count']])
        buf = io.BytesIO(out.getvalue().encode('utf-8-sig'))
        buf.seek(0)
        return send_file(buf, mimetype='text/csv', as_attachment=True, download_name=f'roam-{report["period"]}-report.csv')

    @app.get('/api/admin/messages')
    @require('admin')
    def admin_messages():
        return jsonify([dict(id=m.id, name=m.name, email=m.email, subject=m.subject, message=m.message, created_at=m.created_at.isoformat()) for m in g.tx.list_contacts()])

    # Optional production serving after `npm run build` in frontend. Development uses Vite's proxy.
    @app.get('/')
    @app.get('/<path:path>')
    def frontend(path=''):
        if path.startswith(('api/', 'uploads/')):
            abort(404, description='Resource not found.')
        folder = ROOT / 'frontend' / 'dist'
        if not folder.exists():
            return 'Roam API is running. Start the frontend with npm run dev.', 200
        file = (folder / path).resolve()
        if path and folder.resolve() in file.parents and file.is_file():
            return send_from_directory(folder, path)
        return send_from_directory(folder, 'index.html')

    return app


if __name__ == '__main__':
    _port = os.environ.get('PORT', '5000')
    create_app().run(host='0.0.0.0', port=int(_port) if _port.isdigit() else 5000, debug=False)
