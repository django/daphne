"""
WebSocket backend built on wsproto, selected with ``--websocket-backend wsproto``.

It exposes the same interface to ``Server`` and ``WebRequest`` as the Autobahn
backend in ``ws_protocol``.
"""

import logging
import time
import traceback
from urllib.parse import unquote

from twisted.internet import defer, protocol, reactor
from wsproto import ConnectionType, WSConnection
from wsproto.connection import ConnectionState
from wsproto.events import (
    AcceptConnection,
    BytesMessage,
    CloseConnection,
    Ping,
    Pong,
    RejectConnection,
    Request,
    TextMessage,
)
from wsproto.utilities import RemoteProtocolError

from .utils import parse_x_forwarded_for

logger = logging.getLogger(__name__)

# How long we wait for the client to answer our close frame.
CLOSE_HANDSHAKE_TIMEOUT = 1

NORMAL_CLOSURE = 1000
NO_STATUS_RECEIVED = 1005
ABNORMAL_CLOSURE = 1006
MESSAGE_TOO_BIG = 1009
INTERNAL_ERROR = 1011


class WsprotoProtocol(protocol.Protocol):
    """
    Protocol which supports WebSockets and forwards incoming messages to
    the websocket channels.

    The HTTP upgrade response is only sent once the application has accepted
    or rejected the connection.
    """

    application_type = "websocket"

    # If we should send no more messages (e.g. we error-closed the socket)
    muted = False

    # Set by WebRequest before the upgrade request is handed to us
    _raw_query_string = b""
    _raw_headers = ()

    def __init__(self, factory):
        self.factory = factory
        self.server = factory.server_class
        self.wsconn = WSConnection(ConnectionType.SERVER)
        self.request = None
        self.application_queue = None
        self.client_addr = None
        self.server_addr = None
        self.path = None
        self.socket_opened = time.time()
        self.last_ping = time.time()
        # Set once the upgrade request has been accepted or rejected
        self.handshake_done = False
        self.connection_lost = False
        # Close code reported to the application on disconnect
        self.close_code = ABNORMAL_CLOSURE
        self._message = []
        self._message_size = 0
        self._frame_size = 0
        self._close_timer = None
        self._pong_timer = None

    ### Twisted event handling

    def dataReceived(self, data):
        # Ignore anything sent after we decided to drop the connection
        if self.transport.disconnecting:
            return
        if self.request is None:
            self._receive_upgrade_request(data)
        elif not self.handshake_done:
            # The client may not send anything before it gets our response
            self.transport.abortConnection()
        elif self.wsconn.state in (ConnectionState.OPEN, ConnectionState.LOCAL_CLOSING):
            self._cancel_timer("_pong_timer")
            self.wsconn.receive_data(data)
            for event in self.wsconn.events():
                if not self._handle_event(event):
                    break

    def connectionLost(self, reason):
        """
        Called when Twisted closes the socket.
        """
        self._cancel_timer("_close_timer")
        self._cancel_timer("_pong_timer")
        # We never registered if the upgrade request was invalid
        if self.request is None:
            return
        self.handshake_done = True
        self.connection_lost = True
        self.server.protocol_disconnected(self)
        logger.debug("WebSocket closed for %s", self.client_addr)
        if not self.muted and self.application_queue is not None:
            self.application_queue.put_nowait(
                {"type": "websocket.disconnect", "code": self.close_code}
            )
        self._log_action("disconnected")

    ### Handshake

    def _receive_upgrade_request(self, data):
        try:
            self.wsconn.receive_data(data)
        except RemoteProtocolError as e:
            logger.debug("Invalid WebSocket handshake: %s", e)
            self.transport.write(self.wsconn.send(e.event_hint))
            self.transport.loseConnection()
            return
        for event in self.wsconn.events():
            if isinstance(event, Request):
                self._create_application(event)

    def _create_application(self, request):
        self.request = request
        self.server.protocol_connected(self)
        try:
            # Sanitize headers, potentially extracting root path
            clean_headers = []
            root_path = self.server.root_path
            for name, values in self._raw_headers:
                name = name.lower()
                # Prevent CVE-2015-0219
                if b"_" in name:
                    continue
                for value in values:
                    if name == b"daphne-root-path":
                        root_path = unquote(value.decode("ascii"))
                    else:
                        clean_headers.append((name, value))
            # Get client address if possible
            peer = self.transport.getPeer()
            host = self.transport.getHost()
            if hasattr(peer, "host") and hasattr(peer, "port"):
                self.client_addr = [str(peer.host), peer.port]
                self.server_addr = [str(host.host), host.port]
            if self.server.proxy_forwarded_address_header:
                self.client_addr, _ = parse_x_forwarded_for(
                    dict(clean_headers),
                    self.server.proxy_forwarded_address_header,
                    self.server.proxy_forwarded_port_header,
                    self.server.proxy_forwarded_proto_header,
                    self.client_addr,
                )
            self.path = request.target.partition("?")[0].encode("ascii")
            # Make new application instance with scope
            application = defer.maybeDeferred(
                self.server.create_application,
                self,
                {
                    "type": "websocket",
                    "path": unquote(self.path.decode("ascii")),
                    "raw_path": self.path,
                    "root_path": root_path,
                    "headers": clean_headers,
                    "query_string": self._raw_query_string,
                    "client": self.client_addr,
                    "server": self.server_addr,
                    "subprotocols": list(request.subprotocols),
                },
            )
            application.addCallback(self._application_create_worked)
            application.addErrback(logger.error)
        except Exception:
            logger.error(traceback.format_exc())
            self._reject(500)

    def _application_create_worked(self, application_queue):
        # Store the application's queue
        self.application_queue = application_queue
        # Send over the connect message
        self.application_queue.put_nowait({"type": "websocket.connect"})
        self._log_action("connecting")

    def _accept(self, subprotocol=None):
        headers = []
        if self.server.server_name:
            headers.append((b"Server", self.server.server_name.encode("latin1")))
        self.transport.write(
            self.wsconn.send(
                AcceptConnection(subprotocol=subprotocol, extra_headers=headers)
            )
        )
        self.handshake_done = True
        self.last_ping = time.time()
        logger.debug("WebSocket %s accepted by application", self.client_addr)
        self._log_action("connected")

    def _reject(self, status_code):
        self.handshake_done = True
        self.transport.write(
            self.wsconn.send(RejectConnection(status_code=status_code))
        )
        self.transport.loseConnection()

    ### Incoming frames

    def _handle_event(self, event):
        """
        Handles a single wsproto event. Returns False once no further events
        should be processed.
        """
        if isinstance(event, (TextMessage, BytesMessage)):
            return self._handle_message(event)
        if isinstance(event, Ping):
            if self.wsconn.state == ConnectionState.OPEN:
                self.transport.write(self.wsconn.send(event.response()))
        elif isinstance(event, Pong):
            pass
        elif isinstance(event, CloseConnection):
            self._handle_close(event)
            return False
        return True

    def _handle_message(self, event):
        data = event.data
        size = len(data.encode("utf8") if isinstance(data, str) else data)
        self._frame_size += size
        self._message_size += size
        max_frame_size = self.server.websocket_max_frame_size
        max_message_size = self.server.websocket_max_message_size
        if (max_frame_size and self._frame_size > max_frame_size) or (
            max_message_size and self._message_size > max_message_size
        ):
            logger.warning(
                "WebSocket message from %s exceeds the size limit", self.client_addr
            )
            self._message = []
            self._close(MESSAGE_TOO_BIG)
            self.transport.loseConnection()
            return False
        if event.frame_finished:
            self._frame_size = 0
        self._message.append(data)
        if not event.message_finished:
            return True
        joiner = "" if isinstance(event, TextMessage) else b""
        payload = joiner.join(self._message)
        self._message = []
        self._message_size = 0
        # If we're muted, do nothing.
        if self.muted:
            logger.debug("Muting incoming frame on %s", self.client_addr)
            return True
        logger.debug("WebSocket incoming frame on %s", self.client_addr)
        self.last_ping = time.time()
        key = "text" if isinstance(event, TextMessage) else "bytes"
        if key == "bytes":
            payload = bytes(payload)
        self.application_queue.put_nowait({"type": "websocket.receive", key: payload})
        return True

    def _handle_close(self, event):
        state = self.wsconn.state
        if state == ConnectionState.REMOTE_CLOSING:
            # The client started closing: echo its frame back
            self.close_code = int(event.code)
            self.transport.write(self.wsconn.send(event.response()))
        elif state == ConnectionState.CLOSED:
            # The client answered our close frame
            self.close_code = int(event.code)
        elif state == ConnectionState.OPEN:
            # wsproto could not parse what the client sent
            logger.debug(
                "WebSocket protocol error from %s: %s", self.client_addr, event.reason
            )
            self._close(event.code)
        self.transport.loseConnection()

    ### Internal event handling

    def handle_reply(self, message):
        if "type" not in message:
            raise ValueError("Message has no type defined")
        if message["type"] == "websocket.accept":
            if self.handshake_done:
                raise ValueError("Socket has already been accepted or closed")
            self._accept(message.get("subprotocol", None))
        elif message["type"] == "websocket.close":
            if not self.handshake_done:
                self._reject(403)
                self.server.protocol_disconnected(self)
                logger.debug("WebSocket %s rejected by application", self.client_addr)
                self._log_action("rejected")
            else:
                code = message.get("code", None)
                self._close(NORMAL_CLOSURE if code is None else code)
        elif message["type"] == "websocket.send":
            if not self.handshake_done:
                raise ValueError("Socket has not been accepted, so cannot send over it")
            if message.get("bytes", None) and message.get("text", None):
                raise ValueError(
                    "Got invalid WebSocket reply message on %s - contains both bytes and text keys"
                    % (message,)
                )
            if message.get("bytes", None):
                self._send(BytesMessage(data=message["bytes"]))
            if message.get("text", None):
                self._send(TextMessage(data=message["text"]))

    def handle_exception(self, exception):
        """
        Called by the server when our application tracebacks
        """
        if not self.handshake_done:
            # If the handshake is still ongoing, we need to emit a HTTP error
            # code rather than a WebSocket one.
            self._reject(500)
        else:
            self._close(INTERNAL_ERROR)

    def _send(self, event):
        if self.wsconn.state == ConnectionState.OPEN:
            logger.debug("Sent WebSocket packet to client for %s", self.client_addr)
            self.transport.write(self.wsconn.send(event))

    def _close(self, code):
        """
        Starts the closing handshake, if the connection is open.
        """
        if self.wsconn.state != ConnectionState.OPEN:
            return
        self.transport.write(self.wsconn.send(CloseConnection(code=code)))
        self._close_timer = reactor.callLater(
            CLOSE_HANDSHAKE_TIMEOUT, self.transport.abortConnection
        )

    ### Utils

    def duration(self):
        """
        Returns the time since the socket was opened
        """
        return time.time() - self.socket_opened

    def check_timeouts(self):
        """
        Called periodically to see if we should timeout something
        """
        # Closed connections stay listed until their application exits
        if self.connection_lost:
            return
        timeout = self.server.websocket_timeout
        if not self.handshake_done:
            # If we're still connecting, deny the connection
            connect_timeout = self.server.websocket_connect_timeout
            expired = 0 <= timeout < self.duration()
            if expired or 0 <= connect_timeout < self.duration():
                self.handle_reply({"type": "websocket.close"})
            return
        if 0 <= timeout < self.duration():
            self._close(NORMAL_CLOSURE)
        if (
            self.wsconn.state == ConnectionState.OPEN
            and time.time() - self.last_ping > self.server.ping_interval
        ):
            self.transport.write(self.wsconn.send(Ping()))
            self.last_ping = time.time()
            if self.server.ping_timeout and self._pong_timer is None:
                self._pong_timer = reactor.callLater(
                    self.server.ping_timeout, self.transport.abortConnection
                )

    def _cancel_timer(self, name):
        timer = getattr(self, name)
        if timer is not None and timer.active():
            timer.cancel()
        setattr(self, name, None)

    def _log_action(self, action):
        self.server.log_action(
            "websocket",
            action,
            {
                "path": self.path.decode("ascii") if self.path else None,
                "client": (
                    "%s:%s" % tuple(self.client_addr) if self.client_addr else None
                ),
            },
        )

    def __repr__(self):
        return f"<WsprotoProtocol client={self.client_addr!r} path={self.path!r}>"


class WsprotoFactory:
    """
    Builds WsprotoProtocol instances, giving them access to the server.
    """

    def __init__(self, server_class):
        self.server_class = server_class

    def buildProtocol(self, addr):
        return WsprotoProtocol(self)
