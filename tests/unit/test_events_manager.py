"""Unit tests for EventsManager: callbacks, special-event state, and the worker."""

from __future__ import annotations

import asyncio
from typing import Callable

import pytest

from pydoll.connection.managers import EventsManager


async def _wait_until(condition: Callable[[], bool], timeout: float = 2.0) -> None:
    """Poll an observable condition instead of sleeping a fixed amount."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError('condition not met within timeout')


@pytest.mark.asyncio
async def test_register_returns_incrementing_ids():
    manager = EventsManager()
    assert manager.register_callback('A', lambda event: None) == 1
    assert manager.register_callback('B', lambda event: None) == 2


@pytest.mark.asyncio
async def test_remove_callback_reports_whether_it_existed():
    manager = EventsManager()
    callback_id = manager.register_callback('A', lambda event: None)
    assert manager.remove_callback(callback_id) is True
    assert manager.remove_callback(callback_id) is False
    assert manager.remove_callback(999) is False


@pytest.mark.asyncio
async def test_clear_callbacks_removes_all():
    manager = EventsManager()
    callback_id = manager.register_callback('A', lambda event: None)
    manager.clear_callbacks()
    assert manager.remove_callback(callback_id) is False


@pytest.mark.asyncio
async def test_process_event_triggers_sync_callback():
    manager = EventsManager()
    received = []
    manager.register_callback('Page.loadEventFired', received.append)
    event = {'method': 'Page.loadEventFired', 'params': {'frame': 'main'}}
    await manager.process_event(event)
    assert received == [event]


@pytest.mark.asyncio
async def test_process_event_awaits_async_callback():
    manager = EventsManager()
    received = []

    async def handler(event):
        received.append(event)

    manager.register_callback('X', handler)
    await manager.process_event({'method': 'X', 'params': {}})
    assert len(received) == 1


@pytest.mark.asyncio
async def test_temporary_callback_runs_once_then_is_removed():
    manager = EventsManager()
    received = []
    callback_id = manager.register_callback('X', received.append, temporary=True)
    await manager.process_event({'method': 'X', 'params': {}})
    await manager.process_event({'method': 'X', 'params': {}})
    assert len(received) == 1
    assert manager.remove_callback(callback_id) is False


@pytest.mark.asyncio
async def test_callback_exception_does_not_stop_other_callbacks():
    manager = EventsManager()
    order = []

    def failing(event):
        order.append('failing')
        raise RuntimeError('boom')

    def healthy(event):
        order.append('healthy')

    manager.register_callback('X', failing)
    manager.register_callback('X', healthy)
    await manager.process_event({'method': 'X', 'params': {}})
    assert order == ['failing', 'healthy']


@pytest.mark.asyncio
async def test_event_without_method_is_discarded():
    manager = EventsManager()
    received = []
    manager.register_callback('X', received.append)
    await manager.process_event({})
    await manager.process_event({'params': {}})
    assert received == []


@pytest.mark.asyncio
async def test_network_request_event_appended_to_logs():
    manager = EventsManager()
    event = {'method': 'Network.requestWillBeSent', 'params': {'requestId': 'r1'}}
    await manager.process_event(event)
    assert list(manager.network_logs) == [event]


@pytest.mark.asyncio
async def test_dialog_state_tracks_open_and_close():
    manager = EventsManager()
    assert not manager.dialog
    opening = {'method': 'Page.javascriptDialogOpening', 'params': {'message': 'hi'}}
    await manager.process_event(opening)
    assert manager.dialog
    assert manager.dialog['params'] == {'message': 'hi'}
    await manager.process_event({'method': 'Page.javascriptDialogClosed'})
    assert not manager.dialog


@pytest.mark.asyncio
async def test_worker_processes_enqueued_events_in_order():
    manager = EventsManager()
    received = []
    manager.register_callback('E', received.append)
    manager.start()
    try:
        manager.enqueue_event({'method': 'E', 'params': {'n': 1}})
        manager.enqueue_event({'method': 'E', 'params': {'n': 2}})
        await _wait_until(lambda: len(received) == 2)
    finally:
        await manager.stop()
    assert [event['params']['n'] for event in received] == [1, 2]


@pytest.mark.asyncio
async def test_worker_survives_a_sync_callback_that_reads_a_cancelled_future():
    """``asyncio.wait_for`` cancels the future a callback later reads; the
    ``CancelledError`` that raises is the callback's, not the worker's, and
    must not stop event delivery."""
    manager = EventsManager()
    loop = asyncio.get_running_loop()
    cancelled: asyncio.Future[dict] = loop.create_future()
    cancelled.cancel()
    received = []
    manager.register_callback('Network.loadingFinished', lambda event: cancelled.result())
    manager.register_callback('Custom.marker', received.append)
    manager.start()
    try:
        manager.enqueue_event({'method': 'Network.loadingFinished', 'params': {}})
        manager.enqueue_event({'method': 'Custom.marker', 'params': {}})
        await _wait_until(lambda: len(received) == 1)
        assert not manager._worker_task.done()
    finally:
        await manager.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('form', ['async-call', 'function', 'future'])
async def test_ordered_callbacks_await_results_once(form):
    manager = EventsManager()
    seen = []

    class Recorder:
        async def __call__(self, event):
            await asyncio.sleep(0)
            seen.append('first')

    record = Recorder()
    handlers = {
        'async-call': record,
        'function': lambda event: record(event),
        'future': lambda event: asyncio.create_task(record(event)),
    }
    manager.register_callback('test', handlers[form], temporary=True)
    manager.register_callback('test', lambda event: seen.append('second'))
    await manager.process_event({'method': 'test'})
    await manager.process_event({'method': 'test'})
    assert seen == ['first', 'second', 'second']


@pytest.mark.asyncio
async def test_worker_survives_awaiting_cancelled_future_but_stops_during_a_wait():
    manager = EventsManager()
    cancelled = asyncio.get_running_loop().create_future()
    cancelled.cancel()
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def wait(event):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    manager.register_callback('test', lambda event: cancelled)
    manager.register_callback('test', wait)
    manager.start()
    manager.enqueue_event({'method': 'test'})
    try:
        await asyncio.wait_for(started.wait(), 1)
    finally:
        await asyncio.wait_for(manager.stop(), 1)
    assert stopped.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('form', ['coroutine', 'future', 'task'])
async def test_direct_worker_cancellation_stops_ordered_dispatch(form):
    """Loop shutdown cancels the worker directly, without first calling stop()."""
    manager = EventsManager()
    started = asyncio.Event()
    pending = asyncio.get_running_loop().create_future()
    received = []

    async def wait(event):
        started.set()
        await pending

    def return_future(event):
        started.set()
        return pending

    callbacks = {
        'coroutine': wait,
        'future': return_future,
        'task': lambda event: asyncio.create_task(wait(event)),
    }
    manager.register_callback('test', callbacks[form])
    manager.register_callback('test', received.append)
    manager.start()
    worker = manager._worker_task
    assert worker is not None
    try:
        manager.enqueue_event({'method': 'test'})
        await asyncio.wait_for(started.wait(), 1)
        worker.cancel()
        await asyncio.wait({worker}, timeout=1)
        assert worker.cancelled()
        assert pending.cancelled()
        assert not received
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_a_task_from_direct_dispatch_cannot_detach_an_unrelated_worker():
    manager = EventsManager()
    manager.register_callback('stop', lambda event: asyncio.create_task(manager.stop()))
    manager.start()
    worker = manager._worker_task
    assert worker is not None
    try:
        await manager.process_event({'method': 'stop'})
        assert worker.cancelled()
    finally:
        worker.cancel()
        await asyncio.wait({worker})


@pytest.mark.asyncio
async def test_removed_listeners_are_not_called_from_a_stale_snapshot():
    manager = EventsManager()
    seen = []
    manager.register_callback('test', lambda event: manager.remove_callback(second))
    second = manager.register_callback('test', seen.append)
    await manager.process_event({'method': 'test'})
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize('target', ['tab', 'browser'])
@pytest.mark.parametrize('form', ['async-call', 'function', 'async-def', 'future'])
async def test_public_listeners_do_not_hold_up_the_next_event(fake_tab, target, form):
    owner = fake_tab if target == 'tab' else fake_tab._browser
    manager = fake_tab._browser._connection_handler._events_handler
    owner._connection_handler = fake_tab._browser._connection_handler
    next_event = asyncio.Event()
    completed = asyncio.Event()
    seen = []

    class Listener:
        async def __call__(self, event):
            await next_event.wait()
            seen.append(event)
            completed.set()

    listener = Listener()
    handlers = {
        'async-call': listener,
        'async-def': listener.__call__,
        'function': lambda event: listener(event),
        'future': lambda event: asyncio.create_task(listener(event)),
    }
    await owner.on('first', handlers[form], temporary=True)
    await owner.on('second', lambda event: next_event.set())
    first = {'method': 'first'}
    await asyncio.wait_for(manager.process_event(first), 1)
    await manager.process_event(first)
    await manager.process_event({'method': 'second'})
    await asyncio.wait_for(completed.wait(), 1)
    assert seen == [first]


@pytest.mark.asyncio
async def test_background_exceptions_are_reported(fake_tab, caplog):
    async def fail(event):
        raise ValueError('broken listener')

    browser = fake_tab._browser
    await browser.on('example', fail)
    await browser._connection_handler._events_handler.process_event({'method': 'example'})
    await _wait_until(lambda: 'broken listener' in caplog.text)
    assert 'Error in background CDP callback' in caplog.text


@pytest.mark.asyncio
async def test_extra_request_info_reaches_listeners_without_polluting_request_logs():
    manager = EventsManager()
    seen = []
    method = 'Network.requestWillBeSentExtraInfo'
    manager.register_callback(method, seen.append)
    extra = {'method': method, 'params': {'requestId': 'r1', 'headers': {}}}
    await manager.process_event(extra)
    assert seen == [extra]
    assert not manager.network_logs


@pytest.mark.asyncio
async def test_only_the_exact_dialog_events_change_dialog_state():
    manager = EventsManager()
    await manager.process_event({'method': 'custom.Page.javascriptDialogOpening', 'params': {}})
    assert not manager.dialog
    await manager.process_event({'method': 'Page.javascriptDialogOpening', 'params': {'message': 'hi'}})
    await manager.process_event({'method': 'Page.javascriptDialogClosedExtra'})
    assert manager.dialog['params']['message'] == 'hi'


@pytest.mark.asyncio
@pytest.mark.parametrize('already_done', [True, False])
async def test_a_cancelled_future_does_not_skip_later_callbacks(already_done):
    manager = EventsManager()
    received = []
    future = asyncio.get_running_loop().create_future()
    if already_done:
        future.cancel()
    else:
        asyncio.get_running_loop().call_soon(future.cancel)
    manager.register_callback('test', lambda event: future)
    manager.register_callback('test', received.append)

    await manager.process_event({'method': 'test'})
    assert received == [{'method': 'test'}]
