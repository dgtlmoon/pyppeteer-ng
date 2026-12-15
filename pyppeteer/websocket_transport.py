import asyncio
import logging
from typing import Any, AsyncIterable, Callable, Iterable, Optional, Union

from websockets import Data
from websockets.asyncio.client import ClientConnection, connect

logger = logging.getLogger(__name__)


class WebsocketTransport:
    def __init__(self, ws: ClientConnection, loop: asyncio.AbstractEventLoop = None):
        self.onmessage: Optional[Callable[[str], Any]] = None
        self.onclose: Optional[Callable[[], Any]] = None
        self.ws = ws
        # Use get_running_loop() if available, otherwise try get_event_loop()
        try:
            self.loop = loop or asyncio.get_running_loop()
        except RuntimeError:
            # No running loop, create a new one (for backwards compatibility)
            self.loop = loop or asyncio.get_event_loop()
        self._closed = False

        # Track socket state
        self._socket_open = True

        # Setup socket state monitoring: one waiter that finishes when the connection is gone,
        # however that happened. Its outcome is of no interest, only that it ended.
        self._closed_waiter = asyncio.ensure_future(self.ws.wait_closed())
        self._closed_waiter.add_done_callback(self._handle_connection_lost)

    @classmethod
    async def create(cls, uri: str, loop: asyncio.AbstractEventLoop = None) -> 'WebsocketTransport':
        connection = await connect(
            uri=uri,
            # chrome doesn't respond to pings
            # todo: remove note after websockets release
            # waiting on websockets to release new version where ping_interval is typed correctly
            ping_interval=None,
            max_size=256 * 1024 * 1024,  # 256Mb
            close_timeout=5,
            # todo check if speed is affected
            # note: seems to work w/ compression
            compression=None,
            # The endpoint is the browser's own, usually on this machine: never by way of a proxy
            # taken from the environment, which websockets does by default since version 15
            proxy=None,
        )
        return cls(connection, loop)

    def _handle_connection_lost(self, future):
        """Called when the underlying websocket connection is lost."""
        if not future.cancelled():
            future.exception()  # retrieved, so it is never reported as lost
        self._socket_open = False
        if not self._closed and self.onclose:
            # Schedule onclose callback
            if self.loop and self.loop.is_running():
                self.loop.create_task(self._trigger_onclose())
    
    async def _trigger_onclose(self):
        """Trigger onclose callback safely."""
        try:
            if self.onclose:
                await self.onclose()
        except Exception as e:
            logger.error(f"Error in onclose callback: {e}")
        finally:
            self._closed = True

    async def send(self, message: Union[Data, Iterable[Data], AsyncIterable[Data]]) -> None:
        """Send a message over the websocket."""
        if not self._socket_open:
            raise ConnectionError("Cannot send: connection is closed")
        
        try:
            await self.ws.send(message)
        except Exception as e:
            # Mark socket as closed on any error
            self._socket_open = False
            raise

    async def close(self, code: int = 1000, reason: str = '') -> None:
        """Close the websocket connection."""
        if self._closed:
            return
            
        self._closed = True
        logger.debug(f'Disposing connection: code={code} reason={reason}')
        
        try:
            # Only try to close if socket appears to be open
            if self._socket_open:
                await self.ws.close(code=code, reason=reason)
        except Exception as e:
            logger.warning(f"Error closing websocket: {e}")
        finally:
            self._socket_open = False
            
            # Trigger onclose callback if it exists
            if self.onclose:
                try:
                    await self.onclose()
                except Exception as e:
                    logger.error(f"Error in onclose callback: {e}")

    async def recv(self) -> Data:
        """Receive data from the websocket.
        
        This is a blocking call that waits for data or a connection close.
        """
        if not self._socket_open:
            raise ConnectionError("Cannot receive: connection is closed")
            
        try:
            # Note: deliberately does NOT invoke self.onmessage. Dispatching here as well as
            # returning the data double-handled every message, and doing it via create_task
            # broke CDP ordering. Connection._recv_loop reads and dispatches inline instead.
            return await self.ws.recv()
        except Exception as e:
            # Mark socket as closed on any error
            self._socket_open = False
            raise
