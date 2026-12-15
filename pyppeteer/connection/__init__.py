import asyncio
import json
import logging
import sys
from typing import Any, Awaitable, Dict, Optional

import websockets
from pyee.asyncio import AsyncIOEventEmitter

from pyppeteer.errors import NetworkError, TimeoutError
from pyppeteer.events import Events
from pyppeteer.websocket_transport import WebsocketTransport

if sys.version_info < (3, 8):
    from typing_extensions import TypedDict
else:
    from typing import TypedDict

logger = logging.getLogger(__name__)
# Deliberately no setLevel() here: choosing a level is the application's job, not a
# library's. Forcing DEBUG also made every CDP message build a LogRecord (~4us each,
# 32x the cost of being filtered at the level check) and meant that any app attaching
# a root DEBUG handler would repr() multi-megabyte screenshot payloads.
logger_connection = logging.getLogger(__name__ + '.Connection')

# Milliseconds the browser gets to answer one protocol call
DEFAULT_PROTOCOL_TIMEOUT = 120_000


class TargetInfo(TypedDict, total=False):
    type: str


class MessageParams(TypedDict, total=False):
    targetInfo: TargetInfo
    sessionId: str


class MessageError(TypedDict, total=False):
    message: str
    data: Any


class Message(TypedDict, total=False):
    method: str
    id: int
    params: MessageParams
    error: MessageError
    result: Any


class Connection(AsyncIOEventEmitter):
    """Connection management class."""

    def __init__(
        self,
        url: str,
        transport: WebsocketTransport,
        delay: float = 0,
        loop: asyncio.AbstractEventLoop = None,
        protocolTimeout: Optional[float] = DEFAULT_PROTOCOL_TIMEOUT,
    ) -> None:
        """Make connection.

        :arg str url: WebSocket url to connect devtool.
        :arg int delay: delay to wait before processing received messages.
        :arg protocolTimeout: milliseconds the browser has to answer one protocol call, after which
            the call raises :class:`pyppeteer.errors.TimeoutError`. ``0`` or ``None`` waits forever.
        """
        super().__init__()
        self._url = url
        self._lastId = 0
        self._callbacks: Dict[int, asyncio.Future] = {}
        self._delay = delay / 1000
        self._protocolTimeout = (protocolTimeout or 0) / 1000
        self._protocolTimeoutHandle: Optional[asyncio.TimerHandle] = None
        self._protocolTimeoutAt = 0.0

        self._transport = transport

        self.loop = loop or asyncio.get_event_loop()
        self._sessions: Dict[str, CDPSession] = {}
        self._connected = False
        self._closed = False
        self.loop.create_task(self._recv_loop())

    @staticmethod
    def fromSession(session: 'CDPSession') -> 'Connection':
        return session._connection

    def session(self, sessionId) -> 'CDPSession':
        return self._sessions.get(sessionId)

    @property
    def url(self) -> str:
        """Get connected WebSocket url."""
        return self._url

    async def _recv_loop(self) -> None:
        """Process incoming WebSocket messages in an event-driven way."""
        # Flag to track if we initiated a clean shutdown
        clean_shutdown = False
        
        try:
            self._connected = True
            self.connection = self._transport
            
            # Set up callbacks
            self.connection.onclose = self._onClose
            
            # Process messages directly from the WebSocket until connection is closed
            # We let the websocket's own event mechanism drive message processing
            # instead of polling in a tight loop
            while self._connected:
                try:
                    # This is a blocking call that waits for the next message
                    # Only returns when a message is received or connection closes
                    message = await self.connection.ws.recv()
                    
                    # Process message if we got actual data and are still connected
                    if message and self._connected:
                        await self._onMessage(message)
                        
                except (websockets.ConnectionClosed, ConnectionResetError) as excpt:
                    # Closing it ourselves (we sent the normal 1000 close) is not worth a warning,
                    # the browser going away is.
                    sent = getattr(excpt, 'sent', None)
                    we_closed = self._closed or isinstance(excpt, websockets.ConnectionClosedOK) or (
                        sent is not None and sent.code == 1000
                    )
                    logger.log(
                        logging.DEBUG if we_closed else logging.WARNING, f'Transport connection closed: {excpt}'
                    )
                    self._connected = False
                    break
                except AttributeError as excpt:
                    # Handle case where ws attribute might be None after disposal
                    if "'NoneType' object has no attribute 'recv'" in str(excpt):
                        logger.warning("Connection already closed (websocket is None)")
                        self._connected = False
                        break
                    else:
                        # Re-raise other attribute errors
                        raise
        
        except asyncio.CancelledError:
            # Handle task cancellation gracefully
            logger.debug("Connection receive loop cancelled")
            clean_shutdown = True
            self._connected = False
            raise
            
        except Exception as excpt:
            if self.loop.is_closed():
                # The application closed its event loop with the connection still open: there is
                # nothing left to run a clean-up on, and nothing to report
                self._connected = False
                return
            # Handle unexpected errors
            logger.error(f"Error in connection receive loop: {excpt}")
            if self._connected and not self._closed:
                self._connected = False
                await self.dispose(reason=str(excpt))
            # Don't re-raise the exception to avoid unhandled exceptions
            # in background tasks - just exit the loop by returning
            return
            
        finally:
            # Only run disposal if we didn't already start it and it wasn't
            # a clean shutdown via cancellation
            if not clean_shutdown and self._connected and not self._closed:
                self._connected = False
                await self.dispose(reason="Connection closed")

    async def _async_send(self, msg: Message) -> None:
        # Set a reasonable timeout for waiting for connection
        max_retries = 50  # 0.5 seconds max wait
        retries = 0
        
        while not self._connected and retries < max_retries:
            await asyncio.sleep(0.01)  # Use a short but non-zero sleep
            retries += 1
            
        # If not connected after maximum wait, fail rather than continuing
        if not self._connected:
            logger.error('Failed to send message: connection not established')
            self._failCall(msg, ConnectionError('Connection not established'))
            return

        try:
            remove_none_items_inplace(msg)
            msg_to_send = json.dumps(msg)
        except Exception as e:
            # Parameters that cannot be sent: only this call fails, the connection is fine
            self._failCall(msg, e)
            return

        try:
            await self.connection.send(msg_to_send)
            logger_connection.debug('SEND ▶ %s', msg_to_send)
        except Exception as e:
            # Any failure to write means the connection is gone. Only websockets' own "closed"
            # errors were handled, so the transport's ConnectionError was lost in this task and
            # the caller waited forever for an answer to a message that was never sent.
            logger.error(f'Connection unexpectedly closed during send: {e}')
            # Mark as disconnected immediately to stop other operations
            self._connected = False
            self._failCall(msg, ConnectionError(f'Connection closed during send: {e}'))
            # Only dispose if not already disposing
            if not self._closed:
                await self.dispose(reason=f"Connection closed during send: {e}")

    def _failCall(self, msg: Message, error: Exception) -> None:
        """Fail the caller of a message that could not be sent, a session's calls are kept by the session."""
        callbacks = self._callbacks
        sessionId = msg.get('sessionId')  # type: ignore
        if sessionId:
            session = self._sessions.get(sessionId)
            if session is None:
                return
            callbacks = session._callbacks
        callback = callbacks.pop(msg['id'], None)
        if callback and not callback.done():
            callback.set_exception(error)

    def send(self, method: str, params: dict = None) -> Awaitable:
        """Send message via the connection."""
        # Detect connection availability from the second transmission
        if self._lastId and not self._connected:
            raise ConnectionError('Connection is closed')
        id_ = self._rawSend({'method': method, 'params': params or {}})
        callback = self.loop.create_future()
        callback.error: Exception = NetworkError()  # type: ignore
        callback.method: str = method  # type: ignore
        self._callbacks[id_] = callback
        self._expectAnswer(callback)
        return callback

    def _expectAnswer(self, callback: asyncio.Future) -> None:
        """Give a call its deadline. One timer serves every pending call of the connection and its sessions."""
        if not self._protocolTimeout:
            return
        callback.deadline = self.loop.time() + self._protocolTimeout  # type: ignore
        if self._protocolTimeoutHandle is None:
            self._protocolTimeoutAt = callback.deadline  # type: ignore
            self._protocolTimeoutHandle = self.loop.call_at(self._protocolTimeoutAt, self._failOverdueCalls)

    def _failOverdueCalls(self) -> None:
        self._protocolTimeoutHandle = None
        now = self.loop.time()
        earliest = None
        for callbacks in [self._callbacks] + [session._callbacks for session in self._sessions.values()]:
            for id_, callback in list(callbacks.items()):
                deadline = getattr(callback, 'deadline', None)
                if callback.done():
                    # Cancelled by its caller (asyncio.wait_for) and never answered
                    del callbacks[id_]
                elif deadline is None:
                    continue
                elif deadline <= now:
                    del callbacks[id_]
                    callback.set_exception(
                        TimeoutError(
                            f'Protocol error ({callback.method}): no answer from the browser within '  # type: ignore
                            f'{self._protocolTimeout * 1000:.0f}ms (protocolTimeout).'
                        )
                    )
                elif earliest is None or deadline < earliest:
                    earliest = deadline
        if earliest is not None and not self._closed:
            self._protocolTimeoutAt = earliest
            self._protocolTimeoutHandle = self.loop.call_at(earliest, self._failOverdueCalls)

    def _rawSend(self, message: Message) -> int:
        self._lastId += 1
        id_ = self._lastId
        message['id'] = id_
        self.loop.create_task(self._async_send(message))
        return id_

    async def _onMessage(self, msg: str) -> None:
        """Process a received message and dispatch it to the appropriate handler."""
        # Check connection state before processing
        if not self._connected or self._closed:
            logger_connection.debug(f'Ignoring message received after connection closed: {msg[:100]}...')
            return

        try:
            loaded_msg: Message = json.loads(msg)
        except Exception as e:
            # Not a protocol message at all: the stream itself cannot be trusted any more
            logger.error(f"Undecodable message from the browser, closing the connection: {e}")
            self.loop.create_task(self.dispose(reason=f"Error processing message: {e}"))
            return

        try:
            if self._delay:
                await asyncio.sleep(self._delay)
            logger_connection.debug('◀ RECV %s', loaded_msg)
    
            # Handle Target attach/detach methods
            if loaded_msg.get('method') == 'Target.attachedToTarget':
                sessionId = loaded_msg['params']['sessionId']
                self._sessions[sessionId] = CDPSession(
                    connection=self,
                    targetType=loaded_msg['params']['targetInfo']['type'],
                    sessionId=sessionId,
                    loop=self.loop,
                )
            elif loaded_msg.get('method') == 'Target.detachedFromTarget':
                session = self._sessions.get(loaded_msg['params']['sessionId'])
                if session:
                    session._onClosed()
                    del self._sessions[loaded_msg['params']['sessionId']]
    
            if loaded_msg.get('sessionId'):
                session = self._sessions.get(loaded_msg['sessionId'])
                if session:
                    session._onMessage(loaded_msg)
            elif loaded_msg.get('id'):
                # Callbacks could be all rejected if someone has called `.dispose()`
                callback = self._callbacks.pop(loaded_msg['id'], None)
                # Not there: it timed out. Done: its caller gave up on it (asyncio.wait_for cancels
                # the future). Either way the answer is dropped, setting a finished future raises
                # and took the whole connection down.
                if callback and not callback.done():
                    if loaded_msg.get('error'):
                        callback.set_exception(createProtocolError(callback.error, callback.method, loaded_msg))
                    else:
                        callback.set_result(loaded_msg.get('result'))
            else:
                self.emit(loaded_msg['method'], loaded_msg['params'])
        except Exception:
            # One event that a handler could not deal with. The connection is healthy and every
            # other tab shares it: this used to dispose it, so a single unexpected field in a
            # single event lost every open page. The event is dropped and reported instead.
            logger.exception(
                'Error handling %s from the browser, the event is dropped', loaded_msg.get('method') or 'a reply'
            )

    async def _onClose(self) -> None:
        # Use atomic state change to prevent race conditions
        if self._closed:
            return
            
        # Mark as closed immediately to prevent duplicate cleanups
        self._closed = True
        self._connected = False
        if self._protocolTimeoutHandle is not None:
            self._protocolTimeoutHandle.cancel()
            self._protocolTimeoutHandle = None
        
        # Clear event handlers first to prevent callbacks during cleanup
        if hasattr(self, '_transport') and self._transport:
            self._transport.onmessage = None
            self._transport.onclose = None

        # Handle any pending callbacks
        callbacks_to_complete = list(self._callbacks.values())
        self._callbacks.clear()
        for cb in callbacks_to_complete:
            if not cb.done():
                try:
                    cb.set_exception(
                        rewriteError(
                            cb.error,  # type: ignore
                            f'Protocol error {cb.method}: Target closed.',  # type: ignore
                        )
                    )
                except Exception:
                    # Ignore any issues with callback resolution
                    pass

        # Close all sessions
        sessions_to_close = list(self._sessions.values())
        self._sessions.clear()
        for session in sessions_to_close:
            try:
                session._onClosed()
            except Exception as e:
                logger.warning(f"Error closing session: {e}")

        # Close the connection
        if hasattr(self, 'connection') and self.connection:
            try:
                await self.connection.close()
            except Exception as e:
                logger.warning(f"Error closing connection: {e}")
                
        # Emit disconnection event
        try:
            self.emit(Events.Connection.Disconnected)
        except Exception as e:
            logger.warning(f"Error emitting disconnect event: {e}")

    async def dispose(self, code: int = 1000, reason: str = None) -> None:
        """Close all connection."""
        # Use atomic state changes to prevent race conditions
        if self._closed:
            # Already disposed, don't duplicate cleanup
            return
            
        # Mark as disconnected first
        self._connected = False
        
        try:
            # Close sessions and callbacks
            await self._onClose()
        except Exception as e:
            # Prevent any exception from stopping full cleanup
            logger.error(f"Error during connection cleanup: {e}")
            
        try:
            # Ensure transport is closed
            if hasattr(self, '_transport'):
                await self._transport.close(code=code, reason=str(reason))
        except Exception as e:
            # Log but don't propagate to allow clean shutdown
            logger.error(f"Error closing transport: {e}")

    async def createSession(self, targetInfo: Dict) -> 'CDPSession':
        """Create new session."""
        resp = await self.send('Target.attachToTarget', {'targetId': targetInfo['targetId'], 'flatten': True})
        sessionId = resp.get('sessionId')
        return self._sessions[sessionId]


def createProtocolError(error: Exception, method: str, obj: Dict) -> Exception:
    message = f'Protocol error ({method}): {obj["error"]["message"]}'
    if 'data' in obj['error']:
        message += f' {obj["error"]["data"]}'
    return rewriteError(error, message)


def rewriteError(error: Exception, message: str) -> Exception:
    error.args = (message,)
    return error


def remove_none_items_inplace(o: Dict[str, Any]) -> None:
    """
    Removes items that have a value of None. There are instances in puppeteer where a object (dict) is sent which has
    undefined values, which are then omitted from the resulting json. This function emulates such behaviour, removing
    all k:v pairs where v = None
    :param o:
    :return Dict[str, Any]: dict without any None values
    """
    none_keys = []
    for key, value in o.items():
        if isinstance(value, dict):
            remove_none_items_inplace(value)
        if value is None:
            none_keys.append(key)
    for key in none_keys:
        del o[key]


from pyppeteer.connection.cdpsession import CDPSession  # isort:skip
