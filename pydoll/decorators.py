from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
import traceback
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Coroutine, List, Type, TypeVar, cast
from uuid import uuid4

from pydoll.browser.requests.har_recorder import HarCapture, HarRecorder
from pydoll.browser.tab import Tab

if TYPE_CHECKING:
    from pydoll.protocol.network.har_types import Har

logger = logging.getLogger(__name__)

T = TypeVar('T')
F = TypeVar('F', bound=Callable[..., Any])

_REDACTED = '[REDACTED]'
_SENSITIVE_HEADERS = frozenset({'authorization', 'proxy-authorization', 'cookie', 'set-cookie'})
_MAX_NAME_LENGTH = 80


def _accepts_one_argument(callback: Callable[..., Any]) -> bool:
    """Whether ``callback`` can be called with a single positional argument.

    A builtin without an introspectable signature is treated as taking none:
    CPython's builtins that accept an argument carry a text signature
    (``list.append``, ``set.add``), and the ones that do not (``dict.clear``)
    are exactly the no-argument methods that get passed as retry hooks. Any
    other callable without a signature, such as a mock on Python versions
    that refuse to introspect it, receives the instance.
    """
    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        return not inspect.isbuiltin(callback)
    try:
        signature.bind(object())
    except TypeError:
        return False
    return True


class RetryConfig:
    def __init__(
        self,
        max_retries: int = 5,
        exceptions: Type[Exception] | List[Type[Exception]] = Exception,
        on_retry: Callable | None = None,
        delay: float = 0,
        exponential_backoff: bool = False,
    ):
        self.max_retries = max_retries
        self.exceptions = exceptions
        self.on_retry = on_retry
        self.delay = delay
        self.exponential_backoff = exponential_backoff

    def calculate_delay(self, attempt: int) -> float:
        if not self.delay:
            return 0
        return self.delay * (2**attempt if self.exponential_backoff else 1)

    def _invoke_on_retry(self, caller_instance: Any) -> Any:
        """Call ``on_retry`` with the decorated method's instance, or with no arguments
        when the callback does not take one.

        The form is decided from the callback's signature, never from a caught
        ``TypeError``, so a ``TypeError`` raised inside the callback propagates
        as the callback's own error instead of triggering a second call.
        """
        if not self.on_retry:
            return None
        if _accepts_one_argument(self.on_retry):
            return self.on_retry(caller_instance)
        return self.on_retry()

    async def call_callback(self, caller_instance: Any) -> None:
        result = self._invoke_on_retry(caller_instance)
        if inspect.isawaitable(result):
            await result

    def call_callback_sync(self, caller_instance: Any) -> None:
        """Run ``on_retry`` for a synchronous decorated function."""
        self._invoke_on_retry(caller_instance)

    async def handle_delay(self, attempt: int) -> None:
        """
        Wait for delay.

        Args:
            attempt (int): The current attempt number
        """
        wait_time = self.calculate_delay(attempt)
        if wait_time:
            await asyncio.sleep(wait_time)

    def handle_delay_sync(self, attempt: int) -> None:
        """Block for the delay of a synchronous decorated function."""
        wait_time = self.calculate_delay(attempt)
        if wait_time:
            time.sleep(wait_time)

    def is_matching_exception(self, exc: Exception) -> bool:
        if isinstance(self.exceptions, (list, tuple)):
            return any(isinstance(exc, e) for e in self.exceptions)
        return isinstance(exc, self.exceptions)


def retry(
    max_retries: int = 5,
    exceptions: Type[Exception] | List[Type[Exception]] = Exception,
    on_retry: Callable | None = None,
    delay: float = 0,
    exponential_backoff: bool = False,
    exception_to_raise: Exception | None = None,
):
    """
    Decorator to try to execute a function again in case of exception.
    For greater control, it is a good practice to specify the exceptions that should be handled.

    Works on both ``async def`` and plain ``def`` functions. A synchronous function gets a
    synchronous wrapper, so ``on_retry`` must then be synchronous as well.

    Args:
        max_retries (int): Maximum number of attempts
        exceptions (type[Exception] | list[type[Exception]]): Exception types that should be
            handled
        on_retry (Callable | None, optional): Function called after each failed attempt
        delay (float): Delay between attempts in seconds
        exponential_backoff (bool): If True, increase the delay exponentially

    Usage:
        @retry(
            max_retries=3,
            exceptions=[ValueError, TypeError],
            delay=1
        )
        def my_function():
            ...
    """
    config = RetryConfig(
        max_retries=max_retries,
        exceptions=exceptions,
        on_retry=on_retry,
        delay=delay,
        exponential_backoff=exponential_backoff,
    )

    def decorator(func: F) -> F:
        if not inspect.iscoroutinefunction(func):
            return _sync_retry(func, config, exception_to_raise)

        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            last_exception: Exception | None = None
            caller_instance = args[0] if args else None

            for attempt in range(config.max_retries + 1):
                try:
                    return await func(*args, **kwargs)
                except Exception as exc:
                    logger.error(
                        f'Error trying to execute the function {func.__name__}: '
                        f'{traceback.format_exc()}'
                    )
                    if not config.is_matching_exception(exc):
                        raise exc

                    last_exception = exc

                    if attempt < config.max_retries:
                        await config.handle_delay(attempt + 1)
                        await config.call_callback(caller_instance)
                    continue

            if last_exception is not None:
                raise exception_to_raise or last_exception

            raise RuntimeError('Unreachable: all retries exhausted without exception')

        return cast(F, wrapper)

    return decorator


def _sync_retry(func: F, config: RetryConfig, exception_to_raise: Exception | None) -> F:
    """Build the retry wrapper for a synchronous function."""

    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        last_exception: Exception | None = None
        caller_instance = args[0] if args else None

        for attempt in range(config.max_retries + 1):
            try:
                return func(*args, **kwargs)
            except Exception as exc:
                logger.error(
                    f'Error trying to execute the function {func.__name__}: '
                    f'{traceback.format_exc()}'
                )
                if not config.is_matching_exception(exc):
                    raise exc

                last_exception = exc

                if attempt < config.max_retries:
                    config.handle_delay_sync(attempt + 1)
                    config.call_callback_sync(caller_instance)
                continue

        if last_exception is not None:
            raise exception_to_raise or last_exception

        raise RuntimeError('Unreachable: all retries exhausted without exception')

    return cast(F, wrapper)


@dataclass(frozen=True)
class _SnapshotConfig:
    output_dir: Path
    exceptions: tuple[Type[Exception], ...]
    bundle: bool
    redact: bool
    timeout: float


class _SnapshotSession:
    """Network recording around one call of a function decorated with ``debug_snapshot``.

    Debugging must never change the outcome of the decorated function, so every
    step here is time-limited and logs its own failure instead of raising it.
    """

    def __init__(self, tab: Tab, config: _SnapshotConfig):
        self._tab = tab
        self._config = config
        self._recorder = HarRecorder(tab)
        self._recording = False
        self._started = False

    async def start(self) -> None:
        self._recording = True
        self._started = await self._attempt('start network recording', self._recorder.start())
        if not self._started:
            await self.stop()

    async def stop(self) -> None:
        """Stop recording. Safe to call more than once."""
        if not self._recording:
            return
        self._recording = False
        await self._attempt('stop network recording', self._recorder.stop())

    async def capture(self, name: str, exc: Exception) -> None:
        """Write the traceback, the recorded network and the page bundle to a new folder."""
        try:
            folder = self._create_folder(name)
        except OSError:
            logger.warning('Debug snapshot: cannot create a folder', exc_info=True)
            return

        try:
            report = ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            (folder / 'traceback.log').write_text(report, encoding='utf-8', errors='replace')
        except Exception:
            logger.warning('Debug snapshot: cannot write the traceback', exc_info=True)

        await self.stop()
        if self._started:
            try:
                self._save_har(folder / 'network.har')
            except Exception:
                logger.warning('Debug snapshot: cannot write the HAR file', exc_info=True)

        if self._config.bundle:
            save_bundle = self._tab.save_bundle(folder / 'bundle.zip')
            await self._attempt('save the page bundle', save_bundle)

        logger.info('Debug snapshot saved to %s', folder)

    async def _attempt(self, step: str, awaitable: Coroutine[Any, Any, Any]) -> bool:
        try:
            await asyncio.wait_for(awaitable, self._config.timeout)
        except Exception:
            logger.warning('Debug snapshot: failed to %s', step, exc_info=True)
            return False
        return True

    def _create_folder(self, name: str) -> Path:
        # Qualified names such as ``outer.<locals>.inner`` are not valid paths on Windows
        safe_name = re.sub(r'[^\w.-]+', '_', name)[-_MAX_NAME_LENGTH:].strip('_.')
        timestamp = datetime.now(tz=timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        folder = self._config.output_dir / f'{safe_name}-{timestamp}-{uuid4().hex[:6]}'
        folder.mkdir(parents=True)
        return folder

    def _save_har(self, path: Path) -> None:
        har = HarCapture(self._recorder).to_dict()
        if self._config.redact:
            har = _redact_har(har)
        path.write_text(json.dumps(har, indent=2, ensure_ascii=False), encoding='utf-8')


def _redact_har(har: Har) -> Har:
    """Return a copy of ``har`` with credential headers and cookie values masked."""
    redacted = deepcopy(har)
    for entry in redacted['log']['entries']:
        for message in (entry['request'], entry['response']):
            for header in message['headers']:
                if header['name'].lower() in _SENSITIVE_HEADERS:
                    header['value'] = _REDACTED
            for cookie in message['cookies']:
                cookie['value'] = _REDACTED
    return redacted


def _find_tab(
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    tab_type: type,
) -> Any:
    """The first argument that is a ``tab_type``, falling back to ``self.tab``."""
    for value in (*args, *kwargs.values()):
        if isinstance(value, tab_type):
            return value
    if args:
        tab = getattr(args[0], 'tab', None)
        if isinstance(tab, tab_type):
            return tab
    raise TypeError(
        f'debug_snapshot found no {tab_type.__module__}.{tab_type.__name__} for '
        f'{func.__qualname__}(): pass one as an argument or expose it as self.tab'
    )


def debug_snapshot(
    output_dir: str | Path = 'debug_snapshots',
    exceptions: Type[Exception] | List[Type[Exception]] = Exception,
    bundle: bool = True,
    redact: bool = True,
    timeout: float = 30,
) -> Callable[[F], F]:
    """
    Decorator that saves debugging context when a function raises.

    Network traffic of the tab is recorded while the function runs. If it raises
    a matching exception, a new folder is created inside ``output_dir`` with
    ``traceback.log``, ``network.har`` and ``bundle.zip`` (the page as it was at
    the moment of the failure), and the exception is raised again unchanged.
    Nothing is written when the function succeeds. A step that fails while
    collecting is logged and skipped.

    The tab is the first argument that is a ``Tab``, or else the ``tab``
    attribute of the first argument. ``async def`` functions take a
    ``pydoll.browser.tab.Tab``; plain functions take a ``pydoll.sync.Tab``.

    Warning:
        The snapshot may hold sensitive data. ``redact`` only masks credential
        headers and cookie values in ``network.har``. URLs, request and response
        bodies, the traceback and the page bundle are saved as they are.

    Args:
        output_dir (str | Path): Directory that receives the snapshot folders
        exceptions (type[Exception] | list[type[Exception]]): Exception types that
            produce a snapshot
        bundle (bool): If True, also save the page bundle
        redact (bool): If True, mask ``Authorization``, ``Proxy-Authorization``,
            ``Cookie`` and ``Set-Cookie`` headers and cookie values in the HAR
        timeout (float): Maximum seconds for each collection step

    Raises:
        TypeError: When applied to a generator function, or when a call has no tab.

    Usage:
        @debug_snapshot(output_dir='failures')
        async def checkout(tab):
            ...
    """
    config = _SnapshotConfig(
        output_dir=Path(output_dir),
        exceptions=tuple(exceptions) if isinstance(exceptions, (list, tuple)) else (exceptions,),
        bundle=bundle,
        redact=redact,
        timeout=timeout,
    )

    def decorator(func: F) -> F:
        if inspect.isgeneratorfunction(func) or inspect.isasyncgenfunction(func):
            raise TypeError('debug_snapshot does not support generator functions')
        if not inspect.iscoroutinefunction(func):
            return _sync_debug_snapshot(func, config)

        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            session = _SnapshotSession(_find_tab(func, args, kwargs, Tab), config)
            try:
                await session.start()
                return await func(*args, **kwargs)
            except config.exceptions as exc:
                await session.capture(func.__qualname__, exc)
                raise
            finally:
                await session.stop()

        return cast(F, wrapper)

    return decorator


def _sync_debug_snapshot(func: F, config: _SnapshotConfig) -> F:
    """Build the snapshot wrapper for a synchronous function."""

    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        # Imported here so that using this module does not load the sync API
        from pydoll.sync._generated import Tab as SyncTab  # noqa: PLC0415
        from pydoll.sync._runtime import run_sync  # noqa: PLC0415

        facade = _find_tab(func, args, kwargs, SyncTab)
        session = _SnapshotSession(facade.impl, config)
        try:
            run_sync(session.start())
            return func(*args, **kwargs)
        except config.exceptions as exc:
            run_sync(session.capture(func.__qualname__, exc))
            raise
        finally:
            run_sync(session.stop())

    return cast(F, wrapper)
