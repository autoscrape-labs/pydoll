"""Keep CDP listener types consistent across the public API and dispatcher."""

from __future__ import annotations

from typing import TYPE_CHECKING, get_type_hints

from pydoll import Chrome, Edge, NetworkEvent, Tab
from pydoll.connection.connection_handler import ConnectionHandler
from pydoll.connection.managers import EventsManager
from pydoll.protocol.base import CDPCallback
from pydoll.protocol.network.events import ResponseReceivedEvent


def test_registration_accepts_the_same_callback_at_every_level() -> None:
    for register in (
        Tab.on, Chrome.on, Edge.on, ConnectionHandler.register_callback,
        EventsManager.register_callback,
    ):
        hints = get_type_hints(register)
        assert hints['callback'] == CDPCallback
        assert hints['return'] is int


if TYPE_CHECKING:
    from typing_extensions import assert_type

    from pydoll.sync import Tab as SyncTab

    def record(event: ResponseReceivedEvent) -> None: ...

    async def record_async(event: ResponseReceivedEvent) -> None: ...

    def raw(event: dict[str, object]) -> None: ...

    async def register(tab: Tab, sync_tab: SyncTab, connection: ConnectionHandler) -> None:
        event = NetworkEvent.RESPONSE_RECEIVED
        assert_type(await tab.on(event, record), int)
        assert_type(await tab.on(event_name=event, callback=record_async), int)
        assert_type(sync_tab.on(event, record), int)
        assert_type(await tab.on('Custom.event', raw), int)
        assert_type(await connection.register_callback(event, record), int)
        assert_type(EventsManager().register_callback(event, raw), int)
