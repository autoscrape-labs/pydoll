"""debug_snapshot on a plain function against a real browser through pydoll.sync."""

import json
import zipfile
from pathlib import Path

import pytest

from pydoll.decorators import debug_snapshot
from pydoll.sync import Chrome
from tests.browser_options import ci_options

PAGE = (Path(__file__).resolve().parents[1] / 'pages' / 'test_core_simple.html').as_uri()


def test_failure_saves_snapshot_and_keeps_tab_usable(tmp_path):
    with Chrome(options=ci_options()) as browser:
        tab = browser.start()

        @debug_snapshot(output_dir=tmp_path)
        def flow(tab):
            tab.go_to(PAGE)
            raise ValueError('broken flow')

        with pytest.raises(ValueError, match='broken flow'):
            flow(tab)

        assert tab.current_url() == PAGE

    [folder] = tmp_path.iterdir()
    assert 'broken flow' in (folder / 'traceback.log').read_text(encoding='utf-8')
    entries = json.loads((folder / 'network.har').read_text(encoding='utf-8'))['log']['entries']
    assert any(entry['request']['url'] == PAGE for entry in entries)
    with zipfile.ZipFile(folder / 'bundle.zip') as bundle:
        assert 'index.html' in bundle.namelist()
