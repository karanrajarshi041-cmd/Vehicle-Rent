"""A tiny in-memory stand-in for the firebase-admin Firestore client.

Implements just the surface backend.store.FirestoreTx uses, with the same
semantics that matter here: document get/set/update/delete, ``where`` equality
queries, auto document ids, batches, and transactions
(``begin/get/create/set/commit/rollback``).  It lets the Firebase backend be
tested end-to-end (Flask app included) without credentials or network.
"""
import secrets
import string
import copy


def _auto_id():
    alphabet = string.ascii_letters + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(20))


class FakeSnapshot:
    def __init__(self, reference, data):
        self.reference = reference
        self.id = reference.id if reference else None
        self.exists = data is not None
        self._data = copy.deepcopy(data) if data is not None else None

    def to_dict(self):
        return copy.deepcopy(self._data)


class FakeDocumentReference:
    def __init__(self, client, collection_name, doc_id):
        self._client = client
        self._collection = collection_name
        self.id = doc_id

    @property
    def _docs(self):
        return self._client._data.setdefault(self._collection, {})

    def get(self):
        return FakeSnapshot(self, self._docs.get(self.id))

    def set(self, data):
        self._docs[self.id] = copy.deepcopy(data)

    def update(self, data):
        self._docs.setdefault(self.id, {}).update(copy.deepcopy(data))

    def delete(self):
        self._docs.pop(self.id, None)


class FakeQuery:
    def __init__(self, client, collection_name, filters=()):
        self._client = client
        self._collection = collection_name
        self._filters = list(filters)

    def where(self, field, operator, value):
        assert operator == '==', 'fake only supports equality'
        return FakeQuery(self._client, self._collection, self._filters + [(field, value)])

    def _matches(self, data):
        return all(data.get(field) == value for field, value in self._filters)

    def get(self):
        docs = self._client._data.get(self._collection, {})
        return [FakeSnapshot(FakeDocumentReference(self._client, self._collection, doc_id),
                             data) for doc_id, data in docs.items() if self._matches(data)]

    def stream(self):
        return iter(self.get())


class FakeCollection(FakeQuery):
    def __init__(self, client, name):
        super().__init__(client, name)
        self._name = name

    def document(self, doc_id=None):
        return FakeDocumentReference(self._client, self._name, doc_id or _auto_id())


class FakeBatch:
    def __init__(self, client):
        self._client = client
        self._operations = []

    def set(self, ref, data):
        self._operations.append(('set', ref, data))

    def delete(self, ref):
        self._operations.append(('delete', ref, None))

    def commit(self):
        for operation, ref, data in self._operations:
            if operation == 'set':
                ref.set(data)
            else:
                ref.delete()
        self._operations.clear()


class FakeTransaction:
    def __init__(self, client):
        self._client = client
        self._staged = []  # (ref, data) creates/sets applied at commit

    def begin(self):
        pass

    def get(self, target):
        if isinstance(target, FakeQuery):
            return target.get()
        return target.get()

    def create(self, ref, data):
        self._staged.append((ref, data))

    set = create

    def delete(self, ref):
        self._staged.append((ref, None))

    def commit(self):
        for ref, data in self._staged:
            if data is None:
                ref.delete()
            else:
                ref.set(data)
        self._staged.clear()

    def rollback(self):
        self._staged.clear()


class FakeFirestoreClient:
    def __init__(self):
        self._data = {}

    def collection(self, name):
        return FakeCollection(self, name)

    def batch(self):
        return FakeBatch(self)

    def transaction(self):
        return FakeTransaction(self)

    # -- test helpers --------------------------------------------------------
    def count(self, collection):
        return len(self._data.get(collection, {}))

    def documents(self, collection):
        return {doc_id: copy.deepcopy(data) for doc_id, data in self._data.get(collection, {}).items()}
