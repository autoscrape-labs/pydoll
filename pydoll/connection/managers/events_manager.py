from __future__ import annotations

import asyncio
import inspect
import logging
from collections import deque
from typing import TYPE_CHECKING, Any, cast

from pydoll.protocol.base import CDPCallback, CDPEvent
from pydoll.protocol.page.events import (
    JavascriptDialogOpeningEvent,
    JavascriptDialogOpeningEventParams,
)

if TYPE_CHECKING:
    from pydoll.protocol.network.events import RequestWillBeSentEvent

logger = logging.getLogger(__name__)

MAX_NETWORK_LOGS = 10000


class BackgroundCallback:
    """A tab or browser listener that can wait for subsequent CDP events."""

    def __init__(self, callback: CDPCallback) -> None:
        self.callback = callback

    def __call__(self, event: Any) -> Any:
        return self.callback(event)


class EventsManager:
    """
    Manages event callbacks, processing, and network logs.

    Handles event callback registration, triggering, and maintains state
    for network logs and dialog information.
    """

    def __init__(self) -> None:
        """Initialize events manager with empty state."""
        self._event_callbacks: dict[int, dict] = {}
        self._callback_id = 0
        self._pending_callbacks: set[asyncio.Future[Any]] = set()
        self.network_logs: deque[RequestWillBeSentEvent] = deque(maxlen=MAX_NETWORK_LOGS)
        self.dialog = JavascriptDialogOpeningEvent()  # type: ignore
        self._event_queue: asyncio.Queue = asyncio.Queue()
        self._worker_task: asyncio.Task | None = None
        self._worker_listeners: set[asyncio.Future[Any]] = set()
        logger.info('EventsManager initialized')
        logger.debug('Initial state: callbacks=0, logs=0, dialog=empty')

    def start(self) -> None:
        """Start the event-processing worker if not already running.

        Called when a connection is established. The worker drains queued events
        in arrival order so event handling never blocks the WebSocket read loop.
        Its lifetime is bound to the connection: stop() is invoked from the
        receive loop's finally block, so the worker can never outlive the socket.
        """
        if self._worker_task is None or self._worker_task.done():
            # A detached listener can still be unwinding when a new connection starts.
            self._worker_listeners = set()
            self._worker_task = asyncio.create_task(self._process_event_queue())

    def enqueue_event(self, event_data: CDPEvent[Any]) -> None:
        """Queue an event for ordered, non-blocking processing.

        Queuing is O(1) and never awaits, so a slow event callback can never
        delay delivery of command responses on the read loop.
        """
        self._event_queue.put_nowait(event_data)

    def cancel_worker(self) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
        self._worker_task = None
        self._clear_queue()

    def _belongs_to_worker(self, task: asyncio.Future[Any] | None) -> bool:
        return task is not None and (task is self._worker_task or task in self._worker_listeners)

    def detach_current_worker(self) -> None:
        if self._belongs_to_worker(asyncio.current_task()):
            self._worker_task = None

    async def stop(self) -> None:
        """Cancel the worker, await its exit, and drop any queued events.

        Awaiting the cancelled task is what prevents "Task was destroyed but it
        is pending" warnings: the task is never garbage-collected while pending.
        It is awaited with ``asyncio.wait`` so a cancellation of the caller is
        not swallowed with the worker's. Called from the worker itself (a
        callback closing its own connection), the worker is detached instead,
        so the callback runs to its end.
        """
        self.detach_current_worker()
        worker = self._worker_task
        self.cancel_worker()
        if worker is not None and not worker.done():
            await asyncio.wait({worker})

    def _clear_queue(self) -> None:
        """Discard events left over from a dead connection."""
        while True:
            try:
                self._event_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            else:
                self._event_queue.task_done()

    async def _process_event_queue(self) -> None:
        while self._worker_task is asyncio.current_task():
            event_data = await self._event_queue.get()
            try:
                await self.process_event(event_data)
            except Exception:
                logger.exception('Error processing CDP event')
            finally:
                self._event_queue.task_done()

    def register_callback(
        self, event_name: str, callback: CDPCallback, temporary: bool = False
    ) -> int:
        """
        Register callback for specific event type.

        Args:
            event_name: Event name to listen for.
            callback: Function called when event occurs.
            temporary: If True, callback removed after first trigger.

        Returns:
            Callback ID for later removal.
        """
        self._callback_id += 1
        self._event_callbacks[self._callback_id] = {
            'event': event_name,
            'callback': callback,
            'temporary': temporary,
        }
        logger.info("Registered callback '%s' with ID %s", event_name, self._callback_id)
        logger.debug(
            'Callback details: temporary=%s, total_callbacks=%s',
            temporary,
            len(self._event_callbacks),
        )
        return self._callback_id

    def remove_callback(self, callback_id: int) -> bool:
        """Remove callback by ID."""
        if callback_id not in self._event_callbacks:
            logger.warning(f'Callback ID {callback_id} not found')
            return False

        del self._event_callbacks[callback_id]
        logger.info('Removed callback ID %s', callback_id)
        logger.debug('Remaining callbacks: %s', len(self._event_callbacks))
        return True

    def clear_callbacks(self):
        """Remove all registered callbacks."""
        self._event_callbacks.clear()
        logger.info('All callbacks cleared')
        logger.debug('Callbacks store is now empty')

    async def process_event(self, event_data: CDPEvent[Any]) -> None:
        """
        Process received event and trigger callbacks.

        Handles special events (network requests, dialogs) and updates
        internal state before triggering registered callbacks.
        """
        event_name = event_data.get('method')
        if not event_name:
            logger.warning(f'Discarding event without method: {str(event_data)[:200]}')
            return
        logger.debug('Processing event: %s', event_name)

        if event_name == 'Network.requestWillBeSent':
            self._update_network_logs(event_data)

        if event_name == 'Page.javascriptDialogOpening' and 'params' in event_data:
            self.dialog = JavascriptDialogOpeningEvent(
                method=event_name,
                params=cast(JavascriptDialogOpeningEventParams, event_data['params']),
            )

        if event_name == 'Page.javascriptDialogClosed':
            self.dialog = JavascriptDialogOpeningEvent()  # type: ignore

        await self._trigger_callbacks(event_name, event_data)

    def _update_network_logs(self, event_data: RequestWillBeSentEvent):
        """Add network event to logs (bounded deque keeps the last MAX_NETWORK_LOGS)."""
        self.network_logs.append(event_data)

    def _callback_done(self, future: asyncio.Future[Any]) -> None:
        self._pending_callbacks.discard(future)
        if not future.cancelled() and (error := future.exception()) is not None:
            logger.error('Error in background CDP callback', exc_info=error)

    async def _await_listener_future(self, future: asyncio.Future[Any]) -> None:
        # A returned task may close its own connection. Let it detach the worker
        # just like an inline coroutine, including during nested event dispatch.
        current = asyncio.current_task()
        listeners = self._worker_listeners if self._belongs_to_worker(current) else None
        if future is current or (listeners is not None and self._belongs_to_worker(future)):
            raise RuntimeError('An event callback cannot await its own dispatch')
        if listeners is not None:
            listeners.add(future)
        try:
            # Isolate cancellation of the result while propagating caller cancellation.
            await asyncio.gather(future, return_exceptions=True)
            if not future.cancelled():
                future.result()
        finally:
            if listeners is not None:
                listeners.remove(future)

    async def _trigger_callbacks(self, event_name: str, event_data: CDPEvent[Any]) -> None:
        """Call each matching listener once and await ordered callbacks in place."""
        for cb_id, entry in list(self._event_callbacks.items()):
            if entry['event'] != event_name or cb_id not in self._event_callbacks:
                continue
            if entry['temporary']:
                self.remove_callback(cb_id)

            callback = entry['callback']
            try:
                try:
                    result = callback(event_data)
                except asyncio.CancelledError:
                    # A synchronous listener can read a cancelled future. Once we
                    # await its result, cancellation must propagate to the worker.
                    logger.error('Callback %s raised CancelledError', cb_id)
                    continue

                if not inspect.isawaitable(result):
                    continue
                if isinstance(callback, BackgroundCallback):
                    future = asyncio.ensure_future(result)
                    self._pending_callbacks.add(future)
                    future.add_done_callback(self._callback_done)
                elif asyncio.isfuture(result):
                    await self._await_listener_future(result)
                else:
                    await result
            except Exception:
                logger.exception('Error in callback %s', cb_id)
