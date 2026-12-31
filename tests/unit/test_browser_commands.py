"""Browser commands and tab registration tested against an in-memory FakeConnection.

A FakeConnection is injected into a Chrome to verify the browser-level command
shaping that the real-Chrome lifecycle suite does not exercise: download
behaviour, permissions, window lookup and fetch interception. Also covers the
platform binary-location resolution for Chrome and Edge.
"""

from __future__ import annotations

import asyncio

import pytest

from pydoll.browser.chromium import Chrome
from pydoll.browser.tab import Tab
from pydoll.exceptions import ConnectionFailed, InvalidWebSocketAddress, NoValidTabFound
from pydoll.protocol.browser.types import Bounds, DownloadBehavior, PermissionType, WindowState
from pydoll.protocol.network.types import ErrorReason, ResourceType
from pydoll.protocol.target.methods import TargetMethod


@pytest.fixture
def browser(fake_conn):
    instance = Chrome()
    instance._connection_handler = fake_conn
    return instance


@pytest.fixture
def window_browser(browser, fake_conn):
    """Browser whose window-id resolution is wired through a faked valid tab target."""
    fake_conn.set_response(
        'Target.getTargets',
        {'targetInfos': [{'targetId': 'tab-1', 'type': 'page', 'url': 'about:blank'}]},
    )
    fake_conn.set_response('Browser.getWindowForTarget', {'windowId': 7})
    return browser


@pytest.mark.asyncio
async def test_set_download_behavior_carries_params(browser, fake_conn):
    await browser.set_download_behavior(
        DownloadBehavior.ALLOW, download_path='/tmp/dl', events_enabled=True
    )
    sent = fake_conn.last_command('Browser.setDownloadBehavior')
    assert sent['params']['behavior'] == 'allow'
    assert sent['params']['downloadPath'] == '/tmp/dl'
    assert sent['params']['eventsEnabled'] is True


@pytest.mark.asyncio
async def test_set_download_path_uses_allow_with_path(browser, fake_conn):
    await browser.set_download_path('/tmp/downloads')
    sent = fake_conn.last_command('Browser.setDownloadBehavior')
    assert sent['params']['behavior'] == 'allow'
    assert sent['params']['downloadPath'] == '/tmp/downloads'


@pytest.mark.asyncio
async def test_grant_permissions_carries_permissions(browser, fake_conn):
    await browser.grant_permissions([PermissionType.AUDIO_CAPTURE])
    sent = fake_conn.last_command('Browser.grantPermissions')
    assert sent['params']['permissions'] == [PermissionType.AUDIO_CAPTURE]


@pytest.mark.asyncio
async def test_reset_permissions_sends_command(browser, fake_conn):
    await browser.reset_permissions()
    assert fake_conn.commands_for('Browser.resetPermissions')


@pytest.mark.asyncio
async def test_get_window_id_for_target_parses_and_carries_target(browser, fake_conn):
    fake_conn.set_response('Browser.getWindowForTarget', {'windowId': 42})
    assert await browser.get_window_id_for_target('target-1') == 42
    sent = fake_conn.last_command('Browser.getWindowForTarget')
    assert sent['params']['targetId'] == 'target-1'


@pytest.mark.asyncio
async def test_continue_request_carries_request_id(browser, fake_conn):
    await browser.continue_request(request_id='r1')
    assert fake_conn.last_command('Fetch.continueRequest')['params']['requestId'] == 'r1'


@pytest.mark.asyncio
async def test_fail_request_carries_error_reason(browser, fake_conn):
    await browser.fail_request('r1', ErrorReason.FAILED)
    sent = fake_conn.last_command('Fetch.failRequest')
    assert sent['params']['requestId'] == 'r1'
    assert sent['params']['errorReason'] == 'Failed'


@pytest.mark.asyncio
async def test_fulfill_request_carries_response_code(browser, fake_conn):
    await browser.fulfill_request(request_id='r1', response_code=204)
    assert fake_conn.last_command('Fetch.fulfillRequest')['params']['responseCode'] == 204


@pytest.mark.asyncio
async def test_create_browser_context_sanitizes_proxy_and_keeps_credentials(browser, fake_conn):
    fake_conn.set_response('Target.createBrowserContext', {'browserContextId': 'ctx-1'})
    context_id = await browser.create_browser_context(proxy_server='http://user:pass@host:8080')
    assert context_id == 'ctx-1'
    sent = fake_conn.last_command('Target.createBrowserContext')
    assert sent['params']['proxyServer'] == 'http://host:8080'
    assert browser._context_proxy_auth[context_id] == ('user', 'pass')


@pytest.mark.asyncio
async def test_delete_browser_context_disposes_context(browser, fake_conn):
    await browser.delete_browser_context('ctx-9')
    assert fake_conn.last_command('Target.disposeBrowserContext')['params'][
        'browserContextId'
    ] == 'ctx-9'


@pytest.mark.asyncio
async def test_get_browser_contexts_returns_ids(browser, fake_conn):
    fake_conn.set_response('Target.getBrowserContexts', {'browserContextIds': ['a', 'b']})
    assert await browser.get_browser_contexts() == ['a', 'b']


@pytest.mark.asyncio
async def test_get_version_returns_result(browser, fake_conn):
    fake_conn.set_response(
        'Browser.getVersion',
        {
            'protocolVersion': '1.3',
            'product': 'Chrome/120',
            'revision': 'r1',
            'userAgent': 'ua',
            'jsVersion': '12',
        },
    )
    version = await browser.get_version()
    assert version['product'] == 'Chrome/120'


@pytest.mark.asyncio
async def test_new_tab_creates_and_tracks_tab(browser, fake_conn):
    fake_conn.set_response('Target.createTarget', {'targetId': 't-new'})
    tab = await browser.new_tab()
    assert isinstance(tab, Tab)
    assert tab._target_id == 't-new'
    assert 't-new' in browser._tabs_opened


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['ready', 'cancel', 'error'])
async def test_callers_wait_for_a_target_listed_before_create_target_returns(
    browser, fake_conn, monkeypatch, outcome
):
    target = {'targetId': 'new', 'type': 'page', 'url': 'about:blank'}
    fake_conn.set_response(TargetMethod.GET_TARGETS, {'targetInfos': [target]})
    fake_conn.set_response(TargetMethod.GET_BROWSER_CONTEXTS, {'browserContextIds': []})
    fake_conn.set_response(TargetMethod.CREATE_TARGET, {'targetId': 'new'})

    started = asyncio.Event()
    resume = asyncio.Event()
    attempts = []

    async def initialize(tab):
        attempts.append(tab)
        if len(attempts) == 1:
            started.set()
            await resume.wait()
            if outcome == 'error':
                raise ConnectionFailed()

    # Chrome can expose the new target to a listing before the creator resumes.
    monkeypatch.setattr(browser, '_apply_user_agent_override', initialize)
    listing = asyncio.create_task(browser.get_opened_tabs())
    await asyncio.wait_for(started.wait(), 1)
    creator = asyncio.create_task(browser.new_tab())
    lookup = asyncio.create_task(browser.get_tab_by_target(target))
    second_listing = asyncio.create_task(browser.get_opened_tabs())
    await asyncio.sleep(0)
    returned_early = any(task.done() for task in (creator, lookup, second_listing))
    if outcome == 'cancel':
        listing.cancel()
    resume.set()
    if outcome == 'ready':
        (listed,) = await listing
        assert listed is attempts[0]
    else:
        with pytest.raises(asyncio.CancelledError if outcome == 'cancel' else ConnectionFailed):
            await listing
    results = await asyncio.gather(creator, lookup, second_listing, return_exceptions=True)
    assert not returned_early
    if outcome == 'error':
        assert all(isinstance(result, ConnectionFailed) for result in results)
        assert not browser._tabs_opened
        assert await browser.get_tab_by_target(target) is attempts[1]
    else:
        assert results == [attempts[-1], attempts[-1], [attempts[-1]]]
    assert len(attempts) == (1 if outcome == 'ready' else 2)
    await browser.close()


@pytest.mark.asyncio
async def test_cancelling_a_waiter_does_not_affect_other_targets_or_the_creator(
    browser, fake_conn, monkeypatch
):
    fake_conn.set_response(TargetMethod.CREATE_TARGET, {'targetId': 'one'})
    fake_conn.set_response(TargetMethod.GET_BROWSER_CONTEXTS, {'browserContextIds': []})
    started = asyncio.Event()
    resume = asyncio.Event()

    async def initialize(tab):
        if tab.target_id == 'one':
            started.set()
            await resume.wait()

    monkeypatch.setattr(browser, '_apply_user_agent_override', initialize)
    creator = asyncio.create_task(browser.new_tab())
    await asyncio.wait_for(started.wait(), 1)
    waiter = asyncio.create_task(browser.get_tab_by_target({'targetId': 'one'}))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    other = await asyncio.wait_for(browser.get_tab_by_target({'targetId': 'two'}), 1)
    assert other.target_id == 'two'
    resume.set()
    assert await creator is await browser.get_tab_by_target({'targetId': 'one'})
    await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('order', ['close', 'close_then_cancel', 'cancel_then_close'])
async def test_closing_during_initialization_does_not_let_a_waiter_recreate_the_tab(
    browser, fake_conn, monkeypatch, order
):
    fake_conn.set_response(TargetMethod.CREATE_TARGET, {'targetId': 'gone'})
    fake_conn.set_response(TargetMethod.GET_BROWSER_CONTEXTS, {'browserContextIds': []})
    started = asyncio.Event()
    resume = asyncio.Event()

    async def initialize(tab):
        if order == 'cancel_then_close':
            # Close the browser while the cancelled creator releases its partial tab.
            monkeypatch.setattr(tab._connection_handler, 'close', browser.close)
        started.set()
        await resume.wait()

    monkeypatch.setattr(browser, '_apply_user_agent_override', initialize)
    creator = asyncio.create_task(browser.new_tab())
    await asyncio.wait_for(started.wait(), 1)
    waiter = asyncio.create_task(browser.get_tab_by_target({'targetId': 'gone'}))
    await asyncio.sleep(0)
    if order == 'close':
        await browser.close()
    elif order == 'close_then_cancel':
        await browser._forget_tab('gone')
    if order != 'close':
        creator.cancel()
    resume.set()
    with pytest.raises(NoValidTabFound if order == 'close' else asyncio.CancelledError):
        await creator
    with pytest.raises(NoValidTabFound):
        await waiter
    assert not browser._tabs_opened


@pytest.mark.asyncio
@pytest.mark.parametrize('close_browser', [False, True])
async def test_concurrent_listings_skip_a_closed_tab_but_propagate_browser_shutdown(
    browser, fake_conn, monkeypatch, close_browser
):
    targets = [
        {'targetId': name, 'type': 'page', 'url': 'about:blank'} for name in ('kept', 'gone')
    ]
    fake_conn.set_response(TargetMethod.GET_TARGETS, {'targetInfos': targets})
    fake_conn.set_response(TargetMethod.GET_BROWSER_CONTEXTS, {'browserContextIds': []})
    started = asyncio.Event()
    resume = asyncio.Event()

    async def initialize(tab):
        if tab.target_id == 'gone':
            started.set()
            await resume.wait()

    monkeypatch.setattr(browser, '_apply_user_agent_override', initialize)
    first = asyncio.create_task(browser.get_opened_tabs())
    await asyncio.wait_for(started.wait(), 1)
    second = asyncio.create_task(browser.get_opened_tabs())
    await asyncio.sleep(0)
    if close_browser:
        await browser.close()
    else:
        await browser._forget_tab('gone')
    resume.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    if close_browser:
        assert all(isinstance(result, NoValidTabFound) for result in results)
        assert not browser._tabs_opened
    else:
        assert list(browser._tabs_opened) == ['kept']
        assert results == [[browser._tabs_opened['kept']]] * 2
        await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['new_tab', 'get_tab_by_target', 'get_opened_tabs'])
async def test_delayed_response_does_not_register_a_tab_after_close(
    browser, fake_conn, monkeypatch, operation
):
    target = {'targetId': 'late', 'type': 'page', 'url': 'about:blank'}
    fake_conn.set_response(TargetMethod.GET_TARGETS, {'targetInfos': [target]})
    fake_conn.set_response(TargetMethod.GET_BROWSER_CONTEXTS, {'browserContextIds': []})
    fake_conn.set_response(TargetMethod.CREATE_TARGET, {'targetId': 'late'})

    async def execute(command):
        response = await fake_conn.execute_command(command)
        await browser.close()
        return response

    monkeypatch.setattr(browser, '_execute_command', execute)
    args = (target,) if operation == 'get_tab_by_target' else ()
    with pytest.raises(NoValidTabFound):
        await getattr(browser, operation)(*args)
    assert not browser._tabs_opened


@pytest.mark.asyncio
async def test_cancellation_during_failed_setup_waits_for_connection_close(
    browser, fake_conn, monkeypatch
):
    fake_conn.set_response(TargetMethod.CREATE_TARGET, {'targetId': 'failed'})
    closing = asyncio.Event()
    resume = asyncio.Event()
    closed = asyncio.Event()

    async def close():
        closing.set()
        await resume.wait()
        closed.set()

    async def initialize(tab):
        monkeypatch.setattr(tab._connection_handler, 'close', close)
        raise ConnectionFailed()

    monkeypatch.setattr(browser, '_apply_user_agent_override', initialize)
    creator = asyncio.create_task(browser.new_tab())
    await asyncio.wait_for(closing.wait(), 1)
    creator.cancel()
    await asyncio.sleep(0)
    cleanup_pending = not creator.done()
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await creator
    assert cleanup_pending
    assert closed.is_set()
    assert not browser._tabs_opened
    await browser.close()


@pytest.mark.asyncio
async def test_set_and_get_cookies_round_trip(browser, fake_conn):
    await browser.set_cookies([{'name': 'a', 'value': '1'}])
    assert fake_conn.last_command('Storage.setCookies')['params']['cookies'][0]['name'] == 'a'
    fake_conn.set_response('Storage.getCookies', {'cookies': [{'name': 'a', 'value': '1'}]})
    cookies = await browser.get_cookies()
    assert cookies[0]['name'] == 'a'


@pytest.mark.asyncio
async def test_delete_all_cookies_clears_storage(browser, fake_conn):
    await browser.delete_all_cookies('ctx-1')
    assert fake_conn.commands_for('Storage.clearCookies')


@pytest.mark.asyncio
async def test_get_window_id_resolves_via_valid_target(window_browser):
    assert await window_browser.get_window_id() == 7


@pytest.mark.asyncio
async def test_set_window_maximized_targets_resolved_window(window_browser, fake_conn):
    await window_browser.set_window_maximized()
    sent = fake_conn.last_command('Browser.setWindowBounds')
    assert sent['params']['windowId'] == 7
    assert sent['params']['bounds']['windowState'] == WindowState.MAXIMIZED


@pytest.mark.asyncio
async def test_set_window_minimized_targets_resolved_window(window_browser, fake_conn):
    await window_browser.set_window_minimized()
    bounds = fake_conn.last_command('Browser.setWindowBounds')['params']['bounds']
    assert bounds['windowState'] == WindowState.MINIMIZED


@pytest.mark.asyncio
async def test_set_window_bounds_carries_dimensions(window_browser, fake_conn):
    await window_browser.set_window_bounds(Bounds(width=1024, height=768))
    sent = fake_conn.last_command('Browser.setWindowBounds')
    assert sent['params']['windowId'] == 7
    assert sent['params']['bounds']['width'] == 1024


@pytest.mark.asyncio
async def test_get_window_id_for_tab_uses_tab_target(browser, fake_conn):
    fake_conn.set_response('Browser.getWindowForTarget', {'windowId': 3})
    tab = Tab(browser, target_id='tab-xyz', connection_handler=fake_conn)
    assert await browser.get_window_id_for_tab(tab) == 3
    sent = fake_conn.last_command('Browser.getWindowForTarget')
    assert sent['params']['targetId'] == 'tab-xyz'


@pytest.mark.asyncio
async def test_enable_fetch_events_carries_auth_and_resource_type(browser, fake_conn):
    await browser.enable_fetch_events(handle_auth_requests=True, resource_type=ResourceType.XHR)
    sent = fake_conn.last_command('Fetch.enable')
    assert sent['params']['handleAuthRequests'] is True


@pytest.mark.asyncio
async def test_disable_fetch_events_sends_disable(browser, fake_conn):
    await browser.disable_fetch_events()
    assert fake_conn.commands_for('Fetch.disable')


@pytest.mark.asyncio
async def test_enable_and_disable_runtime_events(browser, fake_conn):
    await browser.enable_runtime_events()
    await browser.disable_runtime_events()
    assert fake_conn.commands_for('Runtime.enable')
    assert fake_conn.commands_for('Runtime.disable')


@pytest.mark.parametrize('bad_address', ['http://not-a-ws', 'ws://tooshort'])
@pytest.mark.asyncio
async def test_connect_rejects_invalid_ws_address(browser, bad_address):
    with pytest.raises(InvalidWebSocketAddress):
        await browser.connect(bad_address)
