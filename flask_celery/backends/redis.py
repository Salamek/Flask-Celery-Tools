"""Redis backend."""

import os
from threading import local
from typing import cast

import redis
from redis.exceptions import LockNotOwnedError
from redis.lock import Lock

from flask_celery.backends.base import LockBackend


class LockBackendRedis(LockBackend):
    """Lock backend implemented on redis."""

    CELERY_LOCK = "_celery.single_instance.{task_id}"

    def __init__(self, task_lock_backend_uri: str) -> None:
        """LockBackendRedis constructor.

        :param task_lock_backend_uri: URI
        """
        super().__init__(task_lock_backend_uri)
        self.redis_client = redis.StrictRedis.from_url(task_lock_backend_uri.replace("redis+socket://", "unix://"))
        self._local = local()

    def _owned_locks(self) -> dict[str, list[Lock]]:
        """Return this thread's leases, discarding state inherited across fork."""
        locks: dict[str, list[Lock]] | None = getattr(self._local, "locks", None)
        if locks is None or getattr(self._local, "pid", None) != os.getpid():
            locks = {}
            self._local.locks = locks
            self._local.pid = os.getpid()
        return locks

    def acquire(self, task_identifier: str, timeout: int) -> bool:
        """Acquire lock.

        :param task_identifier: task identifier
        :param timeout: lock timeout
        :return: bool
        """
        redis_key = self.CELERY_LOCK.format(task_id=task_identifier)
        lock = self.redis_client.lock(redis_key, timeout=timeout)
        acquired = cast("bool", lock.acquire(blocking=False))
        if acquired:
            self._owned_locks().setdefault(task_identifier, []).append(lock)
        return acquired

    def release(self, task_identifier: str) -> None:
        """Release lock.

        :param task_identifier: task identifier
        :return: None
        """
        locks = self._owned_locks()
        owned = locks.get(task_identifier)
        if not owned:
            return
        lock = owned.pop()
        if not owned:
            del locks[task_identifier]
        try:
            lock.release()
        except LockNotOwnedError:
            self.log.warning("Lock expired or changed owner before release: %s", task_identifier)

    def exists(self, task_identifier: str, timeout: int) -> bool:
        """Check if lock exists and is valid.

        :param task_identifier: task identifier
        :param timeout: lock timeout
        :return: bool
        """
        _ = timeout
        redis_key = self.CELERY_LOCK.format(task_id=task_identifier)
        return self.redis_client.exists(redis_key) == 1
