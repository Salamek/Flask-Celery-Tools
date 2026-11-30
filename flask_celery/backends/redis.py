"""Redis backend."""

import math
import os
from collections.abc import Callable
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
        lock = self.redis_client.lock(redis_key, timeout=timeout, thread_local=False)
        acquired = cast("bool", lock.acquire(blocking=False))
        if acquired:
            self._owned_locks().setdefault(task_identifier, []).append(lock)
        return acquired

    def renewal_callback(self, task_identifier: str) -> Callable[[], bool]:
        """Capture this acquisition's token for owner-checked lease renewal.

        :param task_identifier: Identifier of an acquired lock.
        :return: A callable that restores the owned lease's original TTL.
        """
        parameters = self.redis_client.connection_pool.connection_kwargs
        read_timeout = parameters.get("socket_timeout")
        connect_timeout = parameters.get("socket_connect_timeout")
        if connect_timeout is None:
            connect_timeout = read_timeout
        if any(value is None or not math.isfinite(value) or value <= 0 for value in (read_timeout, connect_timeout)):
            msg = "Redis lock renewal requires finite positive socket_timeout and socket_connect_timeout settings."
            raise ValueError(msg)
        owned = self._owned_locks().get(task_identifier)
        if not owned:
            msg = "Cannot renew a lock without a successful acquisition."
            raise LockNotOwnedError(msg)
        lock, owner_pid = owned[-1], os.getpid()

        def renew() -> bool:
            """Renew only the captured acquisition in its original process."""
            if os.getpid() != owner_pid:
                msg = "Cannot renew lock ownership inherited across fork."
                raise LockNotOwnedError(msg)
            return lock.reacquire()

        return renew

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
