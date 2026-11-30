"""Exercise Redis lock ownership against a private local Redis instance."""

import multiprocessing
import shutil
import subprocess
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import redis

from flask_celery.backends.redis import LockBackendRedis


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
