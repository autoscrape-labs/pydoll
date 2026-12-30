from typing import Any, Callable, Generic, TypeAlias, TypeVar

# TODO: typeddict comes from typing_extensions
from typing_extensions import NotRequired, TypedDict

T_CommandParams = TypeVar('T_CommandParams')
T_CommandResponse = TypeVar('T_CommandResponse')
T_EventParams = TypeVar('T_EventParams')


class EmptyParams(TypedDict):
    """Empty parameters for commands."""

    pass


class EmptyResponse(TypedDict):
    """Empty response for commands."""

    pass


class Command(TypedDict, Generic[T_CommandParams, T_CommandResponse]):
    """Base structure for all commands.

    Attributes:
        method: The command method name
        params: Optional dictionary of parameters for the command
        sessionId: Optional target session identifier (flattened sessions)
    """

    id: NotRequired[int]
    method: str
    params: NotRequired[T_CommandParams]
    sessionId: NotRequired[str]


class ResponseError(TypedDict):
    """Error payload the browser sends in place of a result.

    Attributes:
        code: JSON-RPC style error code (-32000 for domain errors, -32601 unknown method...)
        message: Human readable reason
        data: Optional extra detail attached by the browser
    """

    code: int
    message: str
    data: NotRequired[str]


class Response(TypedDict, Generic[T_CommandResponse]):
    """Base structure for all responses.

    Exactly one of ``result`` or ``error`` is present for a given command id.

    Attributes:
        id: The ID that matches the command ID
        result: The result data for the command
        error: Error payload when the browser rejected the command
        sessionId: Optional target session identifier (flattened sessions)
    """

    id: int
    result: T_CommandResponse
    error: NotRequired[ResponseError]
    sessionId: NotRequired[str]


class CDPEvent(TypedDict, Generic[T_EventParams]):
    """Base structure for all events."""

    method: str
    params: NotRequired[T_EventParams]
    sessionId: NotRequired[str]


# Some listeners use typed CDP events. Others work directly with the raw JSON
# dictionary. A callable only has to accept one of those representations.
CDPCallback: TypeAlias = Callable[[CDPEvent[Any]], Any] | Callable[[dict[str, Any]], Any]
