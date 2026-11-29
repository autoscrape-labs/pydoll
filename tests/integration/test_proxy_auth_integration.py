"""Pages load in full behind a proxy that requires credentials.

Pydoll answers the proxy's challenges through the Fetch domain, which pauses
every request until it is continued, so each paused request must be continued,
not only the first one. A paused navigation request keeps Page.navigate from
returning, so the tests bound each navigation themselves.
"""

from __future__ import annotations

import asyncio
import base64

import pytest
import pytest_asyncio

from pydoll.browser.chromium import Chrome
from pydoll.exceptions import NavigationError
from tests.browser_options import ci_options
from tests.integration._waits import wait_for_js_value

USER, PASSWORD = 'user', 'secret'
PAGE = (
    b'<!doctype html><title>page</title><link rel="stylesheet" href="/style.css">'
    b'<script src="/app.js"></script><img src="/pixel.gif">'
)
RESOURCES = {
    '/': ('text/html', PAGE),
    '/style.css': ('text/css', b'body { color: red }'),
    '/app.js': ('text/javascript', b'document.title = "script ran"'),
    '/pixel.gif': ('image/gif', base64.b64decode('R0lGODlhAQABAAAAACw=')),
}


class AuthProxy:
    """An HTTP proxy that requires Basic credentials and serves the page itself.

    Requests for an absolute URL are proxied requests and need the credentials;
    requests for a path come straight from Chrome, which does not send loopback
    addresses through the proxy, and are served without them, except ``/login``,
    which asks for credentials as a server, records any it is sent, and
    rejects all of them.
    """

    def __init__(self) -> None:
        self.proxied: list[str] = []
        self.sent_to_server: list[str] = []
        self._server: asyncio.Server | None = None
        self._expected = 'Basic ' + base64.b64encode(f'{USER}:{PASSWORD}'.encode()).decode()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, '127.0.0.1', 0)

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()

    @property
    def port(self) -> int:
        return self._server.sockets[0].getsockname()[1]

    @property
    def url(self) -> str:
        return f'http://{USER}:{PASSWORD}@127.0.0.1:{self.port}'

    async def _handle(self, reader, writer) -> None:
        try:
            head = await reader.readuntil(b'\r\n\r\n')
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()
            return
        lines = head.decode('latin-1').split('\r\n')
        target = lines[0].split(' ')[1]
        headers = dict(line.split(': ', 1) for line in lines[1:] if ': ' in line)
        if target.startswith('http://'):
            if headers.get('Proxy-Authorization') != self._expected:
                writer.write(
                    b'HTTP/1.1 407 Proxy Authentication Required\r\n'
                    b'Proxy-Authenticate: Basic realm="test"\r\n'
                    b'Content-Length: 0\r\nConnection: close\r\n\r\n'
                )
                await writer.drain()
                writer.close()
                return
            target = '/' + target.split('/', 3)[3]
            self.proxied.append(target)
        elif target == '/login':
            if 'Authorization' in headers:
                self.sent_to_server.append(headers['Authorization'])
            writer.write(
                b'HTTP/1.1 401 Unauthorized\r\n'
                b'WWW-Authenticate: Basic realm="site"\r\n'
                b'Content-Length: 0\r\nConnection: close\r\n\r\n'
            )
            await writer.drain()
            writer.close()
            return
        content_type, body = RESOURCES.get(target, ('text/plain', b''))
        response_head = (
            f'HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\n'
            f'Content-Length: {len(body)}\r\nConnection: close\r\n\r\n'
        )
        writer.write(response_head.encode() + body)
        await writer.drain()
        writer.close()


@pytest_asyncio.fixture
async def auth_proxy():
    proxy = AuthProxy()
    await proxy.start()
    try:
        yield proxy
    finally:
        await proxy.stop()


@pytest.mark.asyncio
async def test_every_tab_of_a_context_with_an_authenticated_proxy_loads(browser, auth_proxy):
    context_id = await browser.create_browser_context(proxy_server=auth_proxy.url)
    try:
        first_tab = await browser.new_tab(browser_context_id=context_id)
        second_tab = await browser.new_tab(browser_context_id=context_id)

        for tab in (first_tab, second_tab):
            auth_proxy.proxied.clear()

            await asyncio.wait_for(tab.go_to('http://site.test/'), timeout=30)

            assert set(RESOURCES) <= set(auth_proxy.proxied)
            await wait_for_js_value(tab, 'document.title', 'script ran')
    finally:
        await browser.delete_browser_context(context_id)


@pytest.mark.asyncio
async def test_no_tab_of_a_context_intercepts_after_one_answers_its_proxy_challenge(
    browser, auth_proxy
):
    context_id = await browser.create_browser_context(proxy_server=auth_proxy.url)
    try:
        first_tab = await browser.new_tab(browser_context_id=context_id)
        sibling_tab = await browser.new_tab(browser_context_id=context_id)
        await asyncio.wait_for(first_tab.go_to('http://site.test/'), timeout=30)

        later_tab = await browser.new_tab(browser_context_id=context_id)
        for tab in (sibling_tab, later_tab):
            auth_proxy.proxied.clear()
            await asyncio.wait_for(tab.go_to('http://site.test/'), timeout=30)
            assert set(RESOURCES) <= set(auth_proxy.proxied)

        assert not first_tab.fetch_events_enabled
        assert not sibling_tab.fetch_events_enabled
        assert not later_tab.fetch_events_enabled
    finally:
        await browser.delete_browser_context(context_id)


@pytest.mark.asyncio
async def test_context_tabs_navigating_together_all_load(browser, auth_proxy):
    context_id = await browser.create_browser_context(proxy_server=auth_proxy.url)
    try:
        tabs = [await browser.new_tab(browser_context_id=context_id) for _ in range(4)]

        await asyncio.wait_for(
            asyncio.gather(*(tab.go_to('http://site.test/') for tab in tabs)), timeout=30
        )

        for tab in tabs:
            await wait_for_js_value(tab, 'document.title', 'script ran')
            assert not tab.fetch_events_enabled
    finally:
        await browser.delete_browser_context(context_id)


@pytest.mark.asyncio
async def test_closed_tabs_are_not_kept_for_context_proxy_auth(browser, auth_proxy):
    context_id = await browser.create_browser_context(proxy_server=auth_proxy.url)
    try:
        kept_tab = await browser.new_tab(browser_context_id=context_id)
        closed_tab = await browser.new_tab(browser_context_id=context_id)

        await closed_tab.close()

        assert [tab for tab, _ in browser._context_proxy_auth_tabs[context_id]] == [kept_tab]
    finally:
        await browser.delete_browser_context(context_id)


@pytest.mark.asyncio
async def test_a_server_challenge_gets_no_proxy_credentials_in_a_context(browser, auth_proxy):
    context_id = await browser.create_browser_context(proxy_server=auth_proxy.url)
    try:
        tab = await browser.new_tab(browser_context_id=context_id)
        with pytest.raises(NavigationError, match='ERR_INVALID_AUTH_CREDENTIALS'):
            await asyncio.wait_for(
                tab.go_to(f'http://127.0.0.1:{auth_proxy.port}/login'), timeout=30
            )

        await asyncio.wait_for(tab.go_to('http://site.test/'), timeout=30)

        assert auth_proxy.sent_to_server == []
        assert set(RESOURCES) <= set(auth_proxy.proxied)
    finally:
        await browser.delete_browser_context(context_id)


@pytest.mark.asyncio
async def test_authenticated_browser_proxy_loads_pages_after_a_request_it_does_not_challenge(
    auth_proxy,
):
    options = ci_options()
    options.add_argument(f'--proxy-server={auth_proxy.url}')
    async with Chrome(options=options) as browser:
        tab = await browser.start()
        await asyncio.wait_for(tab.go_to(f'http://127.0.0.1:{auth_proxy.port}/'), timeout=30)

        await asyncio.wait_for(tab.go_to('http://site.test/'), timeout=30)

        assert set(RESOURCES) <= set(auth_proxy.proxied)
        await wait_for_js_value(tab, 'document.title', 'script ran')


@pytest.mark.asyncio
async def test_a_server_challenge_gets_no_proxy_credentials_browser_wide(auth_proxy):
    options = ci_options()
    options.add_argument(f'--proxy-server={auth_proxy.url}')
    async with Chrome(options=options) as browser:
        tab = await browser.start()
        with pytest.raises(NavigationError, match='ERR_INVALID_AUTH_CREDENTIALS'):
            await asyncio.wait_for(
                tab.go_to(f'http://127.0.0.1:{auth_proxy.port}/login'), timeout=30
            )

        await asyncio.wait_for(tab.go_to('http://site.test/'), timeout=30)

        assert auth_proxy.sent_to_server == []
        assert set(RESOURCES) <= set(auth_proxy.proxied)
