"""Gizwits WebSocket client for real-time device updates."""

import asyncio
from collections.abc import Callable
import contextlib
import json
from logging import getLogger
from typing import Any

from aiohttp import ClientSession, ClientWebSocketResponse, WSMsgType

from ..const import GIZWITS_APP_ID


_LOGGER = getLogger(__name__)

# Reconnection delays (exponential backoff): 3s → 6s → 12s → 24s → 48s → 60s max
_RECONNECT_DELAYS = [3, 6, 12, 24, 48, 60]

# Heartbeat interval declared to the server at login, and how often we
# actually ping. Pinging at half the declared interval leaves room for
# scheduling delay and network latency; pinging exactly on the deadline
# meant any hiccup put the ping late and risked a server-side disconnect.
_HEARTBEAT_INTERVAL_SECONDS = 180
_HEARTBEAT_PING_SECONDS = _HEARTBEAT_INTERVAL_SECONDS // 2

# Protocol-level ping/pong, handled by aiohttp. aiohttp closes the socket if a
# pong does not arrive within half this interval, which is what detects a
# half-open connection the application heartbeat alone would not notice.
_WS_HEARTBEAT_SECONDS = 30

# How long to allow for the TCP/TLS handshake and for the login response.
_CONNECT_TIMEOUT_SECONDS = 10
_LOGIN_TIMEOUT_SECONDS = 10

# Consecutive login refusals before telling the coordinator. A single refusal
# can be a server blip; a run of them usually means the token is no longer
# accepted. Kept above one because the coordinator's response is a fresh REST
# login, and Gizwits rate-limits logins aggressively.
_LOGIN_FAILURES_BEFORE_CALLBACK = 3


def _mask(device_id: str | None) -> str:
    """Return a device ID safe to log.

    api.py masks the same field before logging device listings, on the grounds
    that people paste logs into forums without thinking. Debug logs are exactly
    what ends up in a bug report, so the masking has to be consistent across
    both modules. The last four characters are kept so lines can still be
    correlated per device.
    """
    if not device_id:
        return "unknown"
    return f"***{device_id[-4:]}"


class GizwitsWebSocketException(Exception):
    """Base exception for WebSocket operations."""


class GizwitsWebSocketAuthException(GizwitsWebSocketException):
    """The server refused the login, typically because of the token."""


class GizwitsWebSocket:
    """Gizwits WebSocket client for real-time device updates.

    Connects to Gizwits IoT platform WebSocket API to receive real-time
    device status updates via push notifications. Implements automatic
    reconnection with exponential backoff and graceful error handling.

    The WebSocket URL and port are extracted from the device bindings API
    response, allowing regional endpoint support without hardcoding.
    """

    def __init__(
        self,
        session: ClientSession,
        uid: str,
        token: str,
        ws_host: str,
        ws_port: int,
        update_callback: Callable[[str, dict[str, Any]], None],
        disconnect_callback: Callable[[], None] | None = None,
        connect_callback: Callable[[], None] | None = None,
        online_status_callback: Callable[[str, bool], None] | None = None,
        login_failed_callback: Callable[[], None] | None = None,
    ) -> None:
        """Initialize WebSocket client.

        Args:
            session: Home Assistant's shared aiohttp session, which already
                carries the SSL context, so no extra dependency is needed
            uid: User ID from Gizwits login API
            token: User token from Gizwits login API
            ws_host: WebSocket hostname (from device bindings response)
            ws_port: WebSocket port (from device bindings response)
            update_callback: Called with (device_id, attrs) on device updates
            disconnect_callback: Called on connection loss (optional)
            connect_callback: Called once the feed is live, including after
                every successful reconnect (optional)
            online_status_callback: Called with (device_id, is_online) when the
                server reports a device going on or offline (optional)
            login_failed_callback: Called after repeated login refusals, so
                the owner can obtain a fresh token (optional)
        """
        self._session = session
        self._uid = uid
        self._token = token
        self._ws_url = f"wss://{ws_host}:{ws_port}/ws/app/v1"
        self._update_callback = update_callback
        self._disconnect_callback = disconnect_callback
        self._connect_callback = connect_callback
        self._online_status_callback = online_status_callback
        self._login_failed_callback = login_failed_callback

        self._websocket: ClientWebSocketResponse | None = None
        self._heartbeat_task: asyncio.Task[Any] | None = None
        self._close_event = asyncio.Event()
        self._connected = False
        self._authenticated = False
        self._reconnect_count = 0
        self._login_failures = 0

    def update_token(self, token: str) -> None:
        """Use a new token from the next connection attempt onwards.

        The live connection is left alone: the server authenticated it at
        login, and dropping it would only cost a reconnect. If the server does
        close it because the old token expired, the reconnect logs in with
        this one.
        """
        self._token = token

    async def async_run(self) -> None:
        """Keep a WebSocket connection alive until disconnect() is called.

        This is the entry point for normal use, and is meant to be awaited as
        a long-lived background task. Each pass round the loop makes a single
        connection attempt and then listens on it until the connection drops;
        failures are retried with exponential backoff. Because retries happen
        in the loop rather than by re-entering connect(), the call stack stays
        flat no matter how long an outage lasts.
        """
        self._close_event.clear()

        while not self._close_event.is_set():
            was_connected = False

            try:
                await self.connect()
                was_connected = True
                self._reconnect_count = 0
                self._login_failures = 0
                self._notify_connected()
                await self._listen_loop()
            except GizwitsWebSocketAuthException as ex:
                _LOGGER.warning("WebSocket login refused: %s", ex)
                self._record_login_failure()
            except Exception as ex:  # pylint: disable=broad-except
                _LOGGER.warning("WebSocket connection attempt failed: %s", ex)
            finally:
                await self._teardown()

            if self._close_event.is_set():
                break

            if was_connected:
                self._notify_disconnected()

            await self._wait_before_retry()

        _LOGGER.debug("WebSocket supervisor stopped")

    async def connect(self) -> None:
        """Make a single connection attempt and authenticate.

        Establishes an SSL connection to the Gizwits WebSocket API, sends the
        login message, and starts the heartbeat task. Returns as soon as the
        connection is live - use async_run() for a connection that survives
        network drops.

        Raises:
            GizwitsWebSocketException: If authentication is refused
            Exception: Any transport error raised while connecting
        """
        if self._connected:
            _LOGGER.warning("WebSocket already connected")
            return

        _LOGGER.debug("Connecting to Gizwits WebSocket: %s", self._ws_url)

        # Home Assistant's shared session already uses its pre-built SSL
        # context, so there is no blocking certificate load here.
        async with asyncio.timeout(_CONNECT_TIMEOUT_SECONDS):
            websocket = await self._session.ws_connect(
                self._ws_url, heartbeat=_WS_HEARTBEAT_SECONDS
            )
        self._websocket = websocket

        _LOGGER.debug("WebSocket connected, sending login")

        # Send login message
        await self._send_login()

        # Wait for login response with timeout
        message = await websocket.receive(timeout=_LOGIN_TIMEOUT_SECONDS)
        if message.type is not WSMsgType.TEXT:
            raise GizwitsWebSocketException(
                f"Expected a login response, got a {message.type.name} frame"
            )

        data = json.loads(message.data)
        if data.get("cmd") != "login_res":
            raise GizwitsWebSocketException(
                f"Expected login_res, got: {data.get('cmd')}"
            )

        if not data.get("data", {}).get("success"):
            error_msg = data.get("data", {}).get("msg", "Unknown error")
            raise GizwitsWebSocketAuthException(f"Login failed: {error_msg}")

        self._authenticated = True
        self._connected = True

        _LOGGER.debug("WebSocket authenticated successfully")

        self._heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(), name="wavespa-websocket-heartbeat"
        )

    async def disconnect(self) -> None:
        """Stop the supervisor and close the connection.

        Safe to call multiple times, and safe to call while async_run() is
        waiting out a backoff delay - the wait returns immediately.
        """
        _LOGGER.debug("Disconnecting WebSocket")
        self._close_event.set()
        await self._teardown()

    async def _teardown(self) -> None:
        """Cancel the heartbeat and close the socket.

        Idempotent, so the supervisor can call it after every attempt without
        having to know how far that attempt got.
        """
        self._connected = False
        self._authenticated = False

        heartbeat_task, self._heartbeat_task = self._heartbeat_task, None
        if heartbeat_task is not None and not heartbeat_task.done():
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task

        websocket, self._websocket = self._websocket, None
        if websocket is not None:
            try:
                await websocket.close()
            except Exception as ex:  # pylint: disable=broad-except
                _LOGGER.debug("Error closing WebSocket: %s", ex)

    async def _wait_before_retry(self) -> None:
        """Wait out the backoff delay, returning early if we're shutting down.

        Implements exponential backoff:
        - Attempt 1: 3 seconds
        - Attempt 2: 6 seconds
        - Attempt 3: 12 seconds
        - Attempt 4: 24 seconds
        - Attempt 5: 48 seconds
        - Attempt 6+: 60 seconds (maximum delay)
        """
        delay = self._next_delay()

        _LOGGER.debug(
            "Reconnecting to WebSocket in %d seconds (attempt %d)",
            delay,
            self._reconnect_count,
        )

        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(delay):
                await self._close_event.wait()

    def _next_delay(self) -> int:
        """Return the delay for the next attempt, advancing the attempt count."""
        delay = _RECONNECT_DELAYS[
            min(self._reconnect_count, len(_RECONNECT_DELAYS) - 1)
        ]
        self._reconnect_count += 1
        return delay

    def _record_login_failure(self) -> None:
        """Count a login refusal, notifying the owner after a run of them."""
        self._login_failures += 1
        if self._login_failures < _LOGIN_FAILURES_BEFORE_CALLBACK:
            return

        self._login_failures = 0
        if self._login_failed_callback is None:
            return

        try:
            self._login_failed_callback()
        except Exception as ex:  # pylint: disable=broad-except
            _LOGGER.error("Error in login failed callback: %s", ex)

    def _notify_connected(self) -> None:
        """Tell the coordinator the real-time feed is live.

        Fired after every successful connection, not just the first. Without
        this, a single dropped connection would leave the coordinator stuck on
        its disconnected fallback interval for as long as the entry stayed
        loaded, because nothing else ever tells it the feed came back.
        """
        if self._connect_callback is None:
            return

        try:
            self._connect_callback()
        except Exception as ex:  # pylint: disable=broad-except
            _LOGGER.error("Error in connect callback: %s", ex)

    def _notify_disconnected(self) -> None:
        """Tell the coordinator the real-time feed has dropped."""
        if self._disconnect_callback is None:
            return

        try:
            self._disconnect_callback()
        except Exception as ex:  # pylint: disable=broad-except
            _LOGGER.error("Error in disconnect callback: %s", ex)

    async def _send_login(self) -> None:
        """Send login message to authenticate WebSocket connection.

        Uses Gizwits' login_req protocol with auto_subscribe enabled to
        automatically receive updates for all bound devices.
        """
        login_msg = {
            "cmd": "login_req",
            "data": {
                "appid": GIZWITS_APP_ID,
                "uid": self._uid,
                "token": self._token,
                "p0_type": "attrs_v4",  # Use attributes protocol
                "heartbeat_interval": _HEARTBEAT_INTERVAL_SECONDS,
                "auto_subscribe": True,  # Subscribe to all bound devices
            },
        }

        if self._websocket is not None:
            await self._websocket.send_str(json.dumps(login_msg))
            _LOGGER.debug("Login message sent")

    async def _heartbeat_loop(self) -> None:
        """Send application-level heartbeat to keep connection alive.

        Gizwits requires explicit ping/pong messages within the interval
        declared at login. This is separate from WebSocket protocol-level
        ping/pong frames.
        """
        while self._connected:
            try:
                await asyncio.sleep(_HEARTBEAT_PING_SECONDS)

                if self._connected and self._websocket is not None:
                    # Send application-level ping
                    await self._websocket.send_str(json.dumps({"cmd": "ping"}))
                    _LOGGER.debug("Heartbeat ping sent")

            except asyncio.CancelledError:
                break
            except Exception as ex:
                _LOGGER.warning("Heartbeat failed: %s", ex)
                # Don't break on heartbeat failure - let listen_loop detect connection issues
                break

    async def _listen_loop(self) -> None:
        """Listen for incoming WebSocket messages until the connection drops.

        Returns once the connection closes for any reason; deciding whether to
        reconnect is the supervisor's job, not this loop's. aiohttp ends the
        iteration itself on a close frame, so only errors need handling here.
        """
        websocket = self._websocket
        if websocket is None:
            return

        async for message in websocket:
            if message.type is WSMsgType.TEXT:
                self._handle_message(message.data)
            elif message.type is WSMsgType.ERROR:
                _LOGGER.error("WebSocket listen error: %s", websocket.exception())
                return

        if not self._close_event.is_set():
            _LOGGER.warning(
                "WebSocket connection closed unexpectedly (code %s)",
                websocket.close_code,
            )

    def _handle_message(self, raw: str) -> None:
        """Decode and dispatch a single text frame."""
        try:
            data = json.loads(raw)
            cmd = data.get("cmd")

            _LOGGER.debug("Received message: cmd=%s", cmd)

            if cmd == "s2c_noti":
                # Device status update notification
                self._handle_device_update(data)

            elif cmd == "s2c_online_status":
                # Device online/offline notification
                self._handle_online_status(data)

            elif cmd == "s2c_invalid_msg":
                # Invalid message error from server
                _LOGGER.warning("Server reported invalid message: %s", data)

            elif cmd == "pong":
                # Heartbeat response
                _LOGGER.debug("Heartbeat pong received")

        except json.JSONDecodeError:
            _LOGGER.error("Failed to decode WebSocket message")
        except Exception as ex:  # pylint: disable=broad-except
            _LOGGER.error("Error processing WebSocket message: %s", ex)

    def _handle_online_status(self, data: dict[str, Any]) -> None:
        """Process an s2c_online_status notification.

        The server reports this the moment a device drops or returns, which is
        far fresher than waiting for the next bindings poll to notice.
        """
        device_data = data.get("data", {})
        device_id = device_data.get("did")
        is_online = bool(device_data.get("is_online"))

        _LOGGER.debug(
            "Device %s is now %s",
            _mask(device_id),
            "online" if is_online else "offline",
        )

        if not device_id or self._online_status_callback is None:
            return

        try:
            self._online_status_callback(device_id, is_online)
        except Exception as ex:  # pylint: disable=broad-except
            _LOGGER.error("Error in online status callback: %s", ex)

    def _handle_device_update(self, data: dict[str, Any]) -> None:
        """Process device status update notification.

        Extracts device ID and attributes from s2c_noti message and
        invokes update callback.

        Args:
            data: Parsed JSON message with cmd='s2c_noti'
        """
        device_data = data.get("data", {})
        device_id = device_data.get("did")
        attrs = device_data.get("attrs", {})

        if not device_id:
            _LOGGER.warning("Received device update without device ID")
            return

        if not attrs:
            _LOGGER.debug("Received empty attrs for device %s", _mask(device_id))
            return

        _LOGGER.debug(
            "Device update: %s with %d attributes", _mask(device_id), len(attrs)
        )

        # Invoke update callback
        try:
            self._update_callback(device_id, attrs)
        except Exception as ex:
            _LOGGER.error("Error in update callback: %s", ex)

    @property
    def is_connected(self) -> bool:
        """Return True if WebSocket is connected and authenticated.

        Returns:
            True if connection is active and login successful
        """
        return self._connected and self._authenticated
