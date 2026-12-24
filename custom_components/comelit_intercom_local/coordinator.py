"""DataUpdateCoordinator for the Comelit Local integration."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TypeAlias

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .auth import authenticate
from .channels import ChannelType
from .client import IconaBridgeClient
from .config_reader import get_device_config
from .const import CONF_ENABLE_NOTIFICATIONS, DOMAIN, is_verbose_logging
from .ctpp import REGISTRATION_LEASE, ctpp_init_sequence
from .door import open_door
from .exceptions import ConnectionComelitError
from .models import DeviceConfig, Door, PushEvent
from .push import register_push, send_push_keepalive
from .rtsp_server import LocalRtspServer
from .video_call import VideoCallSession
from .vip_listener import VipEventListener

_LOGGER = logging.getLogger(__name__)


class _VerboseFilter(logging.Filter):
    """Suppress noisy coordinator messages when verbose logging is disabled."""

    _NOISY = ("Finished fetching",)

    def filter(self, record: logging.LogRecord) -> bool:
        if not is_verbose_logging():
            msg = record.getMessage()
            if any(n in msg for n in self._NOISY):
                return False
        return True


_LOGGER.addFilter(_VerboseFilter())

UPDATE_INTERVAL = timedelta(seconds=30)

# The device stops sending rings when the registration lease ends, without
# closing the connection. Renew 5 minutes before that, as the Comelit app does.
REGISTRATION_RENEW_AFTER = REGISTRATION_LEASE - 300
# With no successful renewal by then, reconnect to get a new registration.
REGISTRATION_GIVE_UP_AFTER = REGISTRATION_LEASE - 60
REGISTRATION_RETRY_MIN = 30
REGISTRATION_RETRY_MAX = 600


class ComelitLocalCoordinator(DataUpdateCoordinator[DeviceConfig]):
    """Coordinator that manages the persistent connection and push notifications."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ComelitLocalConfigEntry,
        host: str,
        port: int,
        token: str,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
            config_entry=entry,
        )
        self.host = host
        self.port = port
        self.token = token
        self.device_name = entry.title
        self._client: IconaBridgeClient | None = None
        self._config: DeviceConfig | None = None
        self._video_session: VideoCallSession | None = None
        self._video_stopped_by_user: bool = False
        # Prevents concurrent async_start_video calls from racing each other.
        # The device can only handle one CTPP negotiation at a time; a second
        # concurrent call would conflict and fail ~35s later with a UDPM timeout.
        self._video_start_lock: asyncio.Lock = asyncio.Lock()
        # Fires when a video session becomes ready — allows stream_source()
        # to wait briefly instead of returning None while CTPP is in flight.
        self._video_ready_event: asyncio.Event = asyncio.Event()
        self._rtsp_server: LocalRtspServer | None = None
        self._rtsp_url: str | None = None
        self._vip_listener: VipEventListener | None = None
        # LE32 counter sent in the last CTPP init on the shared connection;
        # VIP listener needs it to derive outgoing ACK timestamps
        # (ack_ts = init_ts + 0x01010000, PCAP-verified).
        self._ctpp_init_ts: int = 0
        # Monotonic times of the last registration and of the next renewal.
        self._registered_at: float = 0.0
        self._next_renewal: float = 0.0
        self._renewal_failures: int = 0
        # Held while a renewal waits for its answer. Video start takes it before
        # pausing the VIP listener, which is what receives that answer.
        self._renewal_lock: asyncio.Lock = asyncio.Lock()
        self._keepalive_task: asyncio.Task | None = None
        # Use an insertion-ordered dict to track callbacks (value is always None).
        # This avoids ValueError on removal and preserves iteration order.
        self._push_callbacks: dict[Callable[[PushEvent], None], None] = {}
        self._consecutive_reconnect_failures: int = 0
        # Async callbacks invoked at the top of async_stop_video, before any
        # RTSP client disconnect.  Lets the camera entity tear down HA's
        # Stream worker gracefully so its container_packets iterator ends
        # cleanly instead of raising "Stream ended; no additional packets"
        # on an EOF from our forced socket close.
        self._on_stop_video: dict[Callable[[], Awaitable[None]], None] = {}
        # Async callbacks invoked after video session becomes ready or is
        # fully torn down.  The camera entity uses this to write a fresh
        # HA state (is_streaming True/False) so the frontend card reacts
        # — without it, picture-entity locks to the transport it picked
        # at first stream_source() call and never upgrades from MJPEG.
        self._on_video_state_change: dict[Callable[[], Awaitable[None]], None] = {}
        # Async callbacks invoked whenever the VIP event listener starts or stops.
        # The notification binary sensor uses this to update its state.
        self._on_vip_state_change: dict[Callable[[], Awaitable[None]], None] = {}

    @property
    def device_config(self) -> DeviceConfig | None:
        """Return the current device configuration."""
        return self._config

    @property
    def rtsp_url(self) -> str | None:
        """Return the persistent RTSP URL (available after setup)."""
        return self._rtsp_url

    @property
    def rtsp_server(self) -> LocalRtspServer | None:
        """Return the persistent RTSP server instance."""
        return self._rtsp_server

    async def _open_ctpp_channels(self, client: IconaBridgeClient, config: DeviceConfig) -> int:
        """Open CTPP + CSPB channels and run the full init handshake.

        Called at setup and reconnect when notifications are enabled. When
        notifications are disabled, CTPP is opened lazily by door/video.

        Returns the init_ts used in the handshake so the VIP listener can
        derive its outgoing ACK timestamps from the same value.
        """
        our_addr = f"{config.apt_address}{config.apt_subaddress}"
        ctpp = await client.open_channel("CTPP", ChannelType.CTPP, extra_data=our_addr)
        await client.open_channel("CSPB", ChannelType.CSPB)
        ts = int(time.time()) & 0xFFFFFFFF
        started = time.monotonic()
        accepted = await ctpp_init_sequence(
            client,
            ctpp,
            config.apt_address,
            config.apt_subaddress,
            our_addr,
            ts,
            keep_rings=True,
        )
        self._ctpp_init_ts = ts
        self._registered_at = started
        self._renewal_failures = 0
        if accepted:
            self._next_renewal = started + REGISTRATION_RENEW_AFTER
        else:
            self._next_renewal = started
            _LOGGER.warning(
                "Device %s the registration for doorbell events — will retry",
                "did not confirm" if accepted is None else "refused",
            )
        if is_verbose_logging():
            _LOGGER.info(
                "CTPP channels opened for VIP events (address=%s, ts=0x%08X)",
                our_addr,
                ts,
            )
        return ts

    async def async_setup(self) -> None:
        """Connect, authenticate, fetch config, and register for push."""
        client = IconaBridgeClient(self.host, self.port)
        await client.connect()
        try:
            await authenticate(client, self.token)
            self._config = await get_device_config(client)
            await register_push(client, self._config, self._on_push_event)
        except Exception:
            await client.disconnect()
            raise

        self._client = client
        client.set_disconnect_callback(self._on_client_disconnect)

        # Start VIP event listener for doorbell ring detection, unless disabled.
        # The PUSH channel is one-shot FCM registration; actual call events
        # arrive as binary VIP messages on the CTPP channel.
        if self.notifications_enabled:
            try:
                init_ts = await self._open_ctpp_channels(client, self._config)
                vip = VipEventListener(
                    client,
                    self._config,
                    self._on_push_event,
                    init_ts=init_ts,
                )
                await vip.start()
                self._vip_listener = vip
                await self._notify_vip_state_change()
            except Exception:
                _LOGGER.warning("Failed to start VIP event listener", exc_info=True)
        else:
            if is_verbose_logging():
                _LOGGER.info("VIP event listener disabled via options")

        self._start_keepalive()

        # Start persistent RTSP server so go2rtc can connect immediately
        if not self._rtsp_server:
            rtsp = LocalRtspServer()
            self._rtsp_url = await rtsp.start()
            self._rtsp_server = rtsp
            if is_verbose_logging():
                _LOGGER.info("Persistent RTSP server started: %s", self._rtsp_url)

        self.async_set_updated_data(self._config)
        if is_verbose_logging():
            _LOGGER.info(
                "Comelit setup complete: %d doors, %d cameras",
                len(self._config.doors),
                len(self._config.cameras),
            )

    async def _reconnect(self) -> None:
        """Tear down old connection and re-establish everything."""
        self._cancel_keepalive()
        # Stop any active video session before disconnecting — a concurrent
        # session.start() holds a reference to the old client and will hang
        # for READ_TIMEOUT (30s) waiting for channel opens that will never
        # arrive once the TCP socket is closed.
        if self._video_session:
            with contextlib.suppress(Exception):
                await self._video_session.stop(reason="reconnect")
            self._video_session = None
            self._video_ready_event.clear()
            if self._rtsp_server:
                self._rtsp_server.mark_not_ready()
                self._rtsp_server.disconnect_clients()

        if self._vip_listener:
            with contextlib.suppress(Exception):
                await self._vip_listener.stop()
            self._vip_listener = None
            await self._notify_vip_state_change()

        old_client = self._client
        self._client = None
        if old_client:
            try:
                await old_client.disconnect()
            except Exception:
                if is_verbose_logging():
                    _LOGGER.debug("Error disconnecting old client", exc_info=True)

        client = IconaBridgeClient(self.host, self.port)
        try:
            # Retry connect() on ECONNREFUSED — device may not have rejoined WiFi yet
            # after waking from idle sleep. 4 attempts, 0.3s apart (≤1.15s total).
            for _attempt in range(4):
                try:
                    await client.connect()
                    break
                except (ConnectionRefusedError, ConnectionComelitError):
                    if _attempt >= 3:
                        raise
                    await asyncio.sleep(0.3)
            await authenticate(client, self.token)
            self._config = await get_device_config(client)
            await register_push(client, self._config, self._on_push_event)
        except Exception:
            # Clean up the new client if setup fails partway through
            with contextlib.suppress(Exception):
                await client.disconnect()
            raise

        self._client = client
        client.set_disconnect_callback(self._on_client_disconnect)

        if self.notifications_enabled:
            try:
                init_ts = await self._open_ctpp_channels(client, self._config)
                vip = VipEventListener(
                    client,
                    self._config,
                    self._on_push_event,
                    init_ts=init_ts,
                )
                await vip.start()
                self._vip_listener = vip
                await self._notify_vip_state_change()
            except Exception:
                _LOGGER.warning("Failed to start VIP listener on reconnect", exc_info=True)

        self._start_keepalive()
        if is_verbose_logging():
            _LOGGER.info("Comelit reconnected successfully")

    async def async_shutdown(self) -> None:
        """Disconnect from the device."""
        self._cancel_keepalive()
        await self.async_stop_video()
        if self._vip_listener:
            with contextlib.suppress(Exception):
                await self._vip_listener.stop()
            self._vip_listener = None
        if self._rtsp_server:
            with contextlib.suppress(Exception):
                await self._rtsp_server.stop()
            self._rtsp_server = None
            self._rtsp_url = None
        if self._client:
            await self._client.disconnect()
            self._client = None

    def add_push_callback(self, callback: Callable[[PushEvent], None]) -> Callable[[], None]:
        """Register a push event callback. Returns a callable that removes it."""
        self._push_callbacks[callback] = None

        def _remove() -> None:
            self._push_callbacks.pop(callback, None)

        return _remove

    def add_stop_video_callback(self, callback: Callable[[], Awaitable[None]]) -> Callable[[], None]:
        """Register an async callback invoked when video is stopped."""
        self._on_stop_video[callback] = None

        def _remove() -> None:
            self._on_stop_video.pop(callback, None)

        return _remove

    def add_video_state_change_callback(self, callback: Callable[[], Awaitable[None]]) -> Callable[[], None]:
        """Register an async callback invoked after video becomes ready or stops."""
        self._on_video_state_change[callback] = None

        def _remove() -> None:
            self._on_video_state_change.pop(callback, None)

        return _remove

    async def _notify_video_state_change(self) -> None:
        """Fire all registered video state-change callbacks."""
        for cb in list(self._on_video_state_change):
            try:
                await cb()
            except Exception:
                _LOGGER.exception("Error in video state change callback")

    @property
    def vip_listener_active(self) -> bool:
        """Return True when the VIP event listener is running."""
        return self._vip_listener is not None

    @property
    def notifications_enabled(self) -> bool:
        """Return True when push notifications are enabled in options."""
        assert self.config_entry is not None
        return self.config_entry.options.get(CONF_ENABLE_NOTIFICATIONS, True)

    def add_vip_state_change_callback(self, callback: Callable[[], Awaitable[None]]) -> Callable[[], None]:
        """Register an async callback invoked when the VIP listener starts or stops."""
        self._on_vip_state_change[callback] = None

        def _remove() -> None:
            self._on_vip_state_change.pop(callback, None)

        return _remove

    async def _notify_vip_state_change(self) -> None:
        """Fire all registered VIP state-change callbacks."""
        for cb in list(self._on_vip_state_change):
            try:
                await cb()
            except Exception:
                _LOGGER.exception("Error in VIP state change callback")

    async def async_restart_notifications(self) -> None:
        """Restart the VIP event listener and register with the device again."""
        if self._vip_listener:
            with contextlib.suppress(Exception):
                await self._vip_listener.stop()
            self._vip_listener = None
            await self._notify_vip_state_change()
        await self._ensure_vip_listener()
        self._next_renewal = 0.0
        await self._renew_registration_if_due()

    async def _renew_registration_if_due(self) -> None:
        """Renew the registration for doorbell events when its lease runs low.

        Runs on every keepalive tick. While video is active the VIP listener is
        paused, so a renewal that falls due then waits until video stops.
        """
        if time.monotonic() < self._next_renewal:
            return
        async with self._renewal_lock:
            vip = self._vip_listener
            client = self._client
            if vip is None or client is None or not client.connected:
                return
            if self._video_session is not None or self._video_start_lock.locked():
                return

            started = time.monotonic()
            try:
                accepted = await vip.renew_registration()
            except Exception:
                _LOGGER.warning("Failed to send the registration renewal", exc_info=True)
                accepted = None
            self._ctpp_init_ts = vip.init_ts

            if accepted:
                self._registered_at = started
                self._next_renewal = started + REGISTRATION_RENEW_AFTER
                self._renewal_failures = 0
                if is_verbose_logging():
                    _LOGGER.info("Registration for doorbell events renewed")
                return

            self._renewal_failures += 1
            delay = min(REGISTRATION_RETRY_MIN * 2 ** (self._renewal_failures - 1), REGISTRATION_RETRY_MAX)
            give_up_at = self._registered_at + REGISTRATION_GIVE_UP_AFTER
            self._next_renewal = min(started + delay, max(give_up_at, started))
            _LOGGER.warning(
                "Registration for doorbell events not renewed (attempt %d)",
                self._renewal_failures,
            )
            if started < give_up_at:
                return

            _LOGGER.warning("Registration is about to expire — reconnecting")
            await client.disconnect()
            self._on_client_disconnect()

    def _on_push_event(self, event: PushEvent) -> None:
        """Dispatch a push event to all registered callbacks."""
        for cb in list(self._push_callbacks):
            try:
                cb(event)
            except Exception:
                _LOGGER.exception("Error in push callback")

    async def async_open_door(self, door: Door) -> None:
        """Open a door.

        Three paths depending on what CTPP channel is currently open:

        1. Video active and the door belongs to the panel being viewed — send a
           single 0x1840/0x000D on the video CTPP channel (PCAP-verified Android
           app behaviour; no new channel or 6-step sequence). That command only
           reaches the panel in the call, so any other door or actuator uses
           path 2, even during video.
        2. VIP listener has CTPP open (notifications ON, no video) — reuse it,
           fire OPEN_DOOR + CONFIRM directly (~30ms, no init overhead).
        3. No CTPP open (notifications OFF) — open a transient CTPP channel,
           run full init, send commands, close channel.
        """
        if not self._config or not self._client:
            raise RuntimeError("Not connected")
        entrance_addr = self._config.caller_address
        on_viewed_panel = not door.is_actuator and door.apt_address == entrance_addr
        if self._video_session and self._video_session.active and on_viewed_panel:
            our_addr = f"{self._config.apt_address}{self._config.apt_subaddress}"
            await self._video_session.async_open_door_on_ctpp(
                our_addr,
                entrance_addr,
                door.output_index,
                apt_addr=self._config.apt_address,
            )
        else:
            await open_door(self.host, self.port, self.token, self._client, self._config, door)

    async def async_start_video(self, auto_timeout: bool = True, by_user: bool = False) -> VideoCallSession:
        """Start a video call session.

        Concurrent calls are dropped — the device can only negotiate one
        CTPP session at a time and a second concurrent start would conflict
        with the first and fail ~35 s later with a UDPM timeout.

        Args:
            auto_timeout: stop the session after VIDEO_SESSION_TIMEOUT seconds.
            by_user: True when called from an explicit user action (button press).
                     False for auto-restarts from CALL_END / timeout callbacks.
                     Auto-restarts are silently dropped if the user has
                     since stopped video (prevents a stale async_create_task
                     from overriding a user stop and causing an infinite
                     go2rtc reconnect loop).
        """
        if not self._config:
            raise RuntimeError("Not configured")

        if self._video_start_lock.locked():
            if is_verbose_logging():
                _LOGGER.debug("Video start already in progress — skipping duplicate call")
            if self._video_session:
                return self._video_session
            raise RuntimeError("Video start already in progress")

        async with self._video_start_lock:
            if not self._client:
                raise RuntimeError("Not connected")

            # Drop auto-restarts that arrive after the user has stopped video.
            # Race: _on_video_call_end schedules async_start_video() as a task;
            # the user may stop video before the task executes.  Without this
            # check the stale task would reset _video_stopped_by_user and call
            # mark_ready(), causing go2rtc to reconnect into a dead stream.
            if self._video_stopped_by_user and not by_user:
                if is_verbose_logging():
                    _LOGGER.debug("Skipping auto-restart — video was stopped by user")
                raise RuntimeError("Video was stopped by user — not auto-restarting")

            # If the TCP connection died (120s receive-loop timeout) before the
            # health-check interval had a chance to reconnect, reconnect now so
            # we don't start a session on a dead socket and wait 30s for UDPM
            # to time out.
            if not self._client.connected:
                if is_verbose_logging():
                    _LOGGER.info("Client disconnected — reconnecting before video start")
                try:
                    await self._reconnect()
                except Exception as err:
                    raise RuntimeError(f"Reconnect failed: {err}") from err

            self._video_stopped_by_user = False
            await self.async_stop_video()

            # Pause the VIP listener task so it doesn't consume CTPP messages
            # meant for the video session. The CTPP channel itself stays open
            # and will be reused by the video session directly (no rename needed).
            # The listener task restarts in async_stop_video via _ensure_vip_listener.
            async with self._renewal_lock:
                if self._vip_listener:
                    with contextlib.suppress(Exception):
                        await self._vip_listener.stop_task()
                    self._vip_listener = None
                    await self._notify_vip_state_change()

            t0 = time.monotonic()
            if is_verbose_logging():
                _LOGGER.info("Video session starting (CTPP setup)")
            session = VideoCallSession(
                self._client,
                self._config,
                auto_timeout=auto_timeout,
                rtsp_server=self._rtsp_server,
                on_call_end=self._on_video_call_end,
                on_timeout=self._on_video_call_end,
            )
            # Publish the session ONLY after start() has completed its
            # readiness gate (first real NAL queued).  Publishing earlier
            # lets HA's stream worker open the RTSP URL while CTPP is
            # still negotiating — it probes a video-less stream, stalls,
            # and takes ~20 s extra to recover once real NALs finally
            # arrive.  The trade-off is a cosmetic "camera does not
            # support play stream service" error logged by Lovelace at
            # the ~2 s mark, because `stream_source()` returns None while
            # CTPP is in flight.  go2rtc's WebRTC path queries the URL
            # through a different code path and is not affected, so the
            # user-visible latency stays at ~3 s.
            try:
                await session.start()
            except BaseException:
                # No session to stop later, so async_stop_video would never
                # bring the listener back and rings would be lost.
                await self._ensure_vip_listener()
                raise
            if is_verbose_logging():
                _LOGGER.info("Video session ready in %.1fs", time.monotonic() - t0)
            self._video_session = session
            self._video_ready_event.set()
            # Unblock PLAY handlers that have been waiting inside the RTSP
            # server for video to actually flow.  Any stream_worker that
            # reconnected during the CTPP handshake is stalled on PLAY
            # (our server holds 200 OK until mark_ready); releasing it here
            # means it transitions straight to reading frames instead of
            # erroring on an empty stream and taking a 10 s HA backoff.
            if self._rtsp_server:
                self._rtsp_server.mark_ready()
            await self._notify_video_state_change()
            return session

    def _on_video_call_end(self) -> None:
        """Called by VideoCallSession when the device sends CALL_END."""
        if self._video_stopped_by_user:
            return
        if is_verbose_logging():
            _LOGGER.info("CALL_END received — scheduling session restart")
        self.hass.async_create_task(self._auto_restart_video())

    async def _auto_restart_video(self) -> None:
        """Auto-restart video after CALL_END or timeout.

        Calls async_start_video() without by_user=True so the call is
        silently dropped if the user has stopped video in the meantime.
        RuntimeError from that path is caught here to avoid HA logging an
        unhandled task exception for a normal, expected situation.
        """
        try:
            await self.async_start_video()
        except RuntimeError as err:
            if is_verbose_logging():
                _LOGGER.debug("Auto-restart skipped: %s", err)
        except Exception:
            _LOGGER.warning("Auto-restart failed", exc_info=True)

    @property
    def video_stopped_by_user(self) -> bool:
        """Return True if the user explicitly stopped video (not CALL_END)."""
        return self._video_stopped_by_user

    def request_video_stop(self) -> None:
        """Mark that the user explicitly requested video to stop."""
        self._video_stopped_by_user = True

    def _start_keepalive(self) -> None:
        """Start the background keepalive task (cancels any previous one)."""
        self._cancel_keepalive()
        self._keepalive_task = asyncio.create_task(self._keepalive_loop())

    def _cancel_keepalive(self) -> None:
        """Cancel the keepalive task if running."""
        if self._keepalive_task and not self._keepalive_task.done():
            self._keepalive_task.cancel()
        self._keepalive_task = None

    async def _keepalive_loop(self) -> None:
        """Send a periodic push-info probe to keep the TCP connection alive.

        The Comelit device sleeps when idle and stops sending TCP traffic.
        Without this probe, the receive-loop 120s timeout fires and triggers
        a full reconnect cycle.  Re-sending push-info every 90s causes the
        device to respond with a JSON ACK, resetting the idle timer.

        If the device is genuinely unreachable (half-open socket), send_json
        raises within 10s (ProtocolError timeout) — the receive-loop will
        also detect the dead connection shortly after and trigger reconnect.
        """
        KEEPALIVE_INTERVAL = 30
        KEEPALIVE_TIMEOUT = 10.0

        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            if not self._client or not self._client.connected or not self._config:
                return
            await self._renew_registration_if_due()
            try:
                await asyncio.wait_for(
                    send_push_keepalive(self._client, self._config),
                    timeout=KEEPALIVE_TIMEOUT,
                )
                if is_verbose_logging():
                    _LOGGER.debug("Keepalive OK")
            except asyncio.CancelledError:
                raise
            except Exception:
                if is_verbose_logging():
                    _LOGGER.debug("Keepalive failed — connection may be dead", exc_info=True)
                # Don't force-reconnect here; the receive-loop will detect the
                # dead socket and set client.connected = False within seconds,
                # which the coordinator's health-check will pick up.

    async def _ensure_vip_listener(self) -> None:
        """Start VIP listener if enabled and not already running.

        Reuses the init_ts stored from the most recent _open_ctpp_channels
        call so the restarted listener's outgoing ACKs match the counter
        state the device already has for this CTPP channel.
        """
        if self._vip_listener or not self._config or not self._client:
            return
        if not self.notifications_enabled:
            return
        try:
            vip = VipEventListener(
                self._client,
                self._config,
                self._on_push_event,
                init_ts=self._ctpp_init_ts,
            )
            await vip.start()
            self._vip_listener = vip
            await self._notify_vip_state_change()
            if is_verbose_logging():
                _LOGGER.info("VIP event listener restarted")
        except Exception:
            _LOGGER.warning("Failed to restart VIP listener", exc_info=True)

    async def async_stop_video(self) -> None:
        """Stop the active video call session.

        Snapshots _video_session and clears it immediately so a concurrent
        async_stop_video call can't also try to stop the same session
        (previous behaviour raced and crashed with AttributeError when the
        first stop cleared the attribute while the second was awaiting a
        stop-callback).
        """
        session = self._video_session
        if session is None:
            return
        self._video_session = None
        self._video_ready_event.clear()

        # Tear HA's Stream worker down gracefully FIRST, before any
        # forced RTSP client disconnect.  Stream.stop() joins the
        # worker thread, so its container closes cleanly; without
        # this, disconnect_clients() triggers an EOF mid-read and
        # HA logs "Stream ended; no additional packets" plus a 10 s
        # backoff before the next Start can recover.
        for cb in list(self._on_stop_video):
            try:
                await cb()
            except Exception:
                _LOGGER.exception("Error in stop-video callback")

        try:
            await session.stop(reason="user stopped")
        finally:
            # Block future PLAYs until the next session is ready, and
            # kick any remaining RTSP clients (e.g. go2rtc) so they
            # reconnect fresh against a stream that already has video.
            if self._rtsp_server:
                self._rtsp_server.mark_not_ready()
                self._rtsp_server.disconnect_clients()
            # Restart VIP listener now that video released the CTPP slot.
            # Finally-guarded so teardown exceptions don't leave the listener
            # permanently paused — it would stay deaf until coordinator reconnect.
            # Skip if we're inside async_start_video (lock already held) —
            # start_video will stop VIP again immediately anyway.
            if not self._video_start_lock.locked():
                await self._ensure_vip_listener()
            await self._notify_video_state_change()

    @property
    def video_session(self) -> VideoCallSession | None:
        """Return the active video call session, if any."""
        return self._video_session

    def _on_client_disconnect(self) -> None:
        """Called by the TCP client when the connection drops unexpectedly.

        Schedules an immediate coordinator refresh so _async_update_data runs
        within milliseconds and triggers reconnect, instead of waiting for the
        next 30-second polling interval.
        """
        if self._client is None:
            return  # already shut down
        if is_verbose_logging():
            _LOGGER.debug("TCP connection lost — scheduling immediate reconnect")
        self.hass.async_create_task(self.async_request_refresh())

    async def _async_update_data(self) -> DeviceConfig:
        """Health-check the connection; reconnect if needed."""
        if self._client and self._client.connected:
            if self._config:
                return self._config

        # Connection lost or no config — attempt reconnect
        _LOGGER.warning("Comelit device disconnected, attempting reconnect")
        try:
            await self._reconnect()
            self._consecutive_reconnect_failures = 0
        except Exception as err:
            self._consecutive_reconnect_failures += 1
            if self._consecutive_reconnect_failures < 2:
                _LOGGER.warning(
                    "Reconnect failed (attempt %d/2): %s — will retry",
                    self._consecutive_reconnect_failures,
                    err,
                )
                return self._config  # type: ignore[return-value]
            raise UpdateFailed(f"Reconnect failed: {err}") from err

        return self._config  # type: ignore[return-value]


ComelitLocalConfigEntry: TypeAlias = ConfigEntry[ComelitLocalCoordinator]
