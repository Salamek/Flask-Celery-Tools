"""Exercise Redis lock ownership against a private local Redis instance."""

import multiprocessing
import shutil
import subprocess
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from threading import enumerate as enumerate_threads
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
import redis

from flask_celery import get_lock_lost_event, single_instance
from flask_celery.backends.filesystem import LockBackendFilesystem
from flask_celery.backends.redis import LockBackendRedis
from flask_celery.exceptions import LockLostError, OtherInstanceError
from flask_celery.lock_manager import LockManager

if TYPE_CHECKING:
    from celery import Celery, Task


@pytest.fixture
def redis_uri(tmp_path: Path) -> Iterator[str]:
    """Start a disposable socket-only server without accessing host Redis."""
    server = shutil.which("redis-server")
    if server is None:
        pytest.skip("Redis ownership tests require redis-server")
    socket = tmp_path / "redis.sock"
    uri = f"unix://{socket}"
    with (tmp_path / "redis.log").open("wb") as log, subprocess.Popen(  # noqa: S603 — resolved server and private paths.
        [server, "--port", "0", "--unixsocket", str(socket), "--unixsocketperm", "700", "--save", "", "--appendonly", "no"],
        stdout=log,
        stderr=subprocess.STDOUT,
    ) as process:
        client = redis.Redis.from_url(uri)
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    if client.ping():
                        break
                except redis.ConnectionError:
                    if process.poll() is not None:
                        break
                time.sleep(0.01)
            assert client.ping()
            yield f"redis+socket://{socket}"
        finally:
            client.close()
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


@pytest.fixture
def backends(redis_uri: str) -> Iterator[tuple[LockBackendRedis, LockBackendRedis]]:
    """Create independent clients sharing only the fixture's Redis server."""
    first, second = LockBackendRedis(redis_uri), LockBackendRedis(redis_uri)
    try:
        yield first, second
    finally:
        first.redis_client.close()
        second.redis_client.close()


def test_expired_owner_cannot_release_successor(backends: tuple[LockBackendRedis, LockBackendRedis]) -> None:
    """The old token must never delete a newer owner's lease."""
    first, second = backends
    assert first.acquire("fixture", 30)
    key = first.CELERY_LOCK.format(task_id="fixture")
    assert first.redis_client.pexpire(key, 0)
    assert second.acquire("fixture", 30)
    token = second.redis_client.get(key)
    first.release("fixture")
    assert second.redis_client.get(key) == token
    second.release("fixture")
    assert not second.exists("fixture", 30)


def test_nonowner_and_failed_acquire_cannot_release(backends: tuple[LockBackendRedis, LockBackendRedis]) -> None:
    """Missing or failed acquisition never grants release ownership."""
    first, second = backends
    assert first.acquire("fixture", 30)
    second.release("fixture")
    assert not second.acquire("fixture", 30)
    second.release("fixture")
    assert first.exists("fixture", 30)
    assert not first.acquire("fixture", 30)
    first.release("fixture")
    assert not second.exists("fixture", 30)


def test_same_backend_threads_keep_separate_tokens(backends: tuple[LockBackendRedis, LockBackendRedis]) -> None:
    """One thread cannot delete a successor acquired by another thread."""
    backend, _ = backends
    assert backend.acquire("fixture", 30)
    key = backend.CELERY_LOCK.format(task_id="fixture")
    assert backend.redis_client.pexpire(key, 0)
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(backend.acquire, "fixture", 30).result(timeout=5)
        backend.release("fixture")
        assert backend.exists("fixture", 30)
        pool.submit(backend.release, "fixture").result(timeout=5)
    assert not backend.exists("fixture", 30)


def test_forked_child_cannot_release_inherited_token(backends: tuple[LockBackendRedis, LockBackendRedis]) -> None:
    """Prefork children must discard lock ownership inherited from a parent."""
    backend, _ = backends
    assert backend.acquire("fixture", 30)
    process = multiprocessing.get_context("fork").Process(target=backend.release, args=("fixture",))
    try:
        process.start()
        process.join(timeout=5)
        assert process.exitcode == 0
        assert backend.exists("fixture", 30)
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=5)
        process.close()
    backend.release("fixture")
    assert not backend.exists("fixture", 30)


def test_nested_lease_cleanup_keeps_each_acquisition_token(backends: tuple[LockBackendRedis, LockBackendRedis]) -> None:
    """Nested same-thread acquisitions retain their original release tokens."""
    backend, _ = backends
    assert backend.acquire("fixture", 30)
    key = backend.CELERY_LOCK.format(task_id="fixture")
    assert backend.redis_client.pexpire(key, 0)
    assert backend.acquire("fixture", 30)
    backend.release("fixture")
    assert not backend.exists("fixture", 30)
    backend.release("fixture")
    assert not backend.exists("fixture", 30)


@pytest.fixture
def renewing_backend(redis_uri: str) -> Iterator[LockBackendRedis]:
    """Provide bounded Redis socket operations for heartbeat tests."""
    backend = LockBackendRedis(redis_uri + "?socket_timeout=0.2&socket_connect_timeout=0.2")
    try:
        yield backend
    finally:
        backend.redis_client.close()


def _manager(backend: LockBackendRedis | LockBackendFilesystem, *, renew_lock: bool = True, timeout: int = 1) -> LockManager:
    """Construct a manager for a fixture task with a short finite lease."""
    task = cast("Task", SimpleNamespace(name="fixture"))
    return LockManager(backend, task, timeout, (), {}, include_args=False, renew_lock=renew_lock)


def test_heartbeat_keeps_a_long_operation_exclusive(renewing_backend: LockBackendRedis, backends: tuple[LockBackendRedis, LockBackendRedis]) -> None:
    """An active operation remains locked after several original lease periods."""
    backend, competitor = renewing_backend, backends[1]
    with _manager(backend):
        deadline = time.monotonic() + 2.2
        while time.monotonic() < deadline:
            assert backend.exists("fixture", 1)
            assert not competitor.acquire("fixture", 1)
            time.sleep(0.05)
    assert not competitor.exists("fixture", 1)
    assert not any(thread.name == "lock-renewal:fixture" for thread in enumerate_threads())


def test_manager_can_be_reused_after_heartbeat_cleanup(renewing_backend: LockBackendRedis) -> None:
    """A second context starts a fresh heartbeat instead of reusing a stop flag."""
    manager = _manager(renewing_backend)
    for _ in range(2):
        with manager:
            time.sleep(1.3)
            assert renewing_backend.exists("fixture", 1)
        assert not renewing_backend.exists("fixture", 1)


def test_killed_renewing_owner_leaves_a_finite_expiring_lease(redis_uri: str, renewing_backend: LockBackendRedis) -> None:
    """Killing a process also kills its heartbeat; the remaining lease expires."""
    receiver, sender = multiprocessing.Pipe(duplex=False)

    def hold() -> None:
        """Hold a renewed lease until the test kills this private child."""
        backend = LockBackendRedis(redis_uri + "?socket_timeout=0.2")
        with _manager(backend):
            sender.send("locked")
            time.sleep(10)

    process = multiprocessing.get_context("fork").Process(target=hold)
    try:
        process.start()
        sender.close()
        assert receiver.poll(5)
        assert receiver.recv() == "locked"
        time.sleep(1.3)
        assert renewing_backend.exists("fixture", 1)
        process.kill()
        process.join(timeout=5)
        deadline = time.monotonic() + 3
        while renewing_backend.exists("fixture", 1) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not renewing_backend.exists("fixture", 1)
        assert renewing_backend.acquire("fixture", 1)
        renewing_backend.release("fixture")
    finally:
        receiver.close()
        sender.close()
        if process.is_alive():
            process.kill()
            process.join(timeout=5)
        process.close()


def test_replaced_lease_is_reported_without_deleting_successor(
    renewing_backend: LockBackendRedis, backends: tuple[LockBackendRedis, LockBackendRedis],
) -> None:
    """A lost token becomes an error after the body, preserving the new owner."""
    backend, competitor = renewing_backend, backends[1]
    with pytest.raises(LockLostError), _manager(backend):  # noqa: PT012 — exercise loss during the context body and exit.
        key = backend.CELERY_LOCK.format(task_id="fixture")
        assert backend.redis_client.pexpire(key, 0)
        assert competitor.acquire("fixture", 30)
    assert competitor.exists("fixture", 30)
    competitor.release("fixture")


@pytest.mark.parametrize("body_error", [False, True])
def test_renewal_failure_is_reported_without_masking_body_error(
    renewing_backend: LockBackendRedis, monkeypatch: pytest.MonkeyPatch, *, body_error: bool,
) -> None:
    """A failed renewal cannot turn a task failure into a cleanup exception."""
    attempted = Event()

    def fail() -> bool:
        """Inject a Redis connection failure in the heartbeat only."""
        attempted.set()
        msg = "fixture connection failure"
        raise redis.ConnectionError(msg)

    monkeypatch.setattr(renewing_backend, "renewal_callback", lambda _identifier: fail)
    expected = ValueError if body_error else LockLostError
    with pytest.raises(expected), _manager(renewing_backend):  # noqa: PT012 — synchronize a background failure before context exit.
        assert attempted.wait(3)
        if body_error:
            msg = "original task error"
            raise ValueError(msg)
    assert not renewing_backend.exists("fixture", 1)
    assert not any(thread.name == "lock-renewal:fixture" for thread in enumerate_threads())


@pytest.mark.parametrize("renew_lock", [False, True])
def test_body_collision_error_still_releases_owned_lock(renewing_backend: LockBackendRedis, *, renew_lock: bool) -> None:
    """An exception inside the body is different from failure to enter a lock."""
    msg = "body raised a collision error"
    with pytest.raises(OtherInstanceError), _manager(renewing_backend, renew_lock=renew_lock):
        raise OtherInstanceError(msg)
    assert not renewing_backend.exists("fixture", 1)


def test_unbounded_sockets_reject_renewal_and_release_initial_lease(backends: tuple[LockBackendRedis, LockBackendRedis]) -> None:
    """Invalid renewal configuration fails before entering the task body."""
    backend, _ = backends
    with pytest.raises(ValueError, match="finite positive"), _manager(backend):
        pytest.fail("Task body must not run")
    assert not backend.exists("fixture", 1)


def test_unsupported_backend_rejects_renewal_and_releases_initial_lease(tmp_path: Path) -> None:
    """Renewal cannot silently degrade to fixed expiry on an unsupported backend."""
    backend = LockBackendFilesystem(f"file://{tmp_path}")
    with pytest.raises(NotImplementedError), _manager(backend):
        pytest.fail("Task body must not run")
    assert not backend.exists("fixture", 1)


def test_nonpositive_lease_is_rejected_before_acquisition(renewing_backend: LockBackendRedis) -> None:
    """Heartbeat intervals must always be positive."""
    with pytest.raises(ValueError, match="positive"), _manager(renewing_backend, timeout=0):
        pytest.fail("Task body must not run")
    assert not renewing_backend.exists("fixture", 1)


def test_decorator_forwards_renewal_to_the_task_manager(
    celery_app: "Celery", renewing_backend: LockBackendRedis, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An opted-in real Celery task keeps its lease longer than the timeout."""
    monkeypatch.setattr(celery_app, "lock_backend", renewing_backend)

    @celery_app.task(bind=True, name="fixture.renewing")
    @single_instance(lock_timeout=1, renew_lock=True)
    def operation(task: "Task") -> int:
        """Run beyond one lease period using the public decorator."""
        assert task.request.id
        time.sleep(1.3)
        assert renewing_backend.exists("fixture.renewing", 1)
        return 42

    assert operation.apply_async().get() == 42
    assert not renewing_backend.exists("fixture.renewing", 1)


def test_failed_heartbeat_start_releases_the_lease(renewing_backend: LockBackendRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """Thread resource exhaustion must not strand a newly acquired lease."""
    def fail_start(_thread: object) -> None:
        """Simulate a failure before the heartbeat thread starts."""
        msg = "fixture thread startup failure"
        raise RuntimeError(msg)

    monkeypatch.setattr("flask_celery.lock_manager.Thread.start", fail_start)
    with pytest.raises(RuntimeError, match="startup failure"), _manager(renewing_backend):
        pytest.fail("Task body must not run")
    assert not renewing_backend.exists("fixture", 1)


def test_release_failure_does_not_replace_the_task_exception(renewing_backend: LockBackendRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cleanup errors are logged while the original task error propagates."""
    original_release = renewing_backend.release

    def fail_release(_identifier: str) -> None:
        """Simulate Redis becoming unavailable during cleanup."""
        msg = "fixture release connection failure"
        raise redis.ConnectionError(msg)

    monkeypatch.setattr(renewing_backend, "release", fail_release)
    msg = "original task failure"
    try:
        with pytest.raises(ValueError, match="original task failure"), _manager(renewing_backend):
            raise ValueError(msg)
    finally:
        original_release("fixture")


def test_running_task_observes_replaced_lease_without_deleting_successor(
    celery_app: "Celery", renewing_backend: LockBackendRedis,
    backends: tuple[LockBackendRedis, LockBackendRedis], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Notify a live Celery task after a real Redis ownership change."""
    competitor = backends[1]
    monkeypatch.setattr(celery_app, "lock_backend", renewing_backend)
    identifier = "fixture.signal.replaced"
    key = renewing_backend.CELERY_LOCK.format(task_id=identifier)

    @celery_app.task(bind=True, name=identifier)
    @single_instance(lock_timeout=1, renew_lock=True)
    def operation(_task: "Task") -> None:
        """Wait for the heartbeat to detect that a successor owns the key."""
        signal = get_lock_lost_event()
        assert signal is not None
        assert not signal.is_set()
        assert renewing_backend.redis_client.pexpire(key, 0)
        assert competitor.acquire(identifier, 30)
        assert signal.wait(3)
        msg = "application stopped after lock loss"
        raise ValueError(msg)

    try:
        with pytest.raises(ValueError, match="application stopped after lock loss"):
            operation.apply_async().get()
        assert competitor.exists(identifier, 30)
        assert get_lock_lost_event() is None
    finally:
        competitor.release(identifier)
