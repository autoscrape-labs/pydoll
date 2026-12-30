"""Overrides in a caller-owned profile must survive every shutdown path."""

import json
from unittest.mock import AsyncMock

import pytest

from pydoll import Chrome
from pydoll.exceptions import FailedToStartBrowser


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
