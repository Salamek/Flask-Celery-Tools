"""Exercise task-scoped cooperative lock-loss notification."""

from __future__ import annotations

import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import Mock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from flask_celery import get_lock_lost_event, single_instance
from flask_celery.backends.base import LockBackend
from flask_celery.exceptions import LockLostError, OtherInstanceError
from flask_celery.lock_manager import LockManager

if TYPE_CHECKING:
    from celery import Task


def _task(backend: Mock) -> Task:
    """Create the task attributes required by the public decorator."""
    return cast("Task", SimpleNamespace(
        name="fixture.signal", app=SimpleNamespace(lock_backend=backend, conf={}),
        soft_time_limit=None, time_limit=None, __bound__=True,
    ))


def _backend() -> Mock:
    """Provide deterministic acquisition and renewal without external services."""
    backend = Mock(spec=LockBackend)
    backend.acquire.return_value = True
    backend.renewal_callback.return_value = lambda: True
    return backend


@pytest.mark.parametrize("failure", [False, RedisConnectionError("fixture connection failure")])
@pytest.mark.parametrize("body_error", [False, True])
def test_task_observes_loss_before_return(*, failure: bool | RedisConnectionError, body_error: bool) -> None:
    """The heartbeat signals the running body and preserves its own exception."""
    backend = _backend()
    renewal = Mock(return_value=failure)
    if failure is not False:
        renewal.side_effect = failure
    backend.renewal_callback.return_value = renewal

    @single_instance(lock_timeout=1, renew_lock=True)
    def operation(_task_info: Task) -> None:
        """Wait inside the body instead of discovering loss only at exit."""
        event = get_lock_lost_event()
        assert event is not None
        assert event.wait(3)
        if body_error:
            msg = "application cancelled its work"
            raise ValueError(msg)

    expected = ValueError if body_error else LockLostError
    with pytest.raises(expected):
        operation(_task(backend))
    backend.release.assert_called_once_with("fixture.signal")
    assert get_lock_lost_event() is None


def test_nested_tasks_restore_scope_after_failure() -> None:
    """Nested renewing and fixed leases cannot overwrite the outer signal."""
    backend = _backend()
    task = _task(backend)
    captured: list[Event] = []

    @single_instance(renew_lock=True)
    def inner(_task_info: Task) -> None:
        """Raise while holding a distinct nested signal."""
        event = get_lock_lost_event()
        assert event is not None
        assert event is not captured[-1]
        msg = "nested task failed"
        raise ValueError(msg)

    @single_instance
    def fixed(_task_info: Task) -> None:
        """Keep a non-renewing nested task free of a renewal signal."""
        assert get_lock_lost_event() is None

    @single_instance(renew_lock=True)
    def outer(_task_info: Task) -> None:
        """Check restoration across both nested task paths."""
        event = get_lock_lost_event()
        assert event is not None
        captured.append(event)
        fixed(task)
        assert get_lock_lost_event() is event
        with pytest.raises(ValueError, match="nested task failed"):
            inner(task)
        assert get_lock_lost_event() is event
        assert not event.is_set()

    outer(task)
    outer(task)
    assert captured[0] is not captured[1]
    assert get_lock_lost_event() is None


def test_concurrent_tasks_have_distinct_events() -> None:
    """Threads see their own event and restore an empty scope afterward."""
    barrier = Barrier(2)

    @single_instance(renew_lock=True)
    def operation(_task_info: Task) -> Event:
        """Synchronize two live scopes and return their distinct signals."""
        event = get_lock_lost_event()
        assert event is not None
        barrier.wait(timeout=3)
        assert get_lock_lost_event() is event
        return event

    def invoke() -> Event:
        """Ensure a completed task cannot leak its event into its thread."""
        event = operation(_task(_backend()))
        assert get_lock_lost_event() is None
        return event

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(invoke), pool.submit(invoke)
        assert first.result(timeout=5) is not second.result(timeout=5)
    assert get_lock_lost_event() is None


def test_failed_acquisition_never_exposes_an_event() -> None:
    """The body must not run or leak a scope when another owner holds the lock."""
    backend = _backend()
    backend.acquire.return_value = False

    @single_instance(renew_lock=True)
    def operation(_task_info: Task) -> None:
        """Fail if a task enters without owning its lock."""
        pytest.fail("Task ran without a lock")

    with pytest.raises(OtherInstanceError):
        operation(_task(backend))
    backend.release.assert_not_called()
    assert get_lock_lost_event() is None


def test_reused_manager_does_not_clear_previous_loss_event() -> None:
    """Old consumers retain a latched failure when the manager is reused."""
    backend = _backend()
    backend.renewal_callback.return_value = lambda: False
    manager = LockManager(cast("LockBackend", backend), _task(backend), 1, (), {}, include_args=False, renew_lock=True)
    with pytest.raises(LockLostError), manager:  # noqa: PT012 — observe the signal while the context is still active.
        previous = manager.lock_lost_event
        assert previous.wait(3)
    backend.renewal_callback.return_value = lambda: True
    with manager:
        assert manager.lock_lost_event is not previous
        assert not manager.lock_lost_event.is_set()
        assert previous.is_set()


def test_fork_does_not_expose_parent_task_event() -> None:
    """Forked application children must not mistake inherited context for ownership."""
    receiver, sender = multiprocessing.Pipe(duplex=False)

    def report() -> None:
        """Report whether the child can see an inherited task signal."""
        sender.send(get_lock_lost_event() is None)
        sender.close()

    @single_instance(renew_lock=True)
    def operation(_task_info: Task) -> None:
        """Start a private child while the parent task's context is active."""
        assert get_lock_lost_event() is not None
        process = multiprocessing.get_context("fork").Process(target=report)
        try:
            process.start()
            sender.close()
            assert receiver.poll(3)
            assert receiver.recv()
            process.join(timeout=3)
            assert process.exitcode == 0
        finally:
            if process.is_alive():
                process.kill()
                process.join(timeout=3)
            process.close()

    try:
        operation(_task(_backend()))
    finally:
        receiver.close()
        sender.close()


def test_final_ownership_check_signals_loss() -> None:
    """Latch a loss found during cleanup even if no heartbeat ran yet."""
    backend = _backend()
    backend.renewal_callback.return_value = lambda: False
    manager = LockManager(cast("LockBackend", backend), _task(backend), 30, (), {}, include_args=False, renew_lock=True)
    with pytest.raises(LockLostError), manager:  # noqa: PT012 — retain the acquisition event across cleanup.
        event = manager.lock_lost_event
        assert not event.is_set()
    assert event.is_set()


def test_stalled_heartbeat_cleanup_signals_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    """Signal uncertain ownership when the heartbeat cannot be joined."""
    thread = Mock()
    thread.is_alive.return_value = True
    monkeypatch.setattr("flask_celery.lock_manager.Thread", Mock(return_value=thread))
    backend = _backend()
    manager = LockManager(cast("LockBackend", backend), _task(backend), 30, (), {}, include_args=False, renew_lock=True)
    with pytest.raises(LockLostError), manager:  # noqa: PT012 — exercise the cleanup failure without a real stuck thread.
        event = manager.lock_lost_event
        assert not event.is_set()
    assert event.is_set()
    thread.join.assert_called_once_with(timeout=5)
    backend.release.assert_called_once_with("fixture.signal")
