"""Force the reader and the caller to be ready on the same loop turn."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from websockets.protocol import State

from pydoll.connection import ConnectionHandler
from pydoll.exceptions import CommandExecutionTimeout
from pydoll.protocol.browser.methods import BrowserMethod


def _responding_socket(cancel=False):
    sent = asyncio.Queue()

    async def send(payload):
        sent.put_nowait((asyncio.current_task(), json.loads(payload)['id']))

    async def recv():
        task, command_id = await sent.get()
        if cancel:
            # Cancel after the reader resolves the command but before its caller resumes.
            asyncio.get_running_loop().call_soon(task.cancel)
        return json.dumps({'id': command_id, 'result': {}})

    return AsyncMock(state=State.OPEN, send=send, recv=recv)


@pytest.mark.asyncio
@pytest.mark.parametrize('batch', [False, True], ids=['single', 'batch'])
async def test_cancellation_wins_when_the_last_reply_is_already_queued(batch):
    connect = AsyncMock(return_value=_responding_socket(cancel=True))
    async with ConnectionHandler(ws_address='ws://local', ws_connector=connect) as handler:
        command = {'method': BrowserMethod.GET_VERSION}
        send = handler.execute_commands([command]) if batch else handler.execute_command(command)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(send)
        assert not handler._command_manager._pending_commands


@pytest.mark.asyncio
@pytest.mark.parametrize('batch', [False, True], ids=['single', 'batch'])
@pytest.mark.parametrize('timeout', [0, -1])
async def test_expired_timeout_does_not_accept_a_reply_from_the_next_turn(batch, timeout):
    connect = AsyncMock(return_value=_responding_socket())
    async with ConnectionHandler(ws_address='ws://local', ws_connector=connect) as handler:
        command = {'method': BrowserMethod.GET_VERSION}
        with pytest.raises(CommandExecutionTimeout):
            if batch:
                await handler.execute_commands([command], timeout=timeout)
            else:
                await handler.execute_command(command, timeout=timeout)
        assert not handler._command_manager._pending_commands
