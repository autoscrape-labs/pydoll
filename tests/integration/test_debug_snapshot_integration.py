"""Integration tests for debug_snapshot with a real browser and a local server."""

import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from pydoll.browser.chromium import Chrome
from pydoll.decorators import debug_snapshot
from tests.browser_options import ci_options

_PAGE = b"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Snapshot page</title></head>
<body><div id="content">ready</div></body></html>"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        is_api = self.path == '/api'
        body = b'{"ok": true}' if is_api else _PAGE
        self.send_response(200)
        self.send_header('Content-Type', 'application/json' if is_api else 'text/html')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Set-Cookie', 'session=secret-cookie; Path=/')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(scope='module')
def site():
    server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_address[1]}/'
    finally:
        server.shutdown()
        server.server_close()


async def _browse_and_fail(tab, site):
    await tab.go_to(site)
    await tab.execute_script('return fetch("/api").then(r => r.text())', await_promise=True)
    raise ValueError('broken flow')


@pytest.mark.asyncio
async def test_failure_saves_network_and_bundle(tab, site, tmp_path):
    network_was_enabled = tab.network_events_enabled
    flow = debug_snapshot(output_dir=tmp_path)(_browse_and_fail)

    with pytest.raises(ValueError, match='broken flow'):
        await flow(tab, site)

    [folder] = tmp_path.iterdir()
    assert 'broken flow' in (folder / 'traceback.log').read_text(encoding='utf-8')

    har_text = (folder / 'network.har').read_text(encoding='utf-8')
    entries = json.loads(har_text)['log']['entries']
    assert any(entry['request']['url'] == f'{site}api' for entry in entries)
    assert 'secret-cookie' not in har_text
    assert '[REDACTED]' in har_text

    with zipfile.ZipFile(folder / 'bundle.zip') as bundle:
        assert 'Snapshot page' in bundle.read('index.html').decode('utf-8')

    assert tab.network_events_enabled == network_was_enabled
    assert await tab.title() == 'Snapshot page'


@pytest.mark.asyncio
async def test_closed_browser_keeps_original_exception(tmp_path):
    browser = Chrome(options=ci_options())
    await browser.start()
    stopped = False

    @debug_snapshot(output_dir=tmp_path, timeout=5)
    async def flow(tab):
        nonlocal stopped
        await browser.stop()
        stopped = True
        raise ValueError('browser is gone')

    try:
        tab = await browser.new_tab()
        with pytest.raises(ValueError, match='browser is gone'):
            await flow(tab)
    finally:
        if not stopped:
            await browser.stop()

    [folder] = tmp_path.iterdir()
    assert (folder / 'traceback.log').exists()
    assert not (folder / 'bundle.zip').exists()
