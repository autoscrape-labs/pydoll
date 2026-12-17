"""Unit tests for Request._encode_files and files-related validation.

These tests are deterministic and require no browser.  They exercise the
encoding path and the ValueError guards introduced with FormData/Blob/File
support.
"""

from __future__ import annotations

import base64

import pytest

from pydoll.browser.requests.request import Request


# ---------------------------------------------------------------------------
# _encode_files
# ---------------------------------------------------------------------------


def test_encode_files_bytes_produces_blob_entry():
    data = b'raw bytes payload'
    result = Request._encode_files({'field': data})
    entry = result['field']
    assert entry['filename'] is None
    assert entry['type'] == 'application/octet-stream'
    assert base64.b64decode(entry['data']) == data


def test_encode_files_tuple_two_guesses_mime_from_filename():
    data = b'\x89PNG\r\n'
    result = Request._encode_files({'img': ('photo.png', data)})
    entry = result['img']
    assert entry['filename'] == 'photo.png'
    assert entry['type'] == 'image/png'
    assert base64.b64decode(entry['data']) == data


def test_encode_files_tuple_two_unknown_extension_falls_back():
    data = b'binary'
    result = Request._encode_files({'x': ('file.unknownext', data)})
    assert result['x']['type'] == 'application/octet-stream'


def test_encode_files_tuple_three_uses_explicit_mime():
    data = b'%PDF-1.4'
    result = Request._encode_files({'doc': ('report.pdf', data, 'application/pdf')})
    entry = result['doc']
    assert entry['filename'] == 'report.pdf'
    assert entry['type'] == 'application/pdf'
    assert base64.b64decode(entry['data']) == data


def test_encode_files_tuple_three_none_mime_falls_back():
    data = b'data'
    result = Request._encode_files({'f': ('f.bin', data, None)})
    assert result['f']['type'] == 'application/octet-stream'


def test_encode_files_multiple_fields_all_encoded():
    files = {
        'a': b'bytes-a',
        'b': ('b.txt', b'bytes-b'),
        'c': ('c.csv', b'bytes-c', 'text/csv'),
    }
    result = Request._encode_files(files)
    assert set(result.keys()) == {'a', 'b', 'c'}
    for key, entry in result.items():
        raw = files[key]
        expected_bytes = raw if isinstance(raw, bytes) else raw[1]
        assert base64.b64decode(entry['data']) == expected_bytes


def test_encode_files_base64_is_ascii_string():
    result = Request._encode_files({'f': b'\x00\x01\x02\xff'})
    assert isinstance(result['f']['data'], str)
    # Must be decodable ASCII (base64 alphabet)
    result['f']['data'].encode('ascii')


def test_encode_files_invalid_tuple_length_raises():
    with pytest.raises(ValueError, match='2 or 3 elements'):
        Request._encode_files({'bad': ('name', b'data', 'type', 'extra')})


def test_encode_files_invalid_value_type_raises():
    with pytest.raises(ValueError, match='expected bytes or tuple'):
        Request._encode_files({'bad': 'string-not-bytes'})


# ---------------------------------------------------------------------------
# ValueError guards on request()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_raises_when_json_and_files_combined():
    req = Request(tab=None)
    with pytest.raises(ValueError, match='mutually exclusive'):
        await req.request('POST', 'http://example.com', json={'a': 1}, files={'f': b'x'})


@pytest.mark.asyncio
async def test_request_raises_when_raw_string_data_and_files_combined():
    req = Request(tab=None)
    with pytest.raises(ValueError, match='dict/list/tuple'):
        await req.request('POST', 'http://example.com', data='raw', files={'f': b'x'})


@pytest.mark.asyncio
async def test_request_raises_when_raw_bytes_data_and_files_combined():
    req = Request(tab=None)
    with pytest.raises(ValueError, match='dict/list/tuple'):
        await req.request('POST', 'http://example.com', data=b'raw', files={'f': b'x'})


@pytest.mark.asyncio
async def test_request_allows_dict_data_with_files():
    """dict data + files must not raise at validation time (raises later at fetch)."""
    req = Request(tab=None)
    with pytest.raises(Exception) as exc_info:
        await req.request('POST', 'http://example.com', data={'k': 'v'}, files={'f': b'x'})
    # Must NOT be the ValueError we guard against
    assert not isinstance(exc_info.value, ValueError)
