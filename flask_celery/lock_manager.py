"""Lock manager."""
import hashlib
from logging import getLogger
from threading import Event, Thread
from types import TracebackType
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from celery import Task
from redis.exceptions import RedisError

from flask_celery.backends.base import LockBackend
from flask_celery.backends.database import LockBackendDb
from flask_celery.backends.filesystem import LockBackendFilesystem
from flask_celery.backends.redis import LockBackendRedis
from flask_celery.exceptions import LockLostError, OtherInstanceError
from flask_celery.types import CelerySerializable

if TYPE_CHECKING:
    from collections.abc import Callable


def select_lock_backend(task_lock_backend: str) -> type[LockBackend]:
    """Detect lock backend on task_lock_backend uri.

    :param task_lock_backend: uri
    :return: LockBackend
    """
    parsed_backend_uri = urlparse(task_lock_backend)
    scheme = str(parsed_backend_uri.scheme)

    if scheme.startswith("redis"):
        return LockBackendRedis

    if scheme.startswith(("sqla+", "db+", "mysql", "postgresql", "sqlite")):
        return LockBackendDb

    if scheme.startswith("file"):
        return LockBackendFilesystem

    msg = f"No backend found for {task_lock_backend}"
    raise NotImplementedError(msg)


class LockManager:
    """Manage a lease and expose detected renewal loss through lock_lost_event.

    Each acquisition creates a fresh Event. Consumers may check or wait for it
    but must not set or clear the library-owned signal.
    """

    def __init__(
            self,
            lock_backend: LockBackend,
            celery_self: Task,  # @TODO RENAME
            timeout: int,
            args: tuple[CelerySerializable, ...],
            kwargs: dict[str, CelerySerializable],
            *,
            include_args: bool,
            renew_lock: bool = False,
    ) -> None:
        """Lock manager constructor.

        :param celery_self: From wrapped() within single_instance(). It is the `self` object specified in a binded
            Celery task definition (implicit first argument of the Celery task when @celery.task(bind=True) is used).
        :param int timeout: Lock's timeout value in seconds.
        :param bool include_args: If single instance should take arguments into account.
        :param iter args: The task instance's args.
        :param dict kwargs: The task instance's kwargs.
        :param bool renew_lock: Renew a supported lease while the task runs.
        """
        self.lock_backend = lock_backend
        self.celery_self = celery_self
        self.timeout = timeout
        self.include_args = include_args
        self.args = args
        self.kwargs = kwargs
        self.renew_lock = renew_lock
        self._stop = Event()
        self.lock_lost_event = Event()
        self._renewal_thread: Thread | None = None
        self._renewal_error: Exception | None = None
        self._renewal: Callable[[], bool] | None = None
        self.log = getLogger(f"{self.__class__.__name__}:{self.task_identifier}")

    @property
    def task_identifier(self) -> str:
        """Return the unique identifier (string) of a task instance."""
        task_id: str = self.celery_self.name
        if self.include_args:
            merged_args = str(self.args) + str([(k, self.kwargs[k]) for k in sorted(self.kwargs)])
            args_hash = hashlib.md5(merged_args.encode("utf-8"), usedforsecurity=False).hexdigest()
            task_id += f".args.{args_hash}"
        return task_id

    def __enter__(self) -> None:
        """Acquire lock if possible."""
        if self._renewal_thread is not None and self._renewal_thread.is_alive():
            msg = "A renewal thread is still active for this lock manager."
            raise LockLostError(msg)
        self._stop.clear()
        self.lock_lost_event = Event()
        self._renewal_thread = None
        self._renewal_error = None
        self._renewal = None
        if self.renew_lock and self.timeout <= 0:
            msg = "Renewing locks require a positive lease timeout."
            raise ValueError(msg)
        self.log.debug("Timeout %ds | Key %s", self.timeout, self.task_identifier)
        if not self.lock_backend.acquire(self.task_identifier, self.timeout):
            self.log.debug("Another instance is running.")
            msg = f"Failed to acquire lock, {self.task_identifier} already running."
            raise OtherInstanceError(msg)

        self.log.debug("Got lock, running.")
        if self.renew_lock:
            try:
                self._renewal = self.lock_backend.renewal_callback(self.task_identifier)
                self._renewal_thread = Thread(target=self._renew, name=f"lock-renewal:{self.task_identifier}", daemon=True)
                self._renewal_thread.start()
            except BaseException:
                self.lock_backend.release(self.task_identifier)
                raise

    def _renew(self) -> None:
        """Refresh the captured lease until stopped or ownership is lost."""
        while not self._stop.wait(self.timeout / 3):
            if not self._renew_once():
                return

    def _renew_once(self) -> bool:
        """Record expected renewal failures for propagation by the owner thread."""
        if self._renewal is None:
            return False
        try:
            if not self._renewal():
                self._renewal_error = LockLostError("The backend refused to renew the lease.")
                self.lock_lost_event.set()
                self.log.error("Lease renewal refused: %s", self.task_identifier)
                return False
        except RedisError as error:
            self._renewal_error = error
            self.lock_lost_event.set()
            self.log.exception("Lease renewal failed: %s", self.task_identifier)
            return False
        return True

    def _stop_renewal(self) -> None:
        """Stop the heartbeat and check ownership before releasing the lease."""
        self._stop.set()
        if self._renewal_thread is not None:
            self._renewal_thread.join(timeout=5)
            if self._renewal_thread.is_alive():
                self._renewal_error = LockLostError("The renewal operation did not stop within five seconds.")
                self.lock_lost_event.set()
                self.log.error("Lease renewal did not stop: %s", self.task_identifier)
            elif self._renewal_error is None:
                self._renew_once()

    def __exit__(self, exc_type: type[BaseException] | None, _value: BaseException | None, _traceback: TracebackType | None) -> bool | None:
        """Release lock."""
        self._stop_renewal()
        self.log.debug("Releasing lock.")
        try:
            self.lock_backend.release(self.task_identifier)
        except RedisError as error:
            if exc_type is None:
                raise
            self.log.exception("Could not release lock while preserving task failure: %s", self.task_identifier)
            self._renewal_error = error
        if exc_type is None and self._renewal_error is not None:
            msg = f"Lease ownership could not be maintained: {self.task_identifier}"
            raise LockLostError(msg) from self._renewal_error
        return None

    @property
    def is_already_running(self) -> bool:
        """Return True if lock exists and has not timed out."""
        return self.lock_backend.exists(self.task_identifier, self.timeout)

    def reset_lock(self) -> None:
        """Remove the lock regardless of timeout."""
        self.lock_backend.release(self.task_identifier)
