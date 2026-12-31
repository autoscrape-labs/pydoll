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
# Helper: convert list-of-pairs result to a dict for single-field lookups
# ---------------------------------------------------------------------------

def _to_dict(pairs: list[list]) -> dict[str, dict]:
    """Convert _encode_files result to dict (only valid when names are unique)."""
    return {name: info for name, info in pairs}


# ---------------------------------------------------------------------------
# _encode_files
# ---------------------------------------------------------------------------


def test_encode_files_bytes_produces_blob_entry():
    data = b'raw bytes payload'
    result = Request._encode_files({'field': data})
    entry = _to_dict(result)['field']
    assert entry['filename'] is None
    assert entry['type'] == 'application/octet-stream'
    assert base64.b64decode(entry['data']) == data


def test_encode_files_tuple_two_guesses_mime_from_filename():
    data = b'\x89PNG\r\n'
    result = Request._encode_files({'img': ('photo.png', data)})
    entry = _to_dict(result)['img']
    assert entry['filename'] == 'photo.png'
    assert entry['type'] == 'image/png'
    assert base64.b64decode(entry['data']) == data


def test_encode_files_tuple_two_unknown_extension_falls_back():
    data = b'binary'
    result = Request._encode_files({'x': ('file.unknownext', data)})
    assert _to_dict(result)['x']['type'] == 'application/octet-stream'


def test_encode_files_tuple_three_uses_explicit_mime():
    data = b'%PDF-1.4'
    result = Request._encode_files({'doc': ('report.pdf', data, 'application/pdf')})
    entry = _to_dict(result)['doc']
    assert entry['filename'] == 'report.pdf'
    assert entry['type'] == 'application/pdf'
    assert base64.b64decode(entry['data']) == data


def test_encode_files_tuple_three_none_mime_falls_back():
    data = b'data'
    result = Request._encode_files({'f': ('f.bin', data, None)})
    assert _to_dict(result)['f']['type'] == 'application/octet-stream'


def test_encode_files_multiple_fields_all_encoded():
    files = {
        'a': b'bytes-a',
        'b': ('b.txt', b'bytes-b'),
        'c': ('c.csv', b'bytes-c', 'text/csv'),
    }
    result = Request._encode_files(files)
    result_dict = _to_dict(result)
    assert set(result_dict.keys()) == {'a', 'b', 'c'}
    for key, entry in result_dict.items():
        raw = files[key]
        expected_bytes = raw if isinstance(raw, bytes) else raw[1]
        assert base64.b64decode(entry['data']) == expected_bytes


def test_encode_files_base64_is_ascii_string():
    result = Request._encode_files({'f': b'\x00\x01\x02\xff'})
    entry = _to_dict(result)['f']
    assert isinstance(entry['data'], str)
    entry['data'].encode('ascii')


def test_encode_files_invalid_tuple_length_raises():
    with pytest.raises(ValueError, match='2 or 3 elements'):
        Request._encode_files({'bad': ('name', b'data', 'type', 'extra')})


def test_encode_files_invalid_value_type_raises():
    with pytest.raises(ValueError, match='expected bytes or tuple'):
        Request._encode_files({'bad': 'string-not-bytes'})


def test_encode_files_returns_list_of_pairs():
    result = Request._encode_files({'a': b'x', 'b': b'y'})
    assert isinstance(result, list)
    for item in result:
        assert isinstance(item, list)
        assert len(item) == 2


def test_encode_files_preserves_dunder_proto_field_name():
    result = Request._encode_files({'__proto__': b'payload'})
    assert len(result) == 1
    assert result[0][0] == '__proto__'
    assert base64.b64decode(result[0][1]['data']) == b'payload'


def test_encode_files_preserves_integer_like_field_names_order():
    files = [('2', b'two'), ('1', b'one'), ('10', b'ten')]
    result = Request._encode_files(files)
    names = [name for name, _ in result]
    assert names == ['2', '1', '10']


def test_encode_files_list_input_allows_repeated_field_names():
    files = [
        ('doc', ('a.txt', b'aaa')),
        ('doc', ('b.txt', b'bbb')),
    ]
    result = Request._encode_files(files)
    assert len(result) == 2
    assert result[0][0] == 'doc'
    assert result[1][0] == 'doc'
    assert result[0][1]['filename'] == 'a.txt'
    assert result[1][1]['filename'] == 'b.txt'


def test_encode_files_empty_dict_returns_empty_list():
    result = Request._encode_files({})
    assert result == []


def test_encode_files_empty_list_returns_empty_list():
    result = Request._encode_files([])
    assert result == []


def test_encode_files_binary_integrity_round_trip():
    """All 256 byte values survive the base64 round-trip."""
    data = bytes(range(256))
    result = Request._encode_files({'bin': data})
    decoded = base64.b64decode(result[0][1]['data'])
    assert decoded == data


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


# ---------------------------------------------------------------------------
# Exception type preservation (Fix 2: _build_request_options outside try/except)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_serializable_json_raises_type_error_not_http_error():
    """json.dumps of a non-serializable object must propagate as TypeError."""
    req = Request(tab=None)
    with pytest.raises(TypeError):
        await req.request('POST', 'http://example.com', json={'bad': object()})


@pytest.mark.asyncio
async def test_non_serializable_json_via_post_raises_type_error():
    """json.dumps via post() convenience must also propagate as TypeError."""
    req = Request(tab=None)
    with pytest.raises(TypeError):
        await req.post('http://example.com', json={'bad': object()})


# ---------------------------------------------------------------------------
# _build_form_fields
# ---------------------------------------------------------------------------


def test_build_form_fields_from_dict():
    result = Request._build_form_fields({'a': '1', 'b': '2'})
    assert ('a', '1') in result
    assert ('b', '2') in result


def test_build_form_fields_repeats_list_values():
    result = Request._build_form_fields({'tag': ['x', 'y']})
    assert result == [('tag', 'x'), ('tag', 'y')]


def test_build_form_fields_none_returns_empty():
    assert Request._build_form_fields(None) == []


def test_build_form_fields_decodes_bytes_like_urlencode():
    assert Request._build_form_fields({'raw': b'ab'}) == [('raw', 'ab')]


# ---------------------------------------------------------------------------
# Review fixes: bytes-like content, None filename, type validation, empty files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('content', [bytearray(b'xyz'), memoryview(b'xyz')])
def test_encode_files_accepts_bytes_like(content):
    entry = Request._encode_files({'f': content})[0][1]
    assert base64.b64decode(entry['data']) == b'xyz'
    entry = Request._encode_files({'f': ('a.txt', content)})[0][1]
    assert base64.b64decode(entry['data']) == b'xyz'


def test_encode_files_none_filename_sends_blob():
    entry = Request._encode_files({'f': (None, b'abc')})[0][1]
    assert entry['filename'] is None
    assert entry['type'] == 'application/octet-stream'


def test_encode_files_non_str_filename_raises_type_error():
    with pytest.raises(TypeError, match='must be str or None'):
        Request._encode_files({'f': (123, b'abc')})


def test_encode_files_str_content_raises_type_error():
    with pytest.raises(TypeError, match='must be bytes-like'):
        Request._encode_files({'f': ('a.txt', 'not bytes')})


@pytest.mark.asyncio
async def test_bad_files_raise_value_error_not_http_error():
    req = Request(tab=None)
    with pytest.raises(ValueError, match='2 or 3 elements'):
        await req.post('http://example.com', files={'f': ('a', b'x', 't', 'extra')})


@pytest.mark.asyncio
async def test_empty_files_with_json_is_not_rejected():
    """files={} means no upload, so it must not trip the json/files guard."""
    req = Request(tab=None)
    with pytest.raises(Exception) as exc_info:
        await req.post('http://example.com', json={'a': 1}, files={})
    assert not isinstance(exc_info.value, ValueError)
