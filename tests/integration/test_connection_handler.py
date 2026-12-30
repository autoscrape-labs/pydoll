"""Connection-layer tests against a real local WebSocket server.

These exercise the production ConnectionHandler over a real socket: commands,
concurrency, events, network logs, malformed frames, large frames, in-flight
failure and reconnection. There are no mocks and no private-method probing;
every assertion is on an observable result or state.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Callable

import pytest
from websockets.asyncio.server import ServerConnection, serve

from pydoll.commands import FetchCommands, NetworkCommands, PageCommands
from pydoll.connection import ConnectionHandler
from pydoll.exceptions import (
    CommandExecutionTimeout,
    CommandFailed,
    ConnectionException,
    ConnectionFailed,
    InvalidResponse,
    TargetCrashed,
    WebSocketConnectionClosed,
)
from pydoll.protocol.browser.methods import BrowserMethod
from pydoll.protocol.dom.methods import DomMethod
from pydoll.protocol.fetch.methods import FetchMethod
from pydoll.protocol.fetch.types import RequestStage
from pydoll.protocol.input.methods import InputMethod
from pydoll.protocol.inspector.events import InspectorEvent
from pydoll.protocol.network.events import NetworkEvent
from pydoll.protocol.network.methods import NetworkMethod
from pydoll.protocol.page.events import PageEvent
from pydoll.protocol.page.methods import PageMethod
from pydoll.protocol.runtime.methods import RuntimeMethod
from pydoll.protocol.storage.methods import StorageMethod
from pydoll.protocol.target.methods import TargetMethod
from pydoll.utils import general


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
async def test_execute_command_returns_matching_response(cdp_server):
    cdp_server.set_result(BrowserMethod.GET_VERSION, {'product': 'FakeChrome/1.0'})
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        result = await handler.execute_command({'method': BrowserMethod.GET_VERSION})
    finally:
        await handler.close()

    assert result['result'] == {'product': 'FakeChrome/1.0'}
    assert BrowserMethod.GET_VERSION in [c['method'] for c in cdp_server.received_commands]


@pytest.mark.asyncio
async def test_execute_command_nowait_sends_in_order_and_leaves_nothing_pending(cdp_server):
    cdp_server.set_result(BrowserMethod.GET_VERSION, {'product': 'FakeChrome/1.0'})
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        for _ in range(3):
            await handler.execute_command_nowait({'method': InputMethod.DISPATCH_MOUSE_EVENT})
        result = await handler.execute_command({'method': BrowserMethod.GET_VERSION})
        await _wait_until(lambda: not handler._command_manager._pending_commands)
    finally:
        await handler.close()

    assert result['result'] == {'product': 'FakeChrome/1.0'}
    methods = [c['method'] for c in cdp_server.received_commands]
    assert methods[:4] == [InputMethod.DISPATCH_MOUSE_EVENT] * 3 + [BrowserMethod.GET_VERSION]


@pytest.mark.asyncio
async def test_execute_commands_sends_a_batch_in_order_and_returns_answers_in_order(cdp_server):
    cdp_server.set_result(BrowserMethod.GET_VERSION, {'product': 'FakeChrome/1.0'})
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        results = await handler.execute_commands([
            {'method': BrowserMethod.GET_VERSION},
            {'method': TargetMethod.GET_TARGETS},
            {'method': BrowserMethod.GET_VERSION},
        ])
    finally:
        await handler.close()

    assert [result['result'] for result in results] == [
        {'product': 'FakeChrome/1.0'},
        {},
        {'product': 'FakeChrome/1.0'},
    ]
    received = [command['method'] for command in cdp_server.received_commands]
    assert received == [
        BrowserMethod.GET_VERSION,
        TargetMethod.GET_TARGETS,
        BrowserMethod.GET_VERSION,
    ]
    ids = [command['id'] for command in cdp_server.received_commands]
    assert ids == sorted(ids)


@pytest.mark.asyncio
async def test_repeated_command_in_a_batch_gets_distinct_ids(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    command = {'method': BrowserMethod.GET_VERSION}
    try:
        answers = await handler.execute_commands([command, command], timeout=2)
        assert not handler._command_manager._pending_commands
    finally:
        await handler.close()

    ids = [item['id'] for item in cdp_server.received_commands]
    assert len(set(ids)) == 2
    assert [answer['id'] for answer in answers] == ids
    assert command['id'] == ids[-1]


@pytest.mark.asyncio
async def test_cancelling_a_reused_command_keeps_the_other_reply(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    command = {'method': BrowserMethod.GET_VERSION}
    cdp_server.hang(command['method'])
    sends = []
    try:
        for count in (1, 2):
            sends.append(asyncio.create_task(handler.execute_command(command, timeout=10)))
            await _wait_until(lambda n=count: len(cdp_server.received_commands) == n)
        first, second = sends
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        second_id = cdp_server.received_commands[1]['id']
        assert command['id'] == second_id
        assert list(handler._command_manager._pending_commands) == [second_id]
        await cdp_server.send_raw(json.dumps({'id': second_id, 'result': {}}))
        assert (await asyncio.wait_for(second, 2))['id'] == second_id
    finally:
        for send in sends:
            send.cancel()
        await asyncio.gather(*sends, return_exceptions=True)
        await handler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('batch', [False, True], ids=['single', 'batch'])
async def test_cancellation_wins_when_the_last_reply_is_already_queued(cdp_server, batch):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    command = {'method': BrowserMethod.GET_VERSION}
    cdp_server.hang(command['method'])
    send = handler.execute_commands([command]) if batch else handler.execute_command(command)
    task = asyncio.create_task(send)
    try:
        await _wait_until(lambda: bool(cdp_server.received_commands))
        # Resolve in this turn so cancellation reliably races the reply.
        command_id = cdp_server.received_commands[0]['id']
        reply = json.dumps({'id': command_id, 'result': {}})
        handler._command_manager.resolve_command(command_id, reply)
        if batch:
            # Let the batch collect the reply before its caller resumes.
            asyncio.get_running_loop().call_soon(task.cancel)
        else:
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not handler._command_manager._pending_commands
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await handler.close()


@pytest.mark.asyncio
async def test_concurrent_commands_get_unique_ids_and_all_resolve(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        results = await asyncio.gather(
            *(handler.execute_command({'method': f'Domain.method{i}'}) for i in range(50))
        )
    finally:
        await handler.close()

    assert len(results) == 50
    ids = [c['id'] for c in cdp_server.received_commands]
    assert len(ids) == 50
    assert len(set(ids)) == 50


@pytest.mark.asyncio
async def test_event_callback_fires_on_pushed_event(cdp_server):
    received: list[dict] = []
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        await handler.register_callback(PageEvent.LOAD_EVENT_FIRED, received.append)
        await cdp_server.push_event(PageEvent.LOAD_EVENT_FIRED, {'timestamp': 123})
        await _wait_until(lambda: len(received) == 1)
    finally:
        await handler.close()

    assert received[0]['method'] == PageEvent.LOAD_EVENT_FIRED
    assert received[0]['params'] == {'timestamp': 123}


@pytest.mark.asyncio
async def test_network_request_event_is_recorded_in_logs(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': NetworkMethod.ENABLE})
        await cdp_server.push_event(NetworkEvent.REQUEST_WILL_BE_SENT, {'requestId': 'req-1'})
        await _wait_until(lambda: len(handler.network_logs) == 1)
        logs = handler.network_logs
    finally:
        await handler.close()

    assert logs[0]['params']['requestId'] == 'req-1'


@pytest.mark.asyncio
async def test_receive_loop_survives_malformed_frame(cdp_server):
    cdp_server.set_result(RuntimeMethod.EVALUATE, {'value': 42})
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': RuntimeMethod.EVALUATE})
        await cdp_server.send_raw('this is not valid json')
        result = await handler.execute_command({'method': RuntimeMethod.EVALUATE})
    finally:
        await handler.close()

    assert result['result'] == {'value': 42}


@pytest.mark.asyncio
async def test_large_frame_is_received(cdp_server):
    big_payload = 'x' * (2 * 1024 * 1024)
    cdp_server.set_result(PageMethod.CAPTURE_SCREENSHOT, {'data': big_payload})
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        result = await handler.execute_command({'method': PageMethod.CAPTURE_SCREENSHOT})
    finally:
        await handler.close()

    assert result['result']['data'] == big_payload


@pytest.mark.asyncio
async def test_default_size_limit_accepts_a_message_larger_than_ten_mebibytes(cdp_server):
    big_payload = 'x' * (12 * 1024 * 1024)
    cdp_server.set_result(PageMethod.CAPTURE_SCREENSHOT, {'data': big_payload})
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        result = await handler.execute_command({'method': PageMethod.CAPTURE_SCREENSHOT})
    finally:
        await handler.close()

    assert len(result['result']['data']) == len(big_payload)


@pytest.mark.asyncio
async def test_message_over_the_size_limit_closes_the_connection_and_names_the_limit(cdp_server):
    cdp_server.hang(RuntimeMethod.EVALUATE)
    handler = ConnectionHandler(ws_address=cdp_server.ws_address, max_message_size=64 * 1024)
    try:
        pending = asyncio.create_task(handler.execute_command({'method': RuntimeMethod.EVALUATE}))
        await _wait_until(lambda: bool(cdp_server.commands_for(RuntimeMethod.EVALUATE)))
        await cdp_server.push_event(
            NetworkEvent.REQUEST_WILL_BE_SENT, {'request': {'postData': 'y' * (128 * 1024)}}
        )
        with pytest.raises(WebSocketConnectionClosed, match='max_message_size'):
            await asyncio.wait_for(pending, timeout=5)
        assert handler.network_logs == []
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_oversized_message_fails_at_once_when_the_browser_never_closes_the_socket(
    cdp_server,
):
    """After refusing a frame, websockets waits for the peer to close TCP; nothing bounds it."""
    cdp_server.hang(RuntimeMethod.EVALUATE)
    handler = ConnectionHandler(ws_address=cdp_server.ws_address, max_message_size=64 * 1024)
    try:
        pending = asyncio.create_task(handler.execute_command({'method': RuntimeMethod.EVALUATE}))
        await _wait_until(lambda: bool(cdp_server.commands_for(RuntimeMethod.EVALUATE)))
        cdp_server.freeze()
        await cdp_server.push_event(
            NetworkEvent.WEBSOCKET_FRAME_RECEIVED, {'data': 'z' * (128 * 1024)}
        )
        with pytest.raises(WebSocketConnectionClosed, match='max_message_size'):
            await asyncio.wait_for(pending, timeout=2)
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_browser_closing_with_message_too_big_is_not_blamed_on_the_limit(cdp_server):
    cdp_server.hang(RuntimeMethod.EVALUATE)
    handler = ConnectionHandler(ws_address=cdp_server.ws_address, max_message_size=64 * 1024)
    try:
        pending = asyncio.create_task(handler.execute_command({'method': RuntimeMethod.EVALUATE}))
        await _wait_until(lambda: bool(cdp_server.commands_for(RuntimeMethod.EVALUATE)))
        await cdp_server.drop_connections(code=1009)
        with pytest.raises(WebSocketConnectionClosed) as raised:
            await asyncio.wait_for(pending, timeout=5)
    finally:
        await handler.close()

    assert 'max_message_size' not in str(raised.value)


@pytest.mark.asyncio
async def test_connection_reopens_after_an_oversized_message(cdp_server):
    cdp_server.set_result(BrowserMethod.GET_VERSION, {'product': 'FakeChrome/1.0'})
    handler = ConnectionHandler(ws_address=cdp_server.ws_address, max_message_size=64 * 1024)
    try:
        await handler.execute_command({'method': BrowserMethod.GET_VERSION})
        await cdp_server.push_event(
            NetworkEvent.WEBSOCKET_FRAME_RECEIVED, {'data': 'z' * (128 * 1024)}
        )
        await _wait_until(lambda: cdp_server.active_connections == 0)
        result = await handler.execute_command({'method': BrowserMethod.GET_VERSION})
    finally:
        await handler.close()

    assert result['result'] == {'product': 'FakeChrome/1.0'}
    assert cdp_server.total_connections == 2


@pytest.mark.asyncio
async def test_wait_disconnected_returns_when_the_connection_drops(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        waiter = asyncio.create_task(handler.wait_disconnected())
        await asyncio.sleep(0.05)
        assert not waiter.done()
        await cdp_server.drop_connections()
        error = await asyncio.wait_for(waiter, timeout=5)
    finally:
        await handler.close()

    assert isinstance(error, WebSocketConnectionClosed)


@pytest.mark.asyncio
async def test_wait_disconnected_returns_at_once_without_a_connection(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    error = await asyncio.wait_for(handler.wait_disconnected(), timeout=1)
    assert isinstance(error, WebSocketConnectionClosed)


@pytest.mark.asyncio
async def test_wait_disconnected_names_the_size_limit_after_an_oversized_message(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address, max_message_size=64 * 1024)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        waiter = asyncio.create_task(handler.wait_disconnected())
        await cdp_server.push_event(
            NetworkEvent.WEBSOCKET_FRAME_RECEIVED, {'data': 'z' * (128 * 1024)}
        )
        error = await asyncio.wait_for(waiter, timeout=5)
    finally:
        await handler.close()

    assert 'max_message_size' in str(error)


@pytest.mark.asyncio
async def test_in_flight_command_fails_when_connection_drops(cdp_server):
    cdp_server.hang(PageMethod.NAVIGATE)
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        pending = asyncio.create_task(handler.execute_command({'method': PageMethod.NAVIGATE}))
        await _wait_until(
            lambda: any(c['method'] == PageMethod.NAVIGATE for c in cdp_server.received_commands)
        )
        await cdp_server.drop_connections()
        with pytest.raises(WebSocketConnectionClosed):
            await pending
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_reconnects_on_next_command_after_drop(cdp_server):
    cdp_server.set_result(PageMethod.ENABLE, {})
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        await cdp_server.drop_connections()

        result = None
        for _ in range(10):
            try:
                result = await handler.execute_command({'method': PageMethod.ENABLE})
                break
            except WebSocketConnectionClosed:
                await asyncio.sleep(0.05)
    finally:
        await handler.close()

    assert result is not None
    assert result['result'] == {}
    assert cdp_server.active_connections >= 1


@pytest.mark.asyncio
async def test_temporary_callback_fires_only_once(cdp_server):
    fired: list[dict] = []
    markers: list[dict] = []
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        await handler.register_callback('Custom.event', fired.append, temporary=True)
        await handler.register_callback('Custom.marker', markers.append)
        await cdp_server.push_event('Custom.event', {'n': 1})
        await cdp_server.push_event('Custom.event', {'n': 2})
        await cdp_server.push_event('Custom.marker')
        await _wait_until(lambda: len(markers) == 1)
    finally:
        await handler.close()

    assert len(fired) == 1
    assert fired[0]['params'] == {'n': 1}


@pytest.mark.asyncio
async def test_removed_callback_stops_firing(cdp_server):
    fired: list[dict] = []
    markers: list[dict] = []
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        callback_id = await handler.register_callback('Custom.event', fired.append)
        await handler.register_callback('Custom.marker', markers.append)
        await handler.remove_callback(callback_id)
        await cdp_server.push_event('Custom.event')
        await cdp_server.push_event('Custom.marker')
        await _wait_until(lambda: len(markers) == 1)
    finally:
        await handler.close()

    assert fired == []


# --- Edge cases: what happens when the CDP peer closes the connection? ---


@pytest.mark.asyncio
async def test_command_times_out_when_server_never_responds(cdp_server):
    """A command whose response never arrives raises CommandExecutionTimeout."""
    cdp_server.hang(PageMethod.NAVIGATE)
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        with pytest.raises(CommandExecutionTimeout):
            await handler.execute_command({'method': PageMethod.NAVIGATE}, timeout=0.3)
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_partial_batch_timeout_releases_the_unanswered_command(cdp_server):
    cdp_server.hang(PageMethod.NAVIGATE)
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        with pytest.raises(CommandExecutionTimeout):
            await handler.execute_commands(
                [{'method': BrowserMethod.GET_VERSION}, {'method': PageMethod.NAVIGATE}],
                timeout=0.3,
            )
        assert not handler._command_manager._pending_commands
        result = await handler.execute_command({'method': BrowserMethod.GET_VERSION})
        assert result['result'] == {}
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_all_in_flight_commands_fail_when_connection_drops(cdp_server):
    """Every pending command is failed (not left hanging) when the peer disconnects."""
    cdp_server.hang(PageMethod.NAVIGATE)
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        pending = [
            asyncio.create_task(handler.execute_command({'method': PageMethod.NAVIGATE}))
            for _ in range(20)
        ]
        await _wait_until(lambda: len(cdp_server.commands_for(PageMethod.NAVIGATE)) == 20)
        await cdp_server.drop_connections()
        results = await asyncio.gather(*pending, return_exceptions=True)
    finally:
        await handler.close()

    assert len(results) == 20
    assert all(isinstance(result, WebSocketConnectionClosed) for result in results)


@pytest.mark.asyncio
async def test_command_after_server_shutdown_raises_without_hanging(cdp_server):
    """If the peer is gone entirely, the next command errors quickly instead of hanging."""
    cdp_server.set_result(PageMethod.ENABLE, {})
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        await cdp_server.stop()
        with pytest.raises((ConnectionFailed, WebSocketConnectionClosed)):
            await asyncio.wait_for(
                handler.execute_command({'method': PageMethod.ENABLE}), timeout=5
            )
    finally:
        await handler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'send',
    [
        lambda handler: handler.execute_command({'method': PageMethod.ENABLE}),
        lambda handler: handler.execute_command_nowait({
            'method': InputMethod.DISPATCH_MOUSE_EVENT
        }),
        lambda handler: handler.execute_commands([{'method': PageMethod.ENABLE}]),
    ],
    ids=['execute_command', 'execute_command_nowait', 'execute_commands'],
)
async def test_command_after_the_peer_is_gone_raises_connection_failed(cdp_server, send):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        await cdp_server.stop()
        await asyncio.wait_for(handler.wait_disconnected(), timeout=5)
        with pytest.raises(ConnectionFailed) as raised:
            await asyncio.wait_for(send(handler), timeout=5)
    finally:
        await handler.close()

    assert isinstance(raised.value.__cause__, OSError)


@pytest.mark.asyncio
async def test_first_connection_to_a_closed_port_raises_connection_failed(cdp_server):
    address = cdp_server.ws_address
    await cdp_server.stop()
    handler = ConnectionHandler(ws_address=address)
    try:
        with pytest.raises(ConnectionFailed, match=address):
            await asyncio.wait_for(
                handler.execute_command({'method': PageMethod.ENABLE}), timeout=5
            )
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_connection_failed_message_leaves_out_the_access_token(cdp_server):
    address = cdp_server.ws_address
    await cdp_server.stop()
    handler = ConnectionHandler(ws_address=f'{address}/devtools/browser/abc?token=SECRET')
    try:
        with pytest.raises(ConnectionFailed) as raised:
            await asyncio.wait_for(
                handler.execute_command({'method': PageMethod.ENABLE}), timeout=5
            )
    finally:
        await handler.close()

    assert f'{address}/devtools/browser/abc' in str(raised.value)
    assert 'SECRET' not in str(raised.value)


@pytest.mark.asyncio
async def test_ping_still_reports_false_when_the_peer_is_gone(cdp_server):
    address = cdp_server.ws_address
    await cdp_server.stop()
    handler = ConnectionHandler(ws_address=address)
    try:
        assert await handler.ping() is False
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_reconnect_after_drop_opens_a_fresh_connection(cdp_server):
    """After a drop, the handler transparently opens a brand-new socket."""
    cdp_server.set_result(PageMethod.ENABLE, {})
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        await _wait_until(lambda: cdp_server.total_connections == 1)
        await cdp_server.drop_connections()

        for _ in range(10):
            try:
                await handler.execute_command({'method': PageMethod.ENABLE})
                break
            except WebSocketConnectionClosed:
                await asyncio.sleep(0.05)
    finally:
        await handler.close()

    assert cdp_server.total_connections >= 2


@pytest.mark.asyncio
async def test_close_fails_a_pending_command(cdp_server):
    """Closing the handler while a command is in flight fails it instead of hanging."""
    cdp_server.hang(PageMethod.NAVIGATE)
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    pending = asyncio.create_task(handler.execute_command({'method': PageMethod.NAVIGATE}))
    await _wait_until(lambda: cdp_server.commands_for(PageMethod.NAVIGATE))

    await handler.close()

    with pytest.raises(WebSocketConnectionClosed):
        await pending


@pytest.mark.asyncio
async def test_close_is_idempotent(cdp_server):
    """Closing twice is safe and does not raise."""
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    await handler.execute_command({'method': PageMethod.ENABLE})
    await handler.close()
    await handler.close()


@pytest.mark.asyncio
async def test_event_callback_exception_does_not_stop_later_events(cdp_server):
    """A raising event callback is isolated; subsequent events are still delivered."""
    markers: list[dict] = []

    async def boom(_event):
        raise RuntimeError('callback boom')

    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        await handler.register_callback('Custom.boom', boom)
        await handler.register_callback('Custom.marker', markers.append)
        await cdp_server.push_event('Custom.boom')
        await cdp_server.push_event('Custom.marker')
        await _wait_until(lambda: len(markers) == 1)
    finally:
        await handler.close()

    assert len(markers) == 1


# --- Edge cases: what happens when the handler is bombarded with commands? ---


@pytest.mark.asyncio
async def test_high_concurrency_commands_all_resolve_with_unique_ids(cdp_server):
    """300 commands fired at once all resolve and each carries a unique id."""
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        results = await asyncio.gather(
            *(handler.execute_command({'method': f'Domain.method{i}'}) for i in range(300))
        )
    finally:
        await handler.close()

    assert len(results) == 300
    ids = [command['id'] for command in cdp_server.received_commands]
    assert len(ids) == 300
    assert len(set(ids)) == 300


@pytest.mark.asyncio
async def test_command_bombardment_does_not_drop_concurrent_events(cdp_server):
    """A flood of commands does not starve the event stream; all events arrive."""
    events: list[dict] = []
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        await handler.register_callback('Stream.tick', events.append)

        async def flood_commands():
            await asyncio.gather(
                *(handler.execute_command({'method': f'Domain.m{i}'}) for i in range(100))
            )

        async def flood_events():
            for n in range(25):
                await cdp_server.push_event('Stream.tick', {'n': n})

        await asyncio.gather(flood_commands(), flood_events())
        await _wait_until(lambda: len(events) == 25, timeout=5.0)
    finally:
        await handler.close()

    assert len(events) == 25


@pytest.mark.asyncio
async def test_resolves_page_level_address_from_port_and_page_id(cdp_server):
    """A handler given a port + page_id connects via the page-level devtools path."""
    cdp_server.set_result(PageMethod.ENABLE, {})
    handler = ConnectionHandler(connection_port=cdp_server.port, page_id='abc')
    try:
        result = await handler.execute_command({'method': PageMethod.ENABLE})
        assert result['result'] == {}
        assert cdp_server.total_connections >= 1
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_context_manager_runs_commands_and_has_repr(cdp_server):
    """The async context manager yields a usable handler and closes it on exit."""
    cdp_server.set_result(BrowserMethod.GET_VERSION, {'ok': True})
    async with ConnectionHandler(ws_address=cdp_server.ws_address) as handler:
        result = await handler.execute_command({'method': BrowserMethod.GET_VERSION})
        assert result['result'] == {'ok': True}
        assert 'ConnectionHandler' in repr(handler)
        assert 'ConnectionHandler' in str(handler)


@pytest.mark.asyncio
async def test_error_response_raises_command_failed(cdp_server):
    cdp_server.set_error(
        RuntimeMethod.GET_PROPERTIES, -32000, 'Could not find object with given id'
    )
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        with pytest.raises(CommandFailed) as raised:
            await handler.execute_command({'method': RuntimeMethod.GET_PROPERTIES})
    finally:
        await handler.close()

    assert raised.value.method == RuntimeMethod.GET_PROPERTIES
    assert raised.value.code == -32000
    assert 'Could not find object with given id' in str(raised.value)


@pytest.mark.asyncio
async def test_response_without_result_or_error_raises_invalid_response(cdp_server):
    cdp_server.omit_result(BrowserMethod.GET_VERSION)
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        with pytest.raises(InvalidResponse):
            await handler.execute_command({'method': BrowserMethod.GET_VERSION})
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_handler_keeps_working_after_a_rejected_command(cdp_server):
    cdp_server.set_error(RuntimeMethod.EVALUATE, -32000, 'Cannot find context with specified id')
    cdp_server.set_result(BrowserMethod.GET_VERSION, {'product': 'FakeChrome/1.0'})
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        with pytest.raises(CommandFailed):
            await handler.execute_command({'method': RuntimeMethod.EVALUATE})
        result = await handler.execute_command({'method': BrowserMethod.GET_VERSION})
    finally:
        await handler.close()

    assert result['result'] == {'product': 'FakeChrome/1.0'}


@pytest.mark.asyncio
async def test_pending_command_fails_at_once_when_the_target_crashes(cdp_server):
    cdp_server.hang(RuntimeMethod.EVALUATE)
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        pending = asyncio.create_task(handler.execute_command({'method': RuntimeMethod.EVALUATE}))
        await _wait_until(lambda: bool(cdp_server.commands_for(RuntimeMethod.EVALUATE)))
        await cdp_server.push_event(InspectorEvent.TARGET_CRASHED)
        with pytest.raises(TargetCrashed):
            await asyncio.wait_for(pending, timeout=2)
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_renderer_commands_on_a_crashed_target_fail_without_being_sent(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        await cdp_server.push_event(InspectorEvent.TARGET_CRASHED)
        await _wait_until(lambda: handler.target_crashed)
        with pytest.raises(TargetCrashed):
            await handler.execute_command({'method': RuntimeMethod.EVALUATE})
        with pytest.raises(TargetCrashed):
            await handler.execute_command_nowait({'method': InputMethod.DISPATCH_MOUSE_EVENT})
        with pytest.raises(TargetCrashed):
            await handler.execute_commands([
                {'method': TargetMethod.GET_TARGETS},
                {'method': DomMethod.ENABLE},
            ])
    finally:
        await handler.close()

    assert cdp_server.commands_for(RuntimeMethod.EVALUATE) == []
    assert cdp_server.commands_for(InputMethod.DISPATCH_MOUSE_EVENT) == []
    assert cdp_server.commands_for(DomMethod.ENABLE) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'method',
    [
        PageMethod.NAVIGATE,
        PageMethod.RELOAD,
        PageMethod.CLOSE,
        PageMethod.GET_NAVIGATION_HISTORY,
        NetworkMethod.SET_COOKIE,
        FetchMethod.CONTINUE_REQUEST,
        TargetMethod.GET_TARGETS,
        BrowserMethod.GET_VERSION,
        StorageMethod.GET_COOKIES,
    ],
)
async def test_commands_chrome_answers_on_a_crashed_target_still_go_through(cdp_server, method):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        await cdp_server.push_event(InspectorEvent.TARGET_CRASHED)
        await _wait_until(lambda: handler.target_crashed)
        result = await handler.execute_command({'method': method})
    finally:
        await handler.close()

    assert result['result'] == {}


@pytest.mark.asyncio
async def test_target_reloaded_after_crash_lets_renderer_commands_through_again(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE})
        await cdp_server.push_event(InspectorEvent.TARGET_CRASHED)
        await _wait_until(lambda: handler.target_crashed)
        await cdp_server.push_event(InspectorEvent.TARGET_RELOADED_AFTER_CRASH)
        await _wait_until(lambda: not handler.target_crashed)
        result = await handler.execute_command({'method': RuntimeMethod.EVALUATE})
    finally:
        await handler.close()

    assert result['result'] == {}


@pytest.mark.asyncio
async def test_crash_events_still_reach_registered_callbacks(cdp_server):
    seen: list[str] = []
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.register_callback(
            InspectorEvent.TARGET_CRASHED, lambda e: seen.append(e['method'])
        )
        await handler.execute_command({'method': PageMethod.ENABLE})
        await cdp_server.push_event(InspectorEvent.TARGET_CRASHED)
        await _wait_until(lambda: seen == [InspectorEvent.TARGET_CRASHED.value])
    finally:
        await handler.close()


async def _crash_target(cdp_server) -> None:
    await cdp_server.push_event(InspectorEvent.TARGET_CRASHED)


async def _drop_connection(cdp_server) -> None:
    await cdp_server.drop_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize('fail', [_crash_target, _drop_connection], ids=['crash', 'drop'])
async def test_unawaited_command_failed_by_a_crash_or_drop_raises_nothing_in_the_loop(
    cdp_server, caplog, fail
):
    cdp_server.hang(InputMethod.DISPATCH_MOUSE_EVENT)
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    caplog.set_level(logging.ERROR, logger='asyncio')
    try:
        await handler.execute_command_nowait({'method': InputMethod.DISPATCH_MOUSE_EVENT})
        await _wait_until(lambda: bool(cdp_server.commands_for(InputMethod.DISPATCH_MOUSE_EVENT)))
        await fail(cdp_server)
        await _wait_until(lambda: not handler._command_manager._pending_commands)
        await asyncio.sleep(0.05)
    finally:
        await handler.close()

    assert [record for record in caplog.records if record.name == 'asyncio'] == []


async def _reconnect_after_drop(handler: ConnectionHandler, cdp_server) -> list[dict]:
    await cdp_server.drop_connections()
    await asyncio.wait_for(handler.wait_disconnected(), timeout=5)
    received_before = len(cdp_server.received_commands)
    await handler.execute_command({'method': BrowserMethod.GET_VERSION})
    return cdp_server.received_commands[received_before:]


@pytest.mark.asyncio
async def test_reconnect_enables_again_what_the_previous_session_had_on(cdp_server):
    fetch_enable = FetchCommands.enable(
        handle_auth_requests=True, url_pattern='*.png', request_stage=RequestStage.RESPONSE
    )
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command(NetworkCommands.enable())
        await handler.execute_command(fetch_enable)
        replayed = await _reconnect_after_drop(handler, cdp_server)
    finally:
        await handler.close()

    assert [command['method'] for command in replayed] == [
        NetworkMethod.ENABLE,
        FetchMethod.ENABLE,
        BrowserMethod.GET_VERSION,
    ]
    assert replayed[1]['params'] == fetch_enable['params']


@pytest.mark.asyncio
async def test_reconnect_leaves_off_a_domain_that_was_disabled(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command(PageCommands.enable())
        await handler.execute_command(NetworkCommands.enable())
        await handler.execute_command(PageCommands.disable())
        replayed = await _reconnect_after_drop(handler, cdp_server)
    finally:
        await handler.close()

    assert [command['method'] for command in replayed] == [
        NetworkMethod.ENABLE,
        BrowserMethod.GET_VERSION,
    ]


@pytest.mark.asyncio
async def test_reconnect_after_close_starts_with_no_domains_on(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command(NetworkCommands.enable())
        await handler.close()
        received_before = len(cdp_server.received_commands)
        await handler.execute_command({'method': BrowserMethod.GET_VERSION})
    finally:
        await handler.close()

    replayed = cdp_server.received_commands[received_before:]
    assert [command['method'] for command in replayed] == [BrowserMethod.GET_VERSION]


@pytest.mark.asyncio
async def test_domain_the_new_session_rejects_is_logged_and_not_retried(cdp_server, caplog):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    caplog.set_level(logging.WARNING, logger='pydoll.connection.connection_handler')
    try:
        await handler.execute_command(NetworkCommands.enable())
        await handler.execute_command(PageCommands.enable())
        cdp_server.set_error(NetworkMethod.ENABLE, -32000, 'Network domain unavailable')
        first = await _reconnect_after_drop(handler, cdp_server)
        second = await _reconnect_after_drop(handler, cdp_server)
    finally:
        await handler.close()

    assert [command['method'] for command in first] == [
        NetworkMethod.ENABLE,
        PageMethod.ENABLE,
        BrowserMethod.GET_VERSION,
    ]
    assert [command['method'] for command in second] == [
        PageMethod.ENABLE,
        BrowserMethod.GET_VERSION,
    ]
    assert any(NetworkMethod.ENABLE in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_a_command_waits_while_the_connection_is_being_set_up(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command(PageCommands.enable())
        async with handler._connection_lock:
            pending = asyncio.create_task(
                handler.execute_command({'method': BrowserMethod.GET_VERSION})
            )
            await asyncio.sleep(0.1)
            assert cdp_server.commands_for(BrowserMethod.GET_VERSION) == []
        await asyncio.wait_for(pending, timeout=5)
    finally:
        await handler.close()

    assert len(cdp_server.commands_for(BrowserMethod.GET_VERSION)) == 1


@pytest.mark.asyncio
async def test_changing_a_command_after_sending_it_does_not_change_what_is_restored(cdp_server):
    fetch_enable = FetchCommands.enable(handle_auth_requests=False, url_pattern='*.png')
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command(fetch_enable)
        fetch_enable['params']['patterns'] = []
        replayed = await _reconnect_after_drop(handler, cdp_server)
    finally:
        await handler.close()

    assert replayed[0]['params']['patterns'] != []


async def _drop_and_wait(handler: ConnectionHandler, cdp_server) -> None:
    await cdp_server.drop_connections()
    await asyncio.wait_for(handler.wait_disconnected(), timeout=5)


@pytest.mark.asyncio
async def test_a_child_session_crash_leaves_the_main_session_usable(cdp_server):
    cdp_server.hang(RuntimeMethod.EVALUATE)
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        pending = asyncio.create_task(
            handler.execute_command({'method': RuntimeMethod.EVALUATE}, timeout=1)
        )
        await _wait_until(lambda: bool(cdp_server.commands_for(RuntimeMethod.EVALUATE)))
        await cdp_server.send_raw(
            json.dumps({
                'method': InspectorEvent.TARGET_CRASHED,
                'params': {},
                'sessionId': 'OOPIF-SESSION',
            })
        )
        with pytest.raises(CommandExecutionTimeout):
            await pending
        assert handler.target_crashed is False
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_a_domain_enabled_on_a_child_session_is_not_restored_on_the_main_one(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command({'method': PageMethod.ENABLE, 'sessionId': 'OOPIF-SESSION'})
        replayed = await _reconnect_after_drop(handler, cdp_server)
    finally:
        await handler.close()

    assert [command['method'] for command in replayed] == [BrowserMethod.GET_VERSION]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'send',
    [
        lambda handler: handler.execute_command({'method': RuntimeMethod.EVALUATE}),
        lambda handler: handler.execute_command_nowait({
            'method': InputMethod.DISPATCH_MOUSE_EVENT
        }),
        lambda handler: handler.execute_commands([{'method': RuntimeMethod.EVALUATE}]),
    ],
    ids=['execute_command', 'execute_command_nowait', 'execute_commands'],
)
async def test_a_connection_lost_while_enabling_domains_raises_a_connection_error(cdp_server, send):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command(NetworkCommands.enable())
        await handler.execute_command(PageCommands.enable())
        await _drop_and_wait(handler, cdp_server)
        cdp_server.close_after_answering(NetworkMethod.ENABLE)
        with pytest.raises(ConnectionException):
            await asyncio.wait_for(send(handler), timeout=5)
        assert handler._command_manager._pending_commands == {}
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_a_connection_dropped_while_enabling_domains_fails_nowait_with_a_pydoll_error(
    cdp_server,
):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command(NetworkCommands.enable())
        await _drop_and_wait(handler, cdp_server)
        cdp_server.hang(NetworkMethod.ENABLE)
        sending = asyncio.create_task(
            handler.execute_command_nowait({'method': InputMethod.DISPATCH_MOUSE_EVENT})
        )
        await _wait_until(lambda: len(cdp_server.commands_for(NetworkMethod.ENABLE)) == 2)
        await cdp_server.drop_connections()
        with pytest.raises(WebSocketConnectionClosed):
            await asyncio.wait_for(sending, timeout=5)
        assert handler._command_manager._pending_commands == {}
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_a_command_after_a_reconnect_waits_for_the_domains_to_be_acknowledged(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command(NetworkCommands.enable())
        await _drop_and_wait(handler, cdp_server)
        cdp_server.hang(NetworkMethod.ENABLE)
        pending = asyncio.create_task(
            handler.execute_command({'method': BrowserMethod.GET_VERSION})
        )
        await _wait_until(lambda: len(cdp_server.commands_for(NetworkMethod.ENABLE)) == 2)
        await asyncio.sleep(0.2)
        assert cdp_server.commands_for(BrowserMethod.GET_VERSION) == []
        restore = cdp_server.commands_for(NetworkMethod.ENABLE)[1]
        await cdp_server.send_raw(json.dumps({'id': restore['id'], 'result': {}}))
        await asyncio.wait_for(pending, timeout=2)
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_a_command_after_a_reconnect_goes_out_once_an_enable_stays_unanswered(cdp_server):
    """A renderer kept busy by a dialog or a script must not hold up what the browser answers."""
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    handler._RESTORE_ANSWER_TIMEOUT = 0.3
    try:
        await handler.execute_command(NetworkCommands.enable())
        await handler.execute_command(PageCommands.enable())
        await _drop_and_wait(handler, cdp_server)
        cdp_server.hang(NetworkMethod.ENABLE)
        await asyncio.wait_for(handler.execute_command({'method': BrowserMethod.GET_VERSION}), 2)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await handler.execute_command({'method': BrowserMethod.GET_VERSION})
        assert loop.time() - started < 0.2
    finally:
        await handler.close()

    methods = [command['method'] for command in cdp_server.received_commands]
    assert methods[-4:] == [
        NetworkMethod.ENABLE,
        PageMethod.ENABLE,
        BrowserMethod.GET_VERSION,
        BrowserMethod.GET_VERSION,
    ]
    assert len(cdp_server.commands_for(NetworkMethod.ENABLE)) == 2


@pytest.mark.asyncio
async def test_a_domain_enabled_again_meanwhile_survives_the_rejection_of_the_restore(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    handler._RESTORE_ANSWER_TIMEOUT = 0.3
    try:
        await handler.execute_command(NetworkCommands.enable())
        await _drop_and_wait(handler, cdp_server)
        cdp_server.hang(NetworkMethod.ENABLE)
        await handler.execute_command({'method': BrowserMethod.GET_VERSION})
        cdp_server.stop_hanging(NetworkMethod.ENABLE)
        await handler.execute_command(NetworkCommands.enable(max_total_buffer_size=1024))
        restore = cdp_server.commands_for(NetworkMethod.ENABLE)[1]
        await cdp_server.send_raw(
            json.dumps({'id': restore['id'], 'error': {'code': -32000, 'message': 'no'}})
        )
        await _wait_until(lambda: not handler._command_manager._pending_commands)
        await _drop_and_wait(handler, cdp_server)
        await handler.execute_command({'method': BrowserMethod.GET_VERSION})
    finally:
        await handler.close()

    replayed = cdp_server.commands_for(NetworkMethod.ENABLE)[-1]
    assert replayed['params'] == {'maxTotalBufferSize': 1024}


@pytest.mark.asyncio
async def test_close_while_the_domains_are_enabled_again_fails_the_waiting_command(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command(NetworkCommands.enable())
        await _drop_and_wait(handler, cdp_server)
        cdp_server.hang(NetworkMethod.ENABLE)
        cdp_server.hang(RuntimeMethod.EVALUATE)
        pending = asyncio.create_task(
            handler.execute_command({'method': RuntimeMethod.EVALUATE}, timeout=8)
        )
        await _wait_until(lambda: len(cdp_server.commands_for(NetworkMethod.ENABLE)) == 2)
        await handler.close()
        with pytest.raises(WebSocketConnectionClosed):
            await asyncio.wait_for(pending, timeout=2)
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_a_crash_while_the_domains_are_enabled_again_fails_the_command_at_once(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command(NetworkCommands.enable())
        await _drop_and_wait(handler, cdp_server)
        cdp_server.hang(NetworkMethod.ENABLE)
        cdp_server.hang(RuntimeMethod.EVALUATE)
        pending = asyncio.create_task(
            handler.execute_command({'method': RuntimeMethod.EVALUATE}, timeout=5)
        )
        await _wait_until(lambda: len(cdp_server.commands_for(NetworkMethod.ENABLE)) == 2)
        await cdp_server.push_event(InspectorEvent.TARGET_CRASHED)
        with pytest.raises(TargetCrashed):
            await asyncio.wait_for(pending, timeout=2)
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_domains_come_back_once_a_renderer_that_crashed_offline_is_reloaded(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        await handler.execute_command(NetworkCommands.enable())
        await cdp_server.push_event(InspectorEvent.TARGET_CRASHED)
        await _wait_until(lambda: handler.target_crashed)
        await _drop_and_wait(handler, cdp_server)
        await handler.execute_command(PageCommands.navigate('about:blank'))
        await cdp_server.push_event(InspectorEvent.TARGET_RELOADED_AFTER_CRASH)
        await _wait_until(lambda: not handler.target_crashed)
        await handler.execute_command({'method': RuntimeMethod.EVALUATE})
    finally:
        await handler.close()

    assert len(cdp_server.commands_for(NetworkMethod.ENABLE)) == 2


@pytest.mark.asyncio
async def test_enables_in_a_batch_are_kept_even_when_another_command_fails(cdp_server):
    cdp_server.set_error('Bad.method', -32601, "'Bad.method' wasn't found")
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        with pytest.raises(CommandFailed):
            await handler.execute_commands([
                NetworkCommands.enable(),
                {'method': 'Bad.method'},
                PageCommands.enable(),
            ])
        replayed = await _reconnect_after_drop(handler, cdp_server)
    finally:
        await handler.close()

    assert [command['method'] for command in replayed] == [
        NetworkMethod.ENABLE,
        PageMethod.ENABLE,
        BrowserMethod.GET_VERSION,
    ]


@pytest.mark.asyncio
async def test_close_during_the_handshake_leaves_no_connection_open():
    opened: list[ServerConnection] = []

    async def slow_handshake(connection, request):
        await asyncio.sleep(0.5)

    async def answer(connection: ServerConnection) -> None:
        opened.append(connection)
        async for raw in connection:
            await connection.send(json.dumps({'id': json.loads(raw)['id'], 'result': {}}))

    server = await serve(answer, '127.0.0.1', 0, process_request=slow_handshake)
    port = list(server.sockets)[0].getsockname()[1]
    handler = ConnectionHandler(ws_address=f'ws://127.0.0.1:{port}')
    try:
        pending = asyncio.create_task(
            handler.execute_command({'method': BrowserMethod.GET_VERSION})
        )
        await asyncio.sleep(0.1)
        await handler.close()
        with pytest.raises(ConnectionException):
            await asyncio.wait_for(pending, timeout=5)
        await asyncio.sleep(0.2)
        assert [connection for connection in opened if connection.state.name == 'OPEN'] == []
    finally:
        await handler.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_an_async_callback_sending_a_command_as_the_peer_closes_does_not_deadlock(
    cdp_server,
):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    finished: list[str] = []

    async def on_event(event: dict) -> None:
        try:
            await handler.execute_command({'method': BrowserMethod.GET_VERSION}, timeout=5)
        finally:
            finished.append(event['method'])

    try:
        await handler.execute_command(PageCommands.enable())
        await handler.register_callback('Custom.event', on_event)
        await cdp_server.push_event('Custom.event')
        await cdp_server.drop_connections()
        await _wait_until(lambda: finished == ['Custom.event'])
        result = await asyncio.wait_for(
            handler.execute_command({'method': BrowserMethod.GET_VERSION}), timeout=5
        )
        assert 'result' in result
    finally:
        await asyncio.wait_for(handler.close(), timeout=5)


@pytest.mark.asyncio
async def test_a_command_that_cannot_be_serialized_leaves_nothing_pending(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        with pytest.raises(TypeError):
            await handler.execute_command({
                'method': RuntimeMethod.EVALUATE,
                'params': {'expression': b'1'},
            })
        assert handler._command_manager._pending_commands == {}
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_cancelled_commands_leave_nothing_pending(cdp_server):
    cdp_server.hang(RuntimeMethod.EVALUATE)
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        tasks = [
            asyncio.create_task(handler.execute_command({'method': RuntimeMethod.EVALUATE}))
            for _ in range(5)
        ]
        await _wait_until(lambda: len(cdp_server.commands_for(RuntimeMethod.EVALUATE)) == 5)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert handler._command_manager._pending_commands == {}
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_an_address_lookup_the_browser_never_answers_fails_in_time(monkeypatch):
    monkeypatch.setattr(general, 'WS_ADDRESS_LOOKUP_TIMEOUT', 0.5)
    accepted: list[asyncio.StreamWriter] = []

    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        accepted.append(writer)
        await reader.read()

    server = await asyncio.start_server(silent, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    handler = ConnectionHandler(connection_port=port)
    try:
        with pytest.raises(ConnectionException):
            await asyncio.wait_for(
                handler.execute_command({'method': BrowserMethod.GET_VERSION}), 5
            )
    finally:
        await handler.close()
        for writer in accepted:
            writer.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_a_callback_that_closes_its_own_connection_runs_to_its_end(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    finished: list[bool] = []

    async def close_from_callback(_event):
        await handler.close()
        finished.append(True)

    try:
        await handler.execute_command(PageCommands.enable())
        await handler.register_callback(PageEvent.LOAD_EVENT_FIRED, close_from_callback)
        await cdp_server.push_event(PageEvent.LOAD_EVENT_FIRED)
        await _wait_until(lambda: finished == [True])
        await _wait_until(lambda: cdp_server.active_connections == 0)
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_ping_reports_false_when_the_peer_never_answers_the_ping(cdp_server):
    handler = ConnectionHandler(ws_address=cdp_server.ws_address)
    try:
        assert await handler.ping() is True
        cdp_server.freeze()
        started = asyncio.get_running_loop().time()
        assert await handler.ping(timeout=0.5) is False
        assert asyncio.get_running_loop().time() - started < 2
    finally:
        await handler.close()
