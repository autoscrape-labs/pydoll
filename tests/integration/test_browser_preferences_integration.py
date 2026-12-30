"""Profile cleanup against a real browser launched with an explicit user directory."""

import pytest

from pydoll import Chrome


@pytest.mark.asyncio
async def test_fresh_custom_profile_with_preferences_closes_normally(ci_chrome_options, tmp_path):
    ci_chrome_options.add_argument(f'--user-data-dir={tmp_path}')
    ci_chrome_options.block_notifications = True
    async with Chrome(options=ci_chrome_options) as browser:
        await browser.start()
        process = browser._browser_process_manager._process
    assert process.poll() is not None
    assert (tmp_path / 'Default' / 'Preferences').exists()


@pytest.mark.asyncio
async def test_explicit_stop_restores_the_original_preferences(ci_chrome_options, tmp_path):
    prefs = tmp_path / 'Default' / 'Preferences'
    prefs.parent.mkdir()
    original = b'{"profile": {"name": "test"}}\n'
    prefs.write_bytes(original)
    ci_chrome_options.add_argument(f'--user-data-dir={tmp_path}')
    ci_chrome_options.block_notifications = True
    browser = Chrome(options=ci_chrome_options)
    await browser.start()
    await browser.stop()
    assert prefs.read_bytes() == original


@pytest.mark.asyncio
async def test_restarting_after_a_crash_does_not_replace_the_original_backup(
    ci_chrome_options, tmp_path
):
    prefs = tmp_path / 'Default' / 'Preferences'
    prefs.parent.mkdir()
    original = b'{"original": true}\n'
    prefs.write_bytes(original)
    ci_chrome_options.add_argument(f'--user-data-dir={tmp_path}')
    ci_chrome_options.block_notifications = True
    async with Chrome(options=ci_chrome_options) as browser:
        await browser.start()
        process = browser._browser_process_manager._process
        process.kill()
        process.wait(timeout=10)
        await browser.start()
    assert prefs.read_bytes() == original
    assert not list(prefs.parent.glob('Preferences.*'))
