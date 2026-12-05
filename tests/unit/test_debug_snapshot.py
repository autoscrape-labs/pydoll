"""Unit tests for the debug_snapshot decorator (no browser)."""

import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from pydoll.browser.tab import Tab
from pydoll.decorators import debug_snapshot, retry
from pydoll.protocol.network.events import NetworkEvent


def make_tab():
    """A Tab double that keeps the callbacks the HAR recorder registers."""
    tab = MagicMock(spec=Tab)
    tab.network_events_enabled = False
    tab.handlers = {}

    async def on(event_name, handler):
        tab.handlers[event_name] = handler
        return len(tab.handlers)

    async def save_bundle(path, inline_assets=False):
        Path(path).write_bytes(b'zip')

    tab.on.side_effect = on
    tab.save_bundle.side_effect = save_bundle
    return tab


def emit_exchange(tab):
    """Feed the recorder one request carrying credentials and its response."""
    tab.handlers[NetworkEvent.REQUEST_WILL_BE_SENT]({
        'params': {
            'requestId': '1',
            'request': {
                'url': 'https://example.com/',
                'method': 'GET',
                'headers': {
                    'AUTHORIZATION': 'Bearer secret-token',
                    'proxy-authorization': 'Basic secret-proxy',
                    'Cookie': 'session=secret-cookie',
                    'Accept': 'text/html',
                },
            },
            'wallTime': 1700000000.0,
            'timestamp': 1.0,
            'type': 'Document',
        }
    })
    tab.handlers[NetworkEvent.RESPONSE_RECEIVED]({
        'params': {
            'requestId': '1',
            'timestamp': 2.0,
            'response': {
                'status': 200,
                'statusText': 'OK',
                'headers': {'Set-Cookie': 'session=secret-set-cookie; HttpOnly'},
                'mimeType': 'text/html',
            },
        }
    })


def snapshots(directory):
    return sorted(directory.iterdir()) if directory.exists() else []


def only_snapshot(directory):
    found = snapshots(directory)
    assert len(found) == 1
    return found[0]


@pytest.fixture
def out(tmp_path):
    return tmp_path / 'snapshots'


class TestSuccess:
    @pytest.mark.asyncio
    async def test_returns_value_without_writing_and_stops_recording(self, out):
        tab = make_tab()

        @debug_snapshot(output_dir=out)
        async def flow(tab):
            return 42

        assert await flow(tab) == 42
        assert snapshots(out) == []
        tab.enable_network_events.assert_awaited_once()
        tab.disable_network_events.assert_awaited_once()
        assert tab.remove_callback.await_count == 7
        tab.save_bundle.assert_not_called()

    @pytest.mark.asyncio
    async def test_leaves_network_events_on_when_already_enabled(self, out):
        tab = make_tab()
        tab.network_events_enabled = True

        @debug_snapshot(output_dir=out)
        async def flow(tab):
            return None

        await flow(tab)
        tab.disable_network_events.assert_not_called()

    @pytest.mark.asyncio
    async def test_stop_failure_does_not_affect_result(self, out):
        tab = make_tab()
        tab.disable_network_events.side_effect = RuntimeError('gone')

        @debug_snapshot(output_dir=out)
        async def flow(tab):
            return 'ok'

        assert await flow(tab) == 'ok'


class TestFailure:
    @pytest.mark.asyncio
    async def test_writes_artifacts_and_reraises_same_exception(self, out):
        tab = make_tab()
        error = ValueError('boom')

        @debug_snapshot(output_dir=out)
        async def flow(tab):
            emit_exchange(tab)
            raise error

        with pytest.raises(ValueError) as raised:
            await flow(tab)

        assert raised.value is error
        folder = only_snapshot(out)
        assert sorted(p.name for p in folder.iterdir()) == [
            'bundle.zip',
            'network.har',
            'traceback.log',
        ]
        assert 'ValueError: boom' in (folder / 'traceback.log').read_text(encoding='utf-8')
        har = json.loads((folder / 'network.har').read_text(encoding='utf-8'))
        assert har['log']['entries'][0]['request']['url'] == 'https://example.com/'
        tab.disable_network_events.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_bundle_can_be_disabled(self, out):
        tab = make_tab()

        @debug_snapshot(output_dir=out, bundle=False)
        async def flow(tab):
            raise ValueError

        with pytest.raises(ValueError):
            await flow(tab)

        assert not (only_snapshot(out) / 'bundle.zip').exists()
        tab.save_bundle.assert_not_called()

    @pytest.mark.asyncio
    async def test_each_failure_gets_its_own_folder_with_a_safe_name(self, out):
        tab = make_tab()

        @debug_snapshot(output_dir=out)
        async def flow(tab):
            raise ValueError

        for _ in range(2):
            with pytest.raises(ValueError):
                await flow(tab)

        found = snapshots(out)
        assert len(found) == 2
        assert all('<' not in p.name and '>' not in p.name for p in found)
        assert all('flow' in p.name for p in found)

    @pytest.mark.asyncio
    async def test_unwritable_output_dir_keeps_original_error(self, tmp_path):
        blocker = tmp_path / 'file'
        blocker.write_text('not a directory')
        tab = make_tab()

        @debug_snapshot(output_dir=blocker)
        async def flow(tab):
            raise ValueError('original')

        with pytest.raises(ValueError, match='original'):
            await flow(tab)
        tab.disable_network_events.assert_awaited_once()


class TestExceptionFilter:
    @pytest.mark.parametrize('exceptions', [KeyError, [KeyError, OSError]])
    @pytest.mark.asyncio
    async def test_non_matching_exception_writes_nothing(self, out, exceptions):
        tab = make_tab()

        @debug_snapshot(output_dir=out, exceptions=exceptions)
        async def flow(tab):
            raise ValueError

        with pytest.raises(ValueError):
            await flow(tab)

        assert snapshots(out) == []
        tab.disable_network_events.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_matching_exception_from_list(self, out):
        @debug_snapshot(output_dir=out, exceptions=[KeyError, OSError])
        async def flow(tab):
            raise OSError

        with pytest.raises(OSError):
            await flow(make_tab())

        only_snapshot(out)


class TestTabResolution:
    @pytest.mark.asyncio
    async def test_keyword_argument(self, out):
        tab = make_tab()

        @debug_snapshot(output_dir=out)
        async def flow(name, page):
            raise ValueError

        with pytest.raises(ValueError):
            await flow('x', page=tab)

        tab.save_bundle.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_tab_attribute_of_self(self, out):
        class Bot:
            def __init__(self):
                self.tab = make_tab()

            @debug_snapshot(output_dir=out)
            async def run(self):
                raise ValueError

        bot = Bot()
        with pytest.raises(ValueError):
            await bot.run()

        bot.tab.save_bundle.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_missing_tab_raises_before_running(self, out):
        calls = []

        @debug_snapshot(output_dir=out)
        async def flow(value):
            calls.append(value)

        with pytest.raises(TypeError, match='Tab'):
            await flow(1)

        assert calls == []


class TestResilience:
    @pytest.mark.parametrize('method', ['on', 'enable_network_events'])
    @pytest.mark.asyncio
    async def test_start_failure_still_runs_function(self, out, method):
        tab = make_tab()
        getattr(tab, method).side_effect = RuntimeError('cannot record')

        @debug_snapshot(output_dir=out)
        async def flow(tab):
            raise ValueError('original')

        with pytest.raises(ValueError, match='original'):
            await flow(tab)

        folder = only_snapshot(out)
        assert (folder / 'traceback.log').exists()
        assert not (folder / 'network.har').exists()

    @pytest.mark.parametrize('method', ['remove_callback', 'disable_network_events'])
    @pytest.mark.asyncio
    async def test_stop_failure_still_saves_everything(self, out, method):
        tab = make_tab()
        getattr(tab, method).side_effect = RuntimeError('gone')

        @debug_snapshot(output_dir=out)
        async def flow(tab):
            raise ValueError('original')

        with pytest.raises(ValueError, match='original'):
            await flow(tab)

        folder = only_snapshot(out)
        assert (folder / 'network.har').exists()
        assert (folder / 'bundle.zip').exists()

    @pytest.mark.asyncio
    async def test_bundle_failure_keeps_other_files(self, out):
        tab = make_tab()
        tab.save_bundle.side_effect = RuntimeError('crashed')

        @debug_snapshot(output_dir=out)
        async def flow(tab):
            raise ValueError('original')

        with pytest.raises(ValueError, match='original'):
            await flow(tab)

        folder = only_snapshot(out)
        assert sorted(p.name for p in folder.iterdir()) == ['network.har', 'traceback.log']

    @pytest.mark.parametrize('method', ['save_bundle', 'disable_network_events'])
    @pytest.mark.asyncio
    async def test_hanging_step_times_out(self, out, method):
        tab = make_tab()

        async def hang(*args, **kwargs):
            await asyncio.sleep(60)

        getattr(tab, method).side_effect = hang

        @debug_snapshot(output_dir=out, timeout=0.05)
        async def flow(tab):
            raise ValueError('original')

        with pytest.raises(ValueError, match='original'):
            await asyncio.wait_for(flow(tab), 5)

        assert (only_snapshot(out) / 'network.har').exists()

    @pytest.mark.asyncio
    async def test_cancellation_stops_recording_without_snapshot(self, out):
        tab = make_tab()
        started = asyncio.Event()

        @debug_snapshot(output_dir=out)
        async def flow(tab):
            started.set()
            await asyncio.sleep(60)

        task = asyncio.ensure_future(flow(tab))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert snapshots(out) == []
        tab.disable_network_events.assert_awaited_once()


class TestRedaction:
    @staticmethod
    async def failing_har(out, **options):
        @debug_snapshot(output_dir=out, **options)
        async def flow(tab):
            emit_exchange(tab)
            raise ValueError

        with pytest.raises(ValueError):
            await flow(make_tab())

        return (only_snapshot(out) / 'network.har').read_text(encoding='utf-8')

    @pytest.mark.asyncio
    async def test_credentials_are_masked_by_default(self, out):
        text = await self.failing_har(out)

        assert 'secret' not in text
        entry = json.loads(text)['log']['entries'][0]
        headers = {h['name']: h['value'] for h in entry['request']['headers']}
        assert headers['AUTHORIZATION'] == '[REDACTED]'
        assert headers['Accept'] == 'text/html'
        assert [c['name'] for c in entry['request']['cookies']] == ['session']
        assert entry['response']['cookies'][0]['value'] == '[REDACTED]'

    @pytest.mark.asyncio
    async def test_redaction_can_be_disabled(self, out):
        text = await self.failing_har(out, redact=False)

        for secret in ('secret-token', 'secret-proxy', 'secret-cookie', 'secret-set-cookie'):
            assert secret in text


class TestDecoration:
    def test_preserves_metadata(self):
        @debug_snapshot()
        async def flow(tab):
            """Docstring."""

        assert flow.__name__ == 'flow'
        assert flow.__doc__ == 'Docstring.'

    def test_generator_functions_are_rejected(self):
        async def stream(tab):
            yield 1

        def numbers(tab):
            yield 1

        for func in (stream, numbers):
            with pytest.raises(TypeError, match='generator'):
                debug_snapshot()(func)

    @pytest.mark.parametrize(('retry_outside', 'expected'), [(True, 3), (False, 1)])
    @pytest.mark.asyncio
    async def test_order_with_retry(self, out, retry_outside, expected):
        attempts = []
        snapshot = debug_snapshot(output_dir=out)
        retrying = retry(max_retries=2, exceptions=ValueError)

        async def flow(tab):
            attempts.append(1)
            raise ValueError

        decorated = retrying(snapshot(flow)) if retry_outside else snapshot(retrying(flow))

        with pytest.raises(ValueError):
            await decorated(make_tab())

        assert len(attempts) == 3
        assert len(snapshots(out)) == expected
