"""Exercise browser discovery over HTTP on an ephemeral loopback port."""

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pydoll.exceptions import InvalidResponse, NetworkError
from pydoll.utils import get_browser_ws_address


def _version_server(payload: dict[str, str], status: int = 200) -> TestServer:
    async def version(_request: web.Request) -> web.Response:
        return web.json_response(payload, status=status)

    app = web.Application()
    app.router.add_get('/json/version', version)
    return TestServer(app)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'address',
    ['ws://localhost:9222/devtools/browser/abc', 'wss://example.org/browser/xyz?session=123'],
)
async def test_discovery_uses_the_supplied_port_and_returns_the_advertised_address(address):
    async with _version_server({'webSocketDebuggerUrl': address}) as server:
        assert await get_browser_ws_address(server.port) == address


@pytest.mark.asyncio
async def test_missing_websocket_url():
    async with _version_server({'Browser': 'Chrome'}) as server:
        with pytest.raises(InvalidResponse):
            await get_browser_ws_address(server.port)


@pytest.mark.asyncio
async def test_http_error_takes_precedence_over_an_advertised_address():
    async with _version_server({'webSocketDebuggerUrl': 'ws://localhost/'}, status=404) as server:
        with pytest.raises(NetworkError):
            await get_browser_ws_address(server.port)
