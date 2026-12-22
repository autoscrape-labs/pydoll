from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import shutil
from abc import ABC, abstractmethod
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING, Any, Awaitable, Callable, overload
from urllib.parse import urlsplit, urlunsplit

from pydoll.browser.managers import (
    BrowserProcessManager,
    ProxyManager,
    TempDirectoryManager,
)
from pydoll.browser.tab import Tab
from pydoll.commands import (
    BrowserCommands,
    EmulationCommands,
    FetchCommands,
    RuntimeCommands,
    StorageCommands,
    TargetCommands,
)
from pydoll.connection import ConnectionHandler
from pydoll.exceptions import (
    BrowserNotRunning,
    CommandFailed,
    FailedToStartBrowser,
    InvalidConnectionPort,
    InvalidWebSocketAddress,
    MissingTargetOrWebSocket,
    NoValidTabFound,
    PydollException,
)
from pydoll.protocol.browser.types import DownloadBehavior
from pydoll.protocol.fetch.events import FetchEvent
from pydoll.protocol.fetch.types import AuthChallengeResponseType, AuthChallengeSource
from pydoll.protocol.target.events import TargetEvent
from pydoll.protocol.target.types import FilterEntry
from pydoll.utils import PollInterval, find_free_port, is_port_free
from pydoll.utils.fingerprint_builder import build_fingerprint_worker_js
from pydoll.utils.user_agent_parser import ParsedUserAgent, UserAgentParser

if TYPE_CHECKING:
    from tempfile import TemporaryDirectory

    from pydoll.browser.interfaces import BrowserOptionsManager, Options
    from pydoll.protocol.base import (
        Command,
        EmptyResponse,
        Response,
        T_CommandParams,
        T_CommandResponse,
    )
    from pydoll.protocol.browser.methods import (
        GetVersionResponse,
        GetVersionResult,
        GetWindowForTargetResponse,
    )
    from pydoll.protocol.browser.types import Bounds, PermissionType
    from pydoll.protocol.fetch.events import AuthRequiredEvent, RequestPausedEvent
    from pydoll.protocol.fetch.types import HeaderEntry
    from pydoll.protocol.fingerprint.types import FingerprintConfig
    from pydoll.protocol.network.types import (
        Cookie,
        CookieParam,
        ErrorReason,
        RequestMethod,
        ResourceType,
    )
    from pydoll.protocol.storage.methods import GetCookiesResponse
    from pydoll.protocol.target.methods import (
        CreateBrowserContextResponse,
        CreateTargetResponse,
        GetBrowserContextsResponse,
        GetTargetsResponse,
    )
    from pydoll.protocol.target.types import TargetInfo

logger = logging.getLogger(__name__)


class Browser(ABC):  # noqa: PLR0904
    """
    Abstract base class for browser automation using Chrome DevTools Protocol.

    Provides comprehensive browser control including lifecycle management,
    context handling, network interception, cookie management, and CDP commands.
    """

    _STOP_RESPONSIVE_TIMEOUT = 2
    """Seconds stop() waits for the browser to answer before ending it without CDP."""

    _BROWSER_CLOSE_TIMEOUT = 10
    """Seconds stop() waits for Browser.close before ending the process anyway."""

    _MIN_PROBE_TIMEOUT = 0.5
    """Shortest time a liveness probe waits for its answer, even past the polling deadline."""

    def __init__(
        self,
        options_manager: BrowserOptionsManager,
        connection_port: int | None = None,
        proxy_manager: ProxyManager | None = None,
        browser_process_manager: BrowserProcessManager | None = None,
        temp_directory_manager: TempDirectoryManager | None = None,
        connection_handler: ConnectionHandler | None = None,
    ):
        """
        Initialize browser instance with configuration.

        Args:
            options_manager: Manages browser options initialization and defaults.
                Must implement initialize_options() and add_default_arguments().
            connection_port: CDP WebSocket port. A free port chosen by the OS if None.
            proxy_manager: Proxy manager; built from options when omitted.
            browser_process_manager: Process manager; default when omitted.
            temp_directory_manager: Temp directory manager; default when omitted.
            connection_handler: Browser-level connection handler; built from the
                connection port when omitted (mainly for testing).

        Note:
            Call start() to actually launch the browser.
        """
        self._validate_connection_port(connection_port)
        self.options: Options = options_manager.initialize_options()
        self._proxy_manager = proxy_manager or ProxyManager(self.options)
        self._connection_port = connection_port if connection_port else find_free_port()
        self._browser_process_manager = browser_process_manager or BrowserProcessManager()
        self._temp_directory_manager = temp_directory_manager or TempDirectoryManager()
        self._ws_address: str | None = None
        self._connection_handler = connection_handler or ConnectionHandler(
            self._connection_port, max_message_size=self.options.max_message_size
        )
        self._backup_preferences_dir = ''
        self._tabs_opened: dict[str, Tab] = {}
        self._context_proxy_auth: dict[str, tuple[str, str]] = {}
        self._context_proxy_auth_tabs: dict[str, list[tuple[Tab, list[int]]]] = {}
        self._context_fingerprints: dict[str | None, 'FingerprintConfig'] = {}
        self._context_worker_callbacks: dict[str | None, int] = {}
        self._fingerprint_fetch_callback: int | None = None
        logger.debug(
            'Browser initialized: port=%s, headless=%s',
            self._connection_port,
            getattr(self.options, 'headless', None),
        )

    async def __aenter__(self) -> 'Browser':
        """Async context manager entry."""
        logger.debug('Entering browser async context')
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit with cleanup."""
        logger.debug('Exiting browser async context: exc_type=%s', exc_type)
        if self._backup_preferences_dir:
            logger.debug('Restoring backup preferences directory: %s', self._backup_preferences_dir)
            user_data_dir = self._get_user_data_dir()
            if user_data_dir:
                shutil.copy2(
                    self._backup_preferences_dir,
                    os.path.join(user_data_dir, 'Default', 'Preferences'),
                )
        with suppress(BrowserNotRunning):
            await self.stop()

        await self._close_connections()

    async def connect(self, ws_address: str) -> Tab:
        """
        Connect to browser using WebSocket address. When we set
        the _ws_address attribute, the connection handler will use
        this address instead of resolving it from the connection port.

        Args:
            ws_address: WebSocket address of the browser.

        Returns:
            The first tab in the list of opened tabs.

        Note:
            You are supposed to use this method only if you want to connect to a browser
            that is already running.
        """
        logger.info('Connecting to browser via WebSocket: %s', ws_address)
        await self._setup_ws_address(ws_address)
        tabs = await self.get_opened_tabs()
        logger.info('Connected. Tabs available: %s', len(tabs))
        if not tabs:
            raise NoValidTabFound('No tabs available on remote browser')
        return tabs[0]

    async def start(self) -> Tab:
        """
        Start browser process and establish CDP connection.

        Returns:
            Initial tab for interaction.

        A start that fails or is cancelled at any point after the process was
        launched ends that process and removes its temporary profile before the
        error propagates.

        Raises:
            FailedToStartBrowser: If the browser this object started is still
                running, if another process already listens on the debugging
                port, or if the executable cannot be launched, exits before
                answering, or does not answer within ``options.start_timeout``.
                The message carries the exit code and the last lines the browser
                wrote to stderr, which is where Chrome explains what went wrong.
        """
        if self._browser_process_manager.was_launched() and (
            self._browser_process_manager.exit_code() is None
        ):
            raise FailedToStartBrowser(
                'The browser is already running; call stop() before starting it again'
            )
        if not is_port_free(self._connection_port):
            raise FailedToStartBrowser(
                f'Port {self._connection_port} is already in use, probably by another '
                f'browser. Pass a different connection_port, or use connect() to drive '
                f'the browser that listens on it'
            )
        binary_location = self.options.binary_location or self._get_default_binary_location()
        logger.debug('Resolved binary location: %s', binary_location)

        self._setup_user_dir()
        logger.debug('User data directory configured')
        proxy_config = self._proxy_manager.get_proxy_credentials()

        logger.info('Starting browser process on port %s', self._connection_port)
        try:
            self._browser_process_manager.start_browser_process(
                binary_location, self._connection_port, self.options.arguments
            )
            await self._verify_browser_running()
            logger.info('Browser process started and responsive')
            await self._configure_proxy(proxy_config[0], proxy_config[1])

            valid_tab_id = await self._get_valid_tab_id(await self.get_targets())
            tab = Tab(self, target_id=valid_tab_id, connection_port=self._connection_port)
            self._tabs_opened[valid_tab_id] = tab
            await self._setup_worker_user_agent_override()
            await self._apply_user_agent_override(tab)
        except BaseException:
            await self._release_browser()
            raise
        logger.info('Initial tab attached: %s', valid_tab_id)
        return tab

    async def stop(self):
        """
        Stop the browser and clean up what start() left behind.

        Asks the browser to close with ``Browser.close`` while it still
        answers, then ends the process start() launched, closes the WebSocket
        connection and removes the temporary profile. A browser that crashed
        or froze cannot answer, so it is ended without CDP, and
        ``Browser.close`` gets a short timeout after which the process is
        ended anyway. Either way nothing is left behind, even when stop() is
        cancelled midway: the cleanup completes before the cancellation
        propagates.

        Only a browser this object launched, or reached with ``connect()``,
        is asked to close: after a start() refused because another browser
        holds the port, that browser is left alone.

        Raises:
            BrowserNotRunning: If there is nothing to stop: no process was
                launched and no browser reached with ``connect()`` answers.
        """
        launched = self._browser_process_manager.was_launched()
        connected = self._ws_address is not None
        try:
            exited = self._browser_process_manager.exit_code() is not None
            responsive = (
                (launched or connected)
                and not exited
                and await self._is_browser_running(timeout=self._STOP_RESPONSIVE_TIMEOUT)
            )
            if not launched and not responsive:
                logger.error('Stop called but browser is not running')
                raise BrowserNotRunning()

            logger.info('Stopping browser process')
            if responsive:
                await self._request_browser_close()
            else:
                logger.warning('Browser does not answer; ending its process without Browser.close')
        finally:
            await self._release_browser()
        logger.info('Browser process stopped and resources cleaned up')

    async def _release_browser(self) -> None:
        """End the launched process, close every connection and remove the temporary profile.

        Safe to run when nothing was launched or the process already exited.
        The release runs in its own task and is waited for even when the
        caller is cancelled meanwhile (a timeout, a second Ctrl-C), so it
        always finishes; the cancellation is raised once it has.
        """
        release = asyncio.ensure_future(self._end_process_and_connections())
        cancelled = False
        while not release.done():
            try:
                await asyncio.shield(release)
            except asyncio.CancelledError:
                cancelled = True
        release.result()
        if cancelled:
            raise asyncio.CancelledError()

    async def _end_process_and_connections(self) -> None:
        """End the process, close the connections and remove the profile, in that order.

        A step that fails does not keep the later ones from running; its error
        propagates once they have.
        """
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(None, self._browser_process_manager.stop_process)
        finally:
            try:
                await self._close_connections()
            finally:
                await loop.run_in_executor(None, self._temp_directory_manager.cleanup)

    async def _close_connections(self) -> None:
        """Close the connection of every Tab handed out, then the browser-level one.

        Closed together, so a browser that stopped answering costs one close
        timeout instead of one per tab.
        """
        await asyncio.gather(
            *(self._forget_tab(target_id) for target_id in list(self._tabs_opened))
        )
        await self._connection_handler.close()

    async def _request_browser_close(self) -> None:
        """Ask the browser to close, giving up after a short timeout.

        A browser that dies or freezes meanwhile must not keep stop() from
        ending its process, so a failure is logged and shutdown goes on.
        """
        try:
            await self._execute_command(
                BrowserCommands.close(), timeout=self._BROWSER_CLOSE_TIMEOUT
            )
        except (PydollException, OSError) as exc:
            logger.warning('Browser.close did not complete (%s); ending the process', exc)

    async def close(self):
        """
        Closes the WebSocket connections and releases resources.

        The connections of the tabs this browser handed out are closed too, and
        the tabs are dropped from it.
        """
        logger.info('Closing browser WebSocket connection')
        await self._close_connections()

    async def create_browser_context(
        self, proxy_server: str | None = None, proxy_bypass_list: str | None = None
    ) -> str:
        """
        Create isolated browser context (like incognito).

        Browser contexts provide isolated storage and don't share session data.
        Multiple contexts can exist simultaneously.

        Args:
            proxy_server: Optional proxy for this context only (scheme://host:port).
            proxy_bypass_list: Comma-separated hosts that bypass proxy.

        Returns:
            Browser context ID for use with other methods.
        """
        # If proxy_server contains credentials, strip them and store per-context auth
        sanitized_proxy = proxy_server
        extracted_auth: tuple[str, str] | None = None
        if proxy_server:
            sanitized_proxy, extracted_auth = self._sanitize_proxy_and_extract_auth(proxy_server)
            logger.debug(
                'Creating browser context with proxy: %s(credentials provided=%s)',
                sanitized_proxy,
                bool(extracted_auth),
            )

        response: CreateBrowserContextResponse = await self._execute_command(
            TargetCommands.create_browser_context(
                proxy_server=sanitized_proxy,
                proxy_bypass_list=proxy_bypass_list,
            )
        )
        context_id = response['result']['browserContextId']
        if extracted_auth:
            self._context_proxy_auth[context_id] = extracted_auth
        logger.info('Created browser context: %s', context_id)
        return context_id

    async def delete_browser_context(self, browser_context_id: str):
        """
        Delete browser context and all associated tabs/resources.

        Removes all storage (cookies, localStorage, etc.) and closes all tabs.
        The default browser context cannot be deleted.

        Note:
            Closes all associated tabs immediately. Their Tab objects are
            dropped from the browser and their connections closed, so they
            release their callbacks and network logs.
        """
        logger.info('Deleting browser context: %s', browser_context_id)
        self._context_proxy_auth.pop(browser_context_id, None)
        self._context_proxy_auth_tabs.pop(browser_context_id, None)
        self._context_fingerprints.pop(browser_context_id, None)
        worker_callback_id = self._context_worker_callbacks.pop(browser_context_id, None)
        if worker_callback_id is not None:
            await self.remove_callback(worker_callback_id)
        response: Response[EmptyResponse] = await self._execute_command(
            TargetCommands.dispose_browser_context(browser_context_id)
        )
        for target_id, tab in list(self._tabs_opened.items()):
            if tab.browser_context_id == browser_context_id:
                await self._forget_tab(target_id)
        return response

    async def get_browser_contexts(self) -> list[str]:
        """Get all browser context IDs including the default context."""
        response: GetBrowserContextsResponse = await self._execute_command(
            TargetCommands.get_browser_contexts()
        )
        logger.debug('Fetched %s browser contexts', len(response['result']['browserContextIds']))
        return response['result']['browserContextIds']

    async def new_tab(self, url: str = '', browser_context_id: str | None = None) -> Tab:
        """
        Create new tab for page interaction.

        Args:
            url: Initial URL (about:blank if empty).
            browser_context_id: Context to create tab in (default if None).

        Returns:
            Tab instance for page navigation and element interaction.
        """
        logger.info('Creating new tab (context=%s)', browser_context_id)
        response: CreateTargetResponse = await self._execute_command(
            TargetCommands.create_target(
                browser_context_id=browser_context_id,
            )
        )
        target_id = response['result']['targetId']
        tab = Tab(self, **self._get_tab_kwargs(target_id, browser_context_id))
        self._tabs_opened[target_id] = tab
        await self._apply_user_agent_override(tab)
        await self._setup_context_proxy_auth_for_tab(tab, browser_context_id)
        if url:
            await tab.go_to(url)
        logger.info('New tab created: %s', target_id)
        return tab

    async def get_targets(self) -> list[TargetInfo]:
        """
        Get all active targets/pages in browser.

        Targets include pages, service workers, shared workers, and browser process.
        Useful for debugging and managing multiple tabs.

        Returns:
            List of TargetInfo objects.
        """
        response: GetTargetsResponse = await self._execute_command(TargetCommands.get_targets())
        logger.debug('Fetched %s targets', len(response['result']['targetInfos']))
        return response['result']['targetInfos']

    async def get_opened_tabs(self) -> list[Tab]:
        """
        Get all opened tabs that are not extensions and have the type 'page'.
        Tabs that are already opened will be returned as is. If a new target is opened,
        a new Tab instance will be created.

        Only Tabs whose target is gone are dropped (and their connections
        closed); a Tab created in a context created with
        ``create_browser_context`` reports that context.

        Returns:
            List of Tab instances. The last tab is the most recent one.
        """
        targets = await self.get_targets()
        valid_tab_targets = {
            target['targetId']: target
            for target in targets
            if target['type'] == 'page' and 'extension' not in target['url']
        }
        live_target_ids = {target['targetId'] for target in targets}
        created_contexts = await self._created_browser_contexts()
        for stale_id in set(self._tabs_opened) - live_target_ids:
            await self._forget_tab(stale_id)
        existing_tabs = [
            tab for target_id, tab in self._tabs_opened.items() if target_id in valid_tab_targets
        ]
        remaining_target_ids = list(set(valid_tab_targets) - set(self._tabs_opened))
        new_tabs = []
        for target_id in reversed(remaining_target_ids):
            context_id = valid_tab_targets[target_id].get('browserContextId')
            new_tabs.append(
                await self._registered_tab(
                    target_id, context_id if context_id in created_contexts else None
                )
            )
        logger.debug('Opened tabs resolved: existing=%s, new=%s', len(existing_tabs), len(new_tabs))
        return existing_tabs + new_tabs

    async def _forget_tab(self, target_id: str) -> None:
        """Drop the Tab of a target that is gone and close its connection."""
        tab = self._tabs_opened.pop(target_id, None)
        if tab is not None:
            context_tabs = self._context_proxy_auth_tabs.get(tab.browser_context_id or '', [])
            context_tabs[:] = [entry for entry in context_tabs if entry[0] is not tab]
            await tab._connection_handler.close()

    async def get_tab_by_target(self, target: TargetInfo) -> Tab:
        """The Tab of a target, in the context it belongs to when that one was created.

        A target that already has a Tab gets that same Tab back. A new one is
        kept by the browser like every other tab, so ``close()``, ``stop()``
        and ``delete_browser_context()`` close its connection.
        """
        context_id = target.get('browserContextId')
        created_contexts = await self._created_browser_contexts()
        return await self._registered_tab(
            target['targetId'], context_id if context_id in created_contexts else None
        )

    async def _registered_tab(self, target_id: str, browser_context_id: str | None) -> Tab:
        """The Tab kept for a target, creating and keeping it first if there is none.

        The Tab is kept before anything is awaited, so two callers racing for
        the same new target share one Tab instead of leaving one unclosed.
        """
        tab = self._tabs_opened.get(target_id)
        if tab is not None:
            return tab
        tab = Tab(self, **self._get_tab_kwargs(target_id, browser_context_id))
        self._tabs_opened[target_id] = tab
        await self._apply_user_agent_override(tab)
        return tab

    async def _created_browser_contexts(self) -> set[str]:
        """Ids of the browser contexts there are, or none where the session may not list them.

        Chrome answers ``Target.getBrowserContexts`` only on the browser
        session; through ``connect()`` with a page's WebSocket address it
        refuses, and tabs are then kept without a context, as before.
        """
        try:
            return set(await self.get_browser_contexts())
        except CommandFailed as exc:
            logger.debug('Browser contexts unavailable on this session: %s', exc)
            return set()

    async def set_download_path(self, path: str, browser_context_id: str | None = None):
        """Set download directory path (convenience method for set_download_behavior)."""
        logger.info('Setting download path: %s (context=%s)', path, browser_context_id)
        return await self._execute_command(
            BrowserCommands.set_download_behavior(
                behavior=DownloadBehavior.ALLOW,
                download_path=path,
                browser_context_id=browser_context_id,
            )
        )

    async def set_download_behavior(
        self,
        behavior: DownloadBehavior,
        download_path: str | None = None,
        browser_context_id: str | None = None,
        events_enabled: bool = False,
    ):
        """
        Configure download handling.

        Args:
            behavior: ALLOW (save to path), DENY (cancel), or DEFAULT.
            download_path: Required if behavior is ALLOW.
            browser_context_id: Context to apply to (default if None).
            events_enabled: Generate download events for progress tracking.
        """
        logger.info(
            'Setting download behavior: behavior=%s,path=%s, context=%s,events=%s',
            behavior,
            download_path,
            browser_context_id,
            events_enabled,
        )
        return await self._execute_command(
            BrowserCommands.set_download_behavior(
                behavior=behavior,
                download_path=download_path,
                browser_context_id=browser_context_id,
                events_enabled=events_enabled,
            )
        )

    async def delete_all_cookies(self, browser_context_id: str | None = None):
        """Delete all cookies (session, persistent, third-party) from browser or context."""
        logger.info('Clearing all cookies (context=%s)', browser_context_id)
        return await self._execute_command(StorageCommands.clear_cookies(browser_context_id))

    async def set_cookies(self, cookies: list[CookieParam], browser_context_id: str | None = None):
        """Set multiple cookies in browser or context."""
        logger.debug('Setting %s cookies (context=%s)', len(cookies), browser_context_id)
        return await self._execute_command(StorageCommands.set_cookies(cookies, browser_context_id))

    async def get_cookies(self, browser_context_id: str | None = None) -> list[Cookie]:
        """Get all cookies from browser or context.

        Note:
            This method does not work with native incognito mode (--incognito flag).
            For incognito mode, use ``tab.get_cookies()`` instead.
        """
        response: GetCookiesResponse = await self._execute_command(
            StorageCommands.get_cookies(browser_context_id)
        )
        logger.debug(
            'Retrieved %s cookies (context=%s)',
            len(response['result']['cookies']),
            browser_context_id,
        )
        return response['result']['cookies']

    async def get_version(self) -> GetVersionResult:
        """Get browser version and CDP protocol information."""
        response: GetVersionResponse = await self._execute_command(BrowserCommands.get_version())
        logger.debug('Browser version: %s', response['result'])
        return response['result']

    async def get_window_id_for_target(self, target_id: str) -> int:
        """Get window ID for target (used for window manipulation via CDP)."""
        response: GetWindowForTargetResponse = await self._execute_command(
            BrowserCommands.get_window_for_target(target_id)
        )
        logger.debug('Window id for target %s: %s', target_id, response['result']['windowId'])
        return response['result']['windowId']

    async def get_window_id_for_tab(self, tab: Tab) -> int:
        """Get window ID for tab (convenience method)."""
        target_id = tab._target_id or (tab._ws_address.split('/')[-1] if tab._ws_address else None)
        if not target_id:
            logger.error('Missing target id or ws address for tab when getting window id')
            raise MissingTargetOrWebSocket()
        return await self.get_window_id_for_target(target_id)

    async def get_window_id(self) -> int:
        """
        Get window ID for any valid tab.

        Raises:
            NoValidTabFound: If no valid attached tab can be found.
        """
        targets = await self.get_targets()
        valid_tab_id = await self._get_valid_tab_id(targets)
        return await self.get_window_id_for_target(valid_tab_id)

    async def set_window_maximized(self):
        """Maximize browser window (affects all tabs in window)."""
        window_id = await self.get_window_id()
        logger.info('Maximizing window: id=%s', window_id)
        return await self._execute_command(BrowserCommands.set_window_maximized(window_id))

    async def set_window_minimized(self):
        """Minimize browser window to taskbar/dock."""
        window_id = await self.get_window_id()
        logger.info('Minimizing window: id=%s', window_id)
        return await self._execute_command(BrowserCommands.set_window_minimized(window_id))

    async def set_window_bounds(self, bounds: Bounds):
        """
        Set window position and/or size.

        Args:
            bounds: Properties to modify (left, top, width, height, windowState).
                Only specified properties are changed.
        """
        window_id = await self.get_window_id()
        logger.info('Setting window bounds: id=%s, bounds=%s', window_id, bounds)
        return await self._execute_command(BrowserCommands.set_window_bounds(window_id, bounds))

    async def grant_permissions(
        self,
        permissions: list[PermissionType],
        origin: str | None = None,
        browser_context_id: str | None = None,
    ):
        """
        Grant browser permissions (geolocation, notifications, camera, etc.).

        Bypasses normal permission prompts for automated testing.

        Args:
            permissions: Permissions to grant.
            origin: Origin to grant to (all origins if None).
            browser_context_id: Context to apply to (default if None).
        """
        logger.info(
            'Granting permissions: %s (origin=%s, context=%s)',
            permissions,
            origin,
            browser_context_id,
        )
        return await self._execute_command(
            BrowserCommands.grant_permissions(permissions, origin, browser_context_id)
        )

    async def reset_permissions(self, browser_context_id: str | None = None):
        """Reset all permissions to defaults and restore prompting behavior."""
        logger.info('Resetting permissions (context=%s)', browser_context_id)
        return await self._execute_command(BrowserCommands.reset_permissions(browser_context_id))

    @overload
    async def on(
        self, event_name: str, callback: Callable[[Any], Any], temporary: bool = False
    ) -> int: ...
    @overload
    async def on(
        self, event_name: str, callback: Callable[[Any], Awaitable[Any]], temporary: bool = False
    ) -> int: ...
    async def on(self, event_name, callback, temporary: bool = False) -> int:
        """
        Register CDP event listener at browser level.

        Callback runs in background task to prevent blocking. Affects all pages/targets.

        Args:
            event_name: CDP event name (e.g., "Network.responseReceived").
            callback: Function called on event (sync or async).
            temporary: Remove after first invocation.

        Returns:
            Callback ID for removal.

        Note:
            For page-specific events, use Tab.on() instead.
        """

        async def callback_wrapper(event):
            asyncio.create_task(callback(event))

        if asyncio.iscoroutinefunction(callback):
            function_to_register = callback_wrapper
        else:
            function_to_register = callback
        logger.debug(
            'Registering callback: event=%s, temporary=%s, async=%s',
            event_name,
            temporary,
            asyncio.iscoroutinefunction(callback),
        )
        return await self._connection_handler.register_callback(
            event_name, function_to_register, temporary
        )

    async def remove_callback(self, callback_id: int):
        """Remove callback from browser."""
        logger.debug('Removing callback: id=%s', callback_id)
        return await self._connection_handler.remove_callback(callback_id)

    async def enable_fetch_events(
        self,
        handle_auth_requests: bool = False,
        resource_type: ResourceType | None = None,
    ):
        """
        Enable network request interception via Fetch domain.

        Allows monitoring, modifying, or blocking requests before they're sent.
        All matching requests are paused until explicitly continued.

        Args:
            handle_auth_requests: Intercept authentication challenges.
            resource_type: Filter by type (XHR, Fetch, Document, etc.). Empty = all.

        Note:
            Paused requests must be continued or they will timeout.
        """
        logger.debug(
            'Enabling Fetch events: handle_auth=%s, resource_type=%s',
            handle_auth_requests,
            resource_type,
        )
        return await self._connection_handler.execute_command(
            FetchCommands.enable(
                handle_auth_requests=handle_auth_requests,
                resource_type=resource_type,
            )
        )

    async def disable_fetch_events(self):
        """Disable request interception and release any paused requests."""
        logger.debug('Disabling Fetch events')
        return await self._connection_handler.execute_command(FetchCommands.disable())

    async def enable_runtime_events(self):
        """Enable runtime events."""
        logger.debug('Enabling Runtime events')
        return await self._connection_handler.execute_command(RuntimeCommands.enable())

    async def disable_runtime_events(self):
        """Disable runtime events."""
        logger.debug('Disabling Runtime events')
        return await self._connection_handler.execute_command(RuntimeCommands.disable())

    async def continue_request(
        self,
        request_id: str,
        url: str | None = None,
        method: RequestMethod | None = None,
        post_data: str | None = None,
        headers: list[HeaderEntry] | None = None,
        intercept_response: bool | None = None,
    ):
        """
        Continue paused request without modifications.
        """
        logger.debug('Continuing request: id=%s', request_id)
        return await self._execute_command(
            FetchCommands.continue_request(
                request_id=request_id,
                url=url,
                method=method,
                post_data=post_data,
                headers=headers,
                intercept_response=intercept_response,
            )
        )

    async def fail_request(self, request_id: str, error_reason: ErrorReason):
        """Fail request with error code."""
        logger.debug('Failing request: id=%s, reason=%s', request_id, error_reason)
        return await self._execute_command(FetchCommands.fail_request(request_id, error_reason))

    async def fulfill_request(
        self,
        request_id: str,
        response_code: int,
        response_headers: list[HeaderEntry] | None = None,
        body: str | None = None,
        response_phrase: str | None = None,
    ):
        """Fulfill request with response data."""
        logger.debug(
            'Fulfilling request: id=%s, code=%s, headers=%s, body=%s',
            request_id,
            response_code,
            bool(response_headers),
            bool(body),
        )
        return await self._execute_command(
            FetchCommands.fulfill_request(
                request_id=request_id,
                response_code=response_code,
                response_headers=response_headers,
                body=body,
                response_phrase=response_phrase,
            )
        )

    @staticmethod
    def _validate_connection_port(connection_port: int | None):
        """Validate connection port."""
        if connection_port and connection_port < 0:
            logger.error(f'Invalid connection port: {connection_port}')
            raise InvalidConnectionPort()

    async def _continue_request_callback(self, event: RequestPausedEvent):
        """Internal callback to continue paused requests."""
        request_id = event['params']['requestId']
        logger.debug('[Fetch] REQUEST_PAUSED -> continue: id=%s', request_id)
        return await self.continue_request(request_id)

    async def _continue_request_with_auth_callback(
        self,
        event: AuthRequiredEvent,
        proxy_username: str | None,
        proxy_password: str | None,
        callback_ids: list[int],
    ):
        """Internal callback for proxy authentication.

        Server challenges get the browser's default handling, so the proxy
        credentials only go to the proxy. The first proxy challenge answered
        disables Fetch and removes the proxy callbacks, whose IDs are in
        ``callback_ids``. If Fetch cannot be disabled, they stay registered and
        the next proxy challenge tries again.
        """
        request_id = event['params']['requestId']
        if event['params']['authChallenge'].get('source') == AuthChallengeSource.SERVER:
            logger.debug('[Fetch] AUTH_REQUIRED from a server -> default: id=%s', request_id)
            return await self._execute_command(
                FetchCommands.continue_request_with_auth(
                    request_id, auth_challenge_response=AuthChallengeResponseType.DEFAULT
                )
            )
        logger.debug(
            '[Fetch] AUTH_REQUIRED -> provide credentials: id=%s, user_set=%s',
            request_id,
            bool(proxy_username),
        )
        response: Response = await self._execute_command(
            FetchCommands.continue_request_with_auth(
                request_id,
                auth_challenge_response=AuthChallengeResponseType.PROVIDE_CREDENTIALS,
                proxy_username=proxy_username,
                proxy_password=proxy_password,
            )
        )
        if callback_ids:
            await self.disable_fetch_events()
            registered = callback_ids.copy()
            callback_ids.clear()
            for callback_id in registered:
                await self.remove_callback(callback_id)
        return response

    @staticmethod
    async def _tab_continue_request_callback(event: RequestPausedEvent, tab: Tab):
        """Internal callback to continue paused requests at Tab level."""
        request_id = event['params']['requestId']
        logger.debug('[Tab Fetch] REQUEST_PAUSED -> continue: id=%s', request_id)
        return await tab.continue_request(request_id)

    async def _tab_continue_request_with_auth_callback(
        self,
        event: AuthRequiredEvent,
        tab: Tab,
        browser_context_id: str,
        proxy_username: str | None,
        proxy_password: str | None,
    ):
        """Internal callback for proxy/server authentication at Tab level.

        Server challenges get the browser's default handling, so the proxy
        credentials only go to the proxy. Once a tab answers a proxy challenge,
        Chrome sends the credentials up front for every tab of the context, so the
        proxy auth handling of all its tabs stops and tabs opened in it afterwards
        get none. A tab whose Fetch cannot be disabled keeps its callbacks, so its
        paused requests are still continued.
        """
        request_id = event['params']['requestId']
        if event['params']['authChallenge'].get('source') == AuthChallengeSource.SERVER:
            logger.debug('[Tab Fetch] AUTH_REQUIRED from a server -> default: id=%s', request_id)
            return await tab.continue_with_auth(
                request_id=request_id,
                auth_challenge_response=AuthChallengeResponseType.DEFAULT,
            )
        logger.debug(
            '[Tab Fetch] AUTH_REQUIRED -> provide credentials: id=%s, user_set=%s',
            request_id,
            bool(proxy_username),
        )
        response: Response = await tab.continue_with_auth(
            request_id=request_id,
            auth_challenge_response=AuthChallengeResponseType.PROVIDE_CREDENTIALS,
            proxy_username=proxy_username,
            proxy_password=proxy_password,
        )
        if self._context_proxy_auth.pop(browser_context_id, None) is None:
            return response
        for context_tab, callback_ids in self._context_proxy_auth_tabs.pop(browser_context_id, []):
            try:
                await context_tab.disable_fetch_events()
            except PydollException:
                continue
            for callback_id in callback_ids:
                await context_tab.remove_callback(callback_id)
        return response

    async def _setup_context_proxy_auth_for_tab(
        self, tab: Tab, browser_context_id: str | None
    ) -> None:
        """Enable proxy auth handling for a Tab if its context has credentials stored."""
        if not browser_context_id:
            return
        creds = self._context_proxy_auth.get(browser_context_id)
        if not creds:
            return
        username, password = creds
        logger.debug(
            'Enabling context-level proxy auth for tab (context=%s, user_set=%s',
            browser_context_id,
            bool(username),
        )
        # Fetch pauses every request until it is continued, so the callbacks stay
        # registered until a tab of the context answers a proxy challenge.
        callback_ids = [
            await tab.on(
                FetchEvent.REQUEST_PAUSED,
                partial(self._tab_continue_request_callback, tab=tab),
            ),
            await tab.on(
                FetchEvent.AUTH_REQUIRED,
                partial(
                    self._tab_continue_request_with_auth_callback,
                    tab=tab,
                    browser_context_id=browser_context_id,
                    proxy_username=username,
                    proxy_password=password,
                ),
            ),
        ]
        self._context_proxy_auth_tabs.setdefault(browser_context_id, []).append((tab, callback_ids))
        await tab.enable_fetch_events(handle_auth=True)

    async def _apply_user_agent_override(self, tab: Tab) -> None:
        """Apply consistent User-Agent override to a tab if --user-agent= is set.

        Detects the --user-agent= argument in browser options and synchronizes
        HTTP headers, ``navigator.userAgent`` / ``platform`` / ``vendor`` /
        ``appVersion`` and Client Hints natively via
        ``Emulation.setUserAgentOverride``; nothing is injected into the page.
        The reduced form of the User-Agent (``Chrome/MAJOR.0.0.0``) is exposed,
        matching what real Chrome reports after the User-Agent reduction.
        """
        user_agent = self._get_user_agent_from_options()
        if not user_agent:
            return

        parsed = UserAgentParser.parse(user_agent)
        logger.debug('Applying User-Agent override: %s', user_agent[:60])

        await tab._execute_command(
            EmulationCommands.set_user_agent_override(
                user_agent=parsed.reduced_user_agent,
                platform=parsed.platform,
                user_agent_metadata=parsed.user_agent_metadata,
            )
        )

        await tab.on(
            TargetEvent.ATTACHED_TO_TARGET,
            self._build_worker_user_agent_handler(parsed, tab._connection_handler),
        )
        await tab._execute_command(
            TargetCommands.set_auto_attach(
                auto_attach=True,
                wait_for_debugger_on_start=True,
                flatten=True,
                filter=[FilterEntry(type='worker')],
            )
        )

    async def _setup_worker_user_agent_override(self) -> None:
        """Propagate the User-Agent override to out-of-page worker targets.

        Emulation.setUserAgentOverride is scoped per target, so service and
        shared workers (which live in the browser context, not the page) keep
        the real navigator.platform and navigator.userAgentData unless the
        override is reapplied to their own sessions. This auto-attaches to those
        worker targets at browser level and replays the override before they run.
        """
        user_agent = self._get_user_agent_from_options()
        if not user_agent:
            return

        parsed = UserAgentParser.parse(user_agent)
        await self.on(
            TargetEvent.ATTACHED_TO_TARGET,
            self._build_worker_user_agent_handler(parsed, self._connection_handler),
        )
        await self._execute_command(
            TargetCommands.set_auto_attach(
                auto_attach=True,
                wait_for_debugger_on_start=True,
                flatten=True,
                filter=[FilterEntry(type='service_worker'), FilterEntry(type='shared_worker')],
            )
        )

    @staticmethod
    def _build_worker_user_agent_handler(
        parsed: ParsedUserAgent,
        connection_handler: ConnectionHandler,
    ) -> Callable[[dict], Awaitable[None]]:
        """Build an attachedToTarget handler that replays the UA override on workers.

        The returned coroutine applies Emulation.setUserAgentOverride to each
        attached worker session, then evaluates the hardened worker identity
        script (``WorkerNavigator.platform`` is not covered by the CDP override,
        nor ``userAgent`` on shared / service workers), and always resumes
        targets paused via waitForDebuggerOnStart, so a worker never hangs on
        attach.
        """
        worker_types = {'service_worker', 'shared_worker', 'worker'}
        worker_js = build_fingerprint_worker_js(
            {}, user_agent=parsed.reduced_user_agent, platform=parsed.platform
        )

        async def on_worker_attached(event: dict) -> None:
            params = event['params']
            session_id = params['sessionId']
            target_type = params['targetInfo']['type']
            try:
                if target_type in worker_types:
                    override = EmulationCommands.set_user_agent_override(
                        user_agent=parsed.reduced_user_agent,
                        platform=parsed.platform,
                        user_agent_metadata=parsed.user_agent_metadata,
                    )
                    override['sessionId'] = session_id
                    await connection_handler.execute_command(override)
                    if worker_js:
                        inject = RuntimeCommands.evaluate(expression=worker_js)
                        inject['sessionId'] = session_id
                        await connection_handler.execute_command(inject)
            except CommandFailed as exc:
                logger.warning(
                    'Worker session %s rejected the User-Agent override: %s', session_id, exc
                )
            except Exception:
                logger.exception(
                    'Failed to apply User-Agent override to worker session %s', session_id
                )
            finally:
                if params.get('waitingForDebugger'):
                    resume = RuntimeCommands.run_if_waiting_for_debugger()
                    resume['sessionId'] = session_id
                    with suppress(Exception):
                        await connection_handler.execute_command(resume)

        return on_worker_attached

    def _get_user_agent_from_options(self) -> str | None:
        """Extract User-Agent value from --user-agent= browser argument."""
        for arg in self.options.arguments:
            if arg.startswith('--user-agent='):
                return arg[len('--user-agent=') :]
        return None

    async def _verify_browser_running(self):
        """
        Wait until the browser answers on its port, or explain why it did not.

        Polls the endpoint until it answers or ``options.start_timeout`` elapses,
        and gives up at once when the process has already exited. The error
        names the exit code or the timeout, the port, and the last lines the
        browser wrote to stderr.

        Raises:
            FailedToStartBrowser: If the process exited or never answered.
        """
        timeout = self.options.start_timeout
        logger.debug('Verifying browser is running (timeout=%s)', timeout)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        interval = PollInterval(cap=1.0)
        while True:
            if await self._answers_cdp(self._probe_budget(deadline)):
                return
            exit_code = self._browser_process_manager.exit_code()
            if exit_code is not None:
                raise FailedToStartBrowser(
                    self._start_failure(
                        f'The browser exited with code {exit_code} before answering on port '
                        f'{self._connection_port}'
                    )
                )
            if loop.time() >= deadline:
                raise FailedToStartBrowser(
                    self._start_failure(
                        f'The browser did not answer on port {self._connection_port} within '
                        f'{timeout}s'
                    )
                )
            await interval.wait()

    async def _answers_cdp(self, timeout: float) -> bool:
        """Whether the browser answers a CDP command within ``timeout`` seconds.

        A pong does not prove it: on the Linux CI runners a browser stopped with
        SIGSTOP was seen answering pings while leaving every command unanswered. A
        ``Browser.getVersion`` round trip is answered only by a browser that
        processes commands.
        """
        with suppress(Exception):
            await asyncio.wait_for(
                self._connection_handler.execute_command(
                    BrowserCommands.get_version(), timeout=math.ceil(timeout)
                ),
                timeout,
            )
            return True
        return False

    @classmethod
    def _probe_budget(cls, deadline: float) -> float:
        """Seconds one liveness probe may wait for its answer before a polling deadline.

        Never less than a short floor, so the last attempt before the deadline
        still has time to reach a browser that is up.
        """
        remaining = deadline - asyncio.get_running_loop().time()
        return max(remaining, cls._MIN_PROBE_TIMEOUT)

    def _start_failure(self, reason: str) -> str:
        """Compose and log the start failure message, with the browser's last output."""
        output = self._browser_process_manager.recent_stderr()
        if output:
            indented = '\n'.join(f'  {line}' for line in output.splitlines())
            message = f'{reason}. Last output from the browser:\n{indented}'
        else:
            message = f'{reason}. The browser wrote nothing to stderr'
        logger.error(message)
        return message

    async def _configure_proxy(
        self, private_proxy: bool, proxy_credentials: tuple[str | None, str | None]
    ):
        """Setup proxy authentication handling if needed."""
        if not private_proxy:
            return

        logger.debug(
            'Configuring proxy authentication: credentials provided=%s',
            bool(proxy_credentials[0] or proxy_credentials[1]),
        )
        # Fetch pauses every request until it is continued, Chrome's own requests
        # included, so the callbacks stay registered until a challenge is answered.
        callback_ids: list[int] = []
        callback_ids.append(
            await self.on(FetchEvent.REQUEST_PAUSED, self._continue_request_callback)
        )
        callback_ids.append(
            await self.on(
                FetchEvent.AUTH_REQUIRED,
                partial(
                    self._continue_request_with_auth_callback,
                    proxy_username=proxy_credentials[0],
                    proxy_password=proxy_credentials[1],
                    callback_ids=callback_ids,
                ),
            )
        )
        await self.enable_fetch_events(handle_auth_requests=True)

    @staticmethod
    def _is_valid_tab(target: TargetInfo) -> bool:
        """Check if target is a valid browser tab (filters out extensions)."""
        return target.get('type') == 'page' and 'chrome-extension://' not in target.get('url', '')

    @staticmethod
    async def _get_valid_tab_id(targets: list[TargetInfo]) -> str:
        """
        Find valid attached tab ID.

        Raises:
            NoValidTabFound: If no valid attached tab is found.
        """
        valid_tab = next(
            (
                tab
                for tab in targets
                if tab.get('type') == 'page' and 'extension' not in tab.get('url', '')
            ),
            None,
        )

        if not valid_tab:
            logger.error(f'No valid tab found among {len(targets)} targets')
            raise NoValidTabFound()

        tab_id = valid_tab.get('targetId')
        if not tab_id:
            logger.error('Valid tab missing targetId')
            raise NoValidTabFound('Tab missing targetId')

        return tab_id

    async def _is_browser_running(self, timeout: float = 10) -> bool:
        """Check if browser process is running and CDP endpoint is responsive.

        Polls the endpoint until it answers or ``timeout`` seconds elapse. The
        pause starts at 20 ms, so a browser that is up after 300 ms is not made
        to wait a full second, and backs off to one second, so a browser that
        is gone costs a handful of connection attempts instead of hundreds.
        Each probe is a CDP round trip that waits only as long as the deadline
        allows, so a frozen browser is reported as not running once
        ``timeout`` elapses.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        interval = PollInterval(cap=1.0)
        while True:
            if await self._answers_cdp(self._probe_budget(deadline)):
                return True
            if loop.time() >= deadline:
                return False
            await interval.wait()

    async def execute_command(
        self, command: Command[T_CommandParams, T_CommandResponse], timeout: int = 60
    ) -> T_CommandResponse:
        """
        Send a raw CDP command on the browser-level session.

        Use it for browser-wide domains (Target, Browser, Storage, Emulation
        screens) that pydoll does not wrap. Build commands with the factories in
        ``pydoll.commands`` or pass a plain ``{'method': ..., 'params': ...}`` dict.

        Args:
            command: CDP command to send.
            timeout: Seconds to wait for the browser's answer.

        Returns:
            The browser's response, with the domain result under ``'result'``.

        Raises:
            CommandFailed: If the browser answers with an error.
            CommandExecutionTimeout: If no answer arrives within ``timeout``.
        """
        return await self._execute_command(command, timeout=timeout)

    async def _execute_command(
        self, command: Command[T_CommandParams, T_CommandResponse], timeout: int = 60
    ) -> T_CommandResponse:
        """Execute CDP command and return result (core method for browser communication)."""
        logger.debug('Executing command: %s (timeout=%s)', command.get('method'), timeout)
        return await self._connection_handler.execute_command(command, timeout=timeout)

    def _setup_user_dir(self):
        """Setup temporary user data directory if not specified in options."""
        user_data_dir = self._get_user_data_dir()
        if user_data_dir and self.options.browser_preferences:
            self._set_browser_preferences_in_user_data_dir(user_data_dir)
        elif not user_data_dir:
            temp_dir = self._temp_directory_manager.create_temp_dir()
            # For all browsers, use a temporary directory
            self.options.arguments.append(f'--user-data-dir={temp_dir.name}')
            if self.options.browser_preferences:
                self._set_browser_preferences_in_temp_dir(temp_dir)
        logger.debug('User dir setup complete: %s', self._get_user_data_dir())

    def _set_browser_preferences_in_temp_dir(self, temp_dir: TemporaryDirectory):
        os.mkdir(os.path.join(temp_dir.name, 'Default'))
        preferences = self.options.browser_preferences
        with open(
            os.path.join(temp_dir.name, 'Default', 'Preferences'), 'w', encoding='utf-8'
        ) as json_file:
            json.dump(preferences, json_file)
        logger.debug('Wrote browser preferences to temp user dir')

    def _set_browser_preferences_in_user_data_dir(self, user_data_dir: str):
        """
        Set browser preferences in the user data directory.

        This function will:
        1. Create a backup of the existing Preferences file if it exists
        2. Create Default directory if it doesn't exist
        3. Write the new preferences to the Preferences file

        Args:
            user_data_dir: Path to the user data directory
        """
        default_dir = os.path.join(user_data_dir, 'Default')
        os.makedirs(default_dir, exist_ok=True)

        preferences_path = os.path.join(default_dir, 'Preferences')
        self._backup_preferences_dir = os.path.join(default_dir, 'Preferences.backup')

        if os.path.exists(preferences_path):
            # Backup existing Preferences file
            shutil.copy2(preferences_path, self._backup_preferences_dir)

        preferences = {}
        if os.path.exists(preferences_path):
            with suppress(json.JSONDecodeError):
                with open(preferences_path, 'r', encoding='utf-8') as preferences_file:
                    preferences = json.load(preferences_file)
        preferences.update(self.options.browser_preferences)
        with open(preferences_path, 'w', encoding='utf-8') as json_file:
            json.dump(preferences, json_file, indent=2)
        logger.debug('Updated browser preferences in user data dir: %s', preferences_path)

    def _get_user_data_dir(self) -> str | None:
        for arg in self.options.arguments:
            if arg.startswith('--user-data-dir='):
                return arg.split('=', 1)[1]
        return None

    @staticmethod
    def _validate_ws_address(ws_address: str):
        """Validate WebSocket address."""
        min_slashes = 4
        if not ws_address.startswith(('ws://', 'wss://')):
            logger.error('Invalid WebSocket address: missing ws:// or wss:// prefix')
            raise InvalidWebSocketAddress('WebSocket address must start with ws:// or wss://')
        if len(ws_address.split('/')) < min_slashes:
            logger.error('Invalid WebSocket address: not enough slashes')
            raise InvalidWebSocketAddress(
                f'WebSocket address must contain at least {min_slashes} slashes'
            )

    async def _setup_ws_address(self, ws_address: str):
        """Setup WebSocket address for browser."""
        self._validate_ws_address(ws_address)
        self._ws_address = ws_address
        self._connection_handler._ws_address = self._ws_address
        await self._connection_handler._ensure_active_connection()
        logger.info('WebSocket address set for browser-level connection')

    def _get_tab_kwargs(self, target_id: str, browser_context_id: str | None = None) -> dict:
        """
        Get kwargs for creating a tab based on the WebSocket address.
        If the WebSocket address is set, the tab will be created with the WebSocket address.
        Otherwise, the tab will be created with the connection port and target ID.

        Args:
            target_id: Target ID of the tab.
            browser_context_id: Browser context ID of the tab.

        Returns:
            Dict of kwargs for creating a tab.
        """
        kwargs: dict[str, Any] = {
            'target_id': target_id,
            'browser_context_id': browser_context_id,
        }
        if self._ws_address:
            kwargs['ws_address'] = self._get_tab_ws_address(target_id)
        else:
            kwargs['connection_port'] = self._connection_port
        logger.debug('Tab kwargs resolved for %s: using_ws=%s', target_id, bool(self._ws_address))
        return kwargs

    def _get_tab_ws_address(self, tab_id: str) -> str:
        """
        Get WebSocket address for a specific tab, preserving any query or fragment
        components present in the original browser-level WebSocket URL.

        This ensures authentication tokens passed via query string (e.g.,
        ws://host/devtools/browser/abc?token=XYZ) are retained when switching
        to the page-level endpoint (devtools/page/<tab_id>), which is critical
        for providers like Browserless or authenticated CDP proxies.
        """
        if not self._ws_address:
            raise InvalidWebSocketAddress('WebSocket address is not set')

        parts = urlsplit(self._ws_address)
        # Preserve scheme and netloc; build the page path and keep query/fragment
        page_path = f'/devtools/page/{tab_id}'
        ws = urlunsplit((parts.scheme, parts.netloc, page_path, parts.query, parts.fragment))
        logger.debug('Resolved tab WebSocket address: %s', ws)
        return ws

    @staticmethod
    def _sanitize_proxy_and_extract_auth(
        proxy_server: str,
    ) -> tuple[str, tuple[str, str] | None]:
        """Strip credentials from a proxy URL and return sanitized URL plus (user, pass).

        Accepts inputs like:
        - username:password@host:port
        - http://username:password@host:port
        - socks5://username:password@host:port
        - host:port (no credentials)
        Returns a (sanitized_proxy, (user, pass) | None).
        Ensures scheme is present in the sanitized URL (defaults to http).
        """
        base = proxy_server if '://' in proxy_server else f'http://{proxy_server}'
        parts = urlsplit(base)
        netloc = parts.netloc
        creds: tuple[str, str] | None = None
        if '@' in netloc:
            cred_part, host_part = netloc.split('@', 1)
            if ':' in cred_part:
                user, pwd = cred_part.split(':', 1)
            else:
                user, pwd = cred_part, ''
            creds = (user, pwd)
            sanitized = urlunsplit((
                parts.scheme,
                host_part,
                parts.path,
                parts.query,
                parts.fragment,
            ))
        else:
            # No creds; ensure scheme
            sanitized = urlunsplit((
                parts.scheme,
                parts.netloc,
                parts.path,
                parts.query,
                parts.fragment,
            ))
        return sanitized, creds

    @abstractmethod
    def _get_default_binary_location(self) -> str:
        """Get default browser executable path (implemented by subclasses)."""
        pass
