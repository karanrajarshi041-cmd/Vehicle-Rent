"""Create the Cloud Firestore client used by :class:`backend.store.FirestoreStore`.

Only the Firebase Admin SDK is required, lazily, so the SQLite/MySQL paths
(and the whole test suite) work without ``firebase-admin`` installed or any
Firebase credentials present.

Credential resolution, in order:

1. ``FIREBASE_SERVICE_ACCOUNT_JSON`` -- a path to a service-account key file,
   or the key JSON itself.  Generate one in the Firebase console under
   *Project settings -> Service accounts -> Generate new private key*.
   The same variable may be passed explicitly as ``service_account_json``.
2. ``GOOGLE_APPLICATION_CREDENTIALS`` -- Application Default Credentials.
3. The Firestore emulator (``FIRESTORE_EMULATOR_HOST`` set) -- no credentials.
4. Application Default Credentials as a last resort (e.g. on GCP hosts).

``FIREBASE_PROJECT_ID`` names the project when it cannot be inferred.
"""
import json
import os


def get_firestore_client(project_id=None, service_account_json=None):
    import firebase_admin
    from firebase_admin import credentials, firestore

    project_id = (project_id or os.environ.get('FIREBASE_PROJECT_ID') or '').strip() or None
    if not firebase_admin._apps:
        secret = (service_account_json
                  or os.environ.get('FIREBASE_SERVICE_ACCOUNT_JSON')
                  or os.environ.get('GOOGLE_APPLICATION_CREDENTIALS') or '').strip()
        options = {'projectId': project_id} if project_id else None
        if secret.startswith('{'):
            initialize = firebase_admin.initialize_app(credentials.Certificate(json.loads(secret)), options)
        elif secret:
            initialize = firebase_admin.initialize_app(credentials.Certificate(secret), options)
        elif os.environ.get('FIRESTORE_EMULATOR_HOST'):
            # The emulator needs a project id but no credentials.
            initialize = firebase_admin.initialize_app(
                options={'projectId': project_id or 'demo-roam'})
        else:
            initialize = firebase_admin.initialize_app(options=options)
    return firestore.client()
