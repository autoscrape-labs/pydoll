"""debug_snapshot on plain functions driving the synchronous Tab facade."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from pydoll.browser.tab import Tab as AsyncTab
from pydoll.decorators import debug_snapshot
from pydoll.sync import Tab


def make_sync_tab():
    impl = MagicMock(spec=AsyncTab)
    impl.network_events_enabled = False

    async def save_bundle(path, inline_assets=False):
        Path(path).write_bytes(b'zip')

    impl.on.return_value = 1
    impl.save_bundle.side_effect = save_bundle
    return Tab._wrap(impl)


def test_success_writes_nothing(tmp_path):
    tab = make_sync_tab()

    @debug_snapshot(output_dir=tmp_path)
    def flow(tab):
        return 42

    assert flow(tab) == 42
    assert list(tmp_path.iterdir()) == []
    tab.impl.disable_network_events.assert_awaited_once()


def test_failure_writes_artifacts_and_reraises(tmp_path):
    error = ValueError('boom')

    @debug_snapshot(output_dir=tmp_path)
    def flow(tab):
        raise error

    with pytest.raises(ValueError) as raised:
        flow(make_sync_tab())

    assert raised.value is error
    [folder] = tmp_path.iterdir()
    assert sorted(p.name for p in folder.iterdir()) == [
        'bundle.zip',
        'network.har',
        'traceback.log',
    ]


def test_keyboard_interrupt_stops_recording_without_snapshot(tmp_path):
    tab = make_sync_tab()

    @debug_snapshot(output_dir=tmp_path)
    def flow(tab):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        flow(tab)

    assert list(tmp_path.iterdir()) == []
    tab.impl.disable_network_events.assert_awaited_once()


def test_async_tab_is_rejected_in_plain_function(tmp_path):
    @debug_snapshot(output_dir=tmp_path)
    def flow(tab):
        raise AssertionError('must not run')

    with pytest.raises(TypeError, match='Tab'):
        flow(MagicMock(spec=AsyncTab))
