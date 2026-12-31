"""The same Fetch.requestPaused payload describes requests, responses and redirects."""

from typing_extensions import get_type_hints

from pydoll.protocol.fetch.events import RequestPausedEventParams
from pydoll.protocol.fetch.types import HeaderEntry


def test_request_paused_only_requires_fields_sent_at_both_stages():
    assert RequestPausedEventParams.__required_keys__ == {
        'requestId', 'request', 'frameId', 'resourceType'
    }
    assert RequestPausedEventParams.__optional_keys__ == {
        'responseErrorReason',
        'responseStatusCode',
        'responseStatusText',
        'responseHeaders',
        'networkId',
        'redirectedRequestId',
    }


def test_request_paused_preserves_repeated_headers_and_request_ids():
    hints = get_type_hints(RequestPausedEventParams)
    assert hints['responseHeaders'] == list[HeaderEntry]
    assert hints['networkId'] is str
    assert hints['redirectedRequestId'] is str
