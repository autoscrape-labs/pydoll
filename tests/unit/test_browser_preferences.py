"""Keep existing preferences intact across browser shutdown and failed starts."""

import asyncio
import json
import os
from unittest.mock import AsyncMock, Mock

import pytest

from pydoll import Chrome
from pydoll.exceptions import BrowserNotRunning, FailedToStartBrowser


def _browser(profile):
    browser = Chrome()
    browser.options.add_argument(f'--user-data-dir={profile}')
    browser.options.browser_preferences = {'updated': 2}
    return browser


@pytest.mark.asyncio
async def test_new_profile_does_not_restore_an_unrelated_backup(tmp_path):
    folder = tmp_path / 'Default'
    folder.mkdir()
    stale = folder / 'Preferences.backup'
    stale.write_text('unrelated', encoding='utf-8')
    browser = _browser(tmp_path)
    browser._connection_handler.close = AsyncMock()
    async with browser:
        browser._setup_user_dir()
    browser._connection_handler.close.assert_awaited()
    assert json.loads((folder / 'Preferences').read_text())['updated'] == 2
    assert stale.read_text() == 'unrelated'


@pytest.mark.asyncio
@pytest.mark.parametrize('original', [b'{"preserve": true}\n', b'invalid json'])
async def test_original_preferences_are_restored_after_process_shutdown(tmp_path, original):
    folder = tmp_path / 'Default'
    folder.mkdir()
    prefs = folder / 'Preferences'
    prefs.write_bytes(original)
    browser = _browser(tmp_path)
    browser._browser_process_manager.stop_process = lambda: prefs.write_bytes(b'last browser write')
    async with browser:
        browser._setup_user_dir()
        assert json.loads(prefs.read_text())['updated'] == 2
    assert prefs.read_bytes() == original
    assert list(folder.iterdir()) == [prefs]


@pytest.mark.asyncio
async def test_failed_start_restores_the_original_profile(tmp_path, monkeypatch):
    browser = _browser(tmp_path)
    prefs = tmp_path / 'Default' / 'Preferences'
    prefs.parent.mkdir()
    prefs.write_bytes(b'{"original": 1}')
    browser.options.binary_location = 'unused'

    def fail(*args):
        assert json.loads(prefs.read_text()) == {'original': 1, 'updated': 2}
        raise FailedToStartBrowser('simulated failure')

    monkeypatch.setattr(browser._browser_process_manager, 'start_browser_process', fail)
    with pytest.raises(FailedToStartBrowser, match='simulated failure'):
        await browser.start()
    assert prefs.read_bytes() == b'{"original": 1}'
    assert list(prefs.parent.iterdir()) == [prefs]


@pytest.mark.asyncio
async def test_an_override_preserves_a_linked_preferences_file(tmp_path):
    prefs = tmp_path / 'Default' / 'Preferences'
    prefs.parent.mkdir()
    original = tmp_path / 'original'
    original.write_bytes(b'{"original": 1}')
    os.link(original, prefs)

    async with _browser(tmp_path) as browser:
        browser._setup_user_dir()
        assert json.loads(prefs.read_bytes())['updated'] == 2
        assert original.read_bytes() == b'{"original": 1}'
    assert prefs.samefile(original)
    assert original.read_bytes() == b'{"original": 1}'


@pytest.mark.asyncio
async def test_bad_preferences_do_not_leave_partial_json_in_a_new_profile(tmp_path):
    browser = _browser(tmp_path)
    browser.options.browser_preferences = {'bad': object()}
    browser.options.binary_location = 'unused'
    with pytest.raises(TypeError):
        await browser.start()
    assert not (tmp_path / 'Default' / 'Preferences').exists()


@pytest.mark.asyncio
async def test_concurrent_stops_share_one_profile_restore(tmp_path):
    prefs = tmp_path / 'Default' / 'Preferences'
    prefs.parent.mkdir()
    prefs.write_bytes(b'{"original": 1}')
    browser = _browser(tmp_path)
    browser._setup_user_dir()
    stop = browser._browser_process_manager.stop_process = Mock()
    results = await asyncio.gather(browser.stop(), browser.stop(), return_exceptions=True)

    assert all(isinstance(result, BrowserNotRunning) for result in results)
    stop.assert_called_once_with()
    assert prefs.read_bytes() == b'{"original": 1}'
