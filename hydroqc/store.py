"""State storage: Firestore in the cloud, an in-memory dict for tests and local runs."""

from __future__ import annotations

import copy
from typing import Any, Protocol


class StateStore(Protocol):
    def get(self, key: str) -> dict[str, Any]: ...

    def set(self, key: str, value: dict[str, Any]) -> None: ...


class MemoryStore:
    def __init__(self) -> None:
        self._data: dict[str, dict[str, Any]] = {}

    def get(self, key: str) -> dict[str, Any]:
        return copy.deepcopy(self._data.get(key, {}))

    def set(self, key: str, value: dict[str, Any]) -> None:
        self._data[key] = copy.deepcopy(value)


class FirestoreStore:
    """One document per key in a single collection of the (default) database.

    The (default) database is the one covered by Firestore's free quota.
    """

    def __init__(self, collection: str) -> None:
        from google.cloud import firestore  # imported lazily so tests need no cloud SDK

        self._collection = firestore.Client().collection(collection)

    def get(self, key: str) -> dict[str, Any]:
        snapshot = self._collection.document(key).get()
        return (snapshot.to_dict() or {}) if snapshot.exists else {}

    def set(self, key: str, value: dict[str, Any]) -> None:
        self._collection.document(key).set(value)
