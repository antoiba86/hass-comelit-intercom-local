# Changelog

## Unreleased

**Bug fixes:**
- **Fix: doorbell rings stopped arriving about an hour after connecting** — the registration with the intercom lasts 3600 s and was never renewed; the connection stayed up, so nothing looked wrong. It is now renewed after 55 minutes on the same connection, retried if the intercom does not confirm it, and followed by a reconnect if it is about to expire
- **Fix: registration acknowledgement** — the ACK timestamp advances both sub-counters (`0x01010000`), as in every capture of the Comelit app. This reverts the change made in 0.1.4.5
- **Fix: wrong door opened during video** — the in-call door command always opens the lock of the panel being viewed. Other doors and actuators now use their own command
- **Fix: notifications stayed off after a failed video start** — the VIP listener is now restored
- **Fix: false `missed_call` about 20 s into every ring** — `0x1840/0x0000` is an idle keepalive. `missed_call` now fires when the intercom ends the ring
- **Fix: token in verbose logs** — tokens and passwords are hidden in the client's debug output

**Changes:**
- The Restart Notifications button now also registers with the intercom again

## 0.1.4.6

**New features:**
- **Diagnostics support** — download a redacted diagnostics report from the integration page (Settings → Devices & Services → Comelit → ⋮ → Download diagnostics) covering device config, connection, and video/RTSP state
- **HACS release packaging** — releases now publish a `comelit_intercom_local.zip` asset so HACS installs/updates pull only the integration files

## 0.1.4.5

> **⚠ Breaking change — doorbell event type renamed**
>
> The VIP event type `doorbell_ring` has been renamed to `ring`. Update any automations or templates
> that trigger on `event_type: ring` with `event_data.event_type: doorbell_ring` to use `ring` instead.

**Bug fixes:**
- **Fix: door open during video sent wrong address** — trailing 10 bytes in `encode_door_open_during_video` now correctly use `apt_addr` (apartment address without subaddress, e.g. `SB000006`) instead of `entrance_addr`; the earlier PCAP happened to have them equal, masking the bug
- **Fix: CTPP/CSPB channel types in VIP listener** — `open_ctpp_channel` was passing `ChannelType.UAUT` for both channels; now uses `ChannelType.CTPP` and `ChannelType.CSPB`
- **Fix: VIP ACK timestamp computation** — the increment used for VIP channel ACKs was `0x01010000` (both sub-counters); PCAP shows only the high sub-counter increments on VIP channels (`0x01000000`). Video sessions are unaffected.
- **Fix: `_send_event_ack` timestamp and target address** — ACK timestamp is now derived from the device's event timestamp via a byte-level transformation (`_derive_event_ack_ts`); target address is `apt_address` (not the entrance address)
- **Fix: false-positive `door_opened` events** — `0x1860/0x0003` fired by the apartment's own FSM (caller = `apt_address`) after a missed or abandoned ring no longer triggers `door_opened`; only entrance-originated opens are reported
- **Fix: `async_stop_video` teardown** — wrapped in `try/finally` so RTSP clients are disconnected and the VIP listener is restarted even if `session.stop()` raises
- **Fix: reconnect resilience** — first reconnect failure now logs a warning and retries instead of immediately raising `UpdateFailed`; `connect()` retries up to 4 times with 0.3 s backoff on `ECONNREFUSED`

**New features:**
- **`missed_call` event** — `0x1840/0x0000` (call ended unanswered) now fires a `missed_call` event on the doorbell entity
- **Notification service sensor** — new diagnostic binary sensor (`binary_sensor.<name>_notification_service`) reflecting whether the VIP event listener is active; unavailable when notifications are disabled
- **Restart notifications button** — new diagnostic button (`button.<name>_restart_notifications`) to manually restart the VIP event listener without a full integration reload
- **VIP listener supervisor** — the listener loop now auto-restarts after unhandled exceptions (up to 5 times in 60 s); if the limit is exceeded it escalates to the coordinator for a full reconnect
- **Observability counters** — `VipEventListener` exposes `decode_misses` (unknown `(prefix, action)` pairs) and `restart_count` for diagnostics

## 0.1.4.4

- **Verbose logging option** — new toggle in the integration options (Settings → Integrations → Configure) to enable detailed per-packet wire dump logs. When off, the chatty sub-loggers (`client`, `rtp_receiver`, `rtsp_server`) are pinned to INFO regardless of HA's logger config, keeping the log clean under normal operation.
- **Notification service sensor** — new diagnostic binary sensor (`binary_sensor.<name>_notification_service`) reflecting whether the VIP event listener is active. Unavailable when notifications are disabled in options.
- **Fix: false-positive `door_opened` events** — `0x1860/0x0003` fired by the device after a missed or abandoned ring (apartment-internal FSM transition) no longer triggers a `door_opened` event; only entrance-initiated opens (caller = entrance address, e.g. `SB100001`) are reported.
- **Observability: `decode_misses` counter** — `VipEventListener` now tracks unknown or unhandled `(prefix, action)` pairs; useful for detecting unimplemented event types or firmware changes.
- **Observability: `restart_count`** — `VipEventListener` exposes the number of times its listen loop has restarted after an unhandled exception.

## 0.1.4.3

- **Fix: Deleted unnecessary code**

## 0.1.4.2

**Door open fixes:**
- **Fix: standalone door open broken** — ACK pair (`0x1800`/`0x1820`) was sent on all paths; standalone door open must never send it. Added `send_ack=False` parameter to `ctpp_init_sequence`
- **Fix: `read_response_ctpp` was never awaited** — device responses were not drained, leaving stale data in the socket buffer
- **Fix: inverted actuator/door init messages** — swapped ternary caused actuator to send `encode_door_init` and vice versa
- **Fix: missing `await` and wrong class reference** — `open_ctpp_channel` and `_open_door_on_channel` were not awaited; `DeviceConfig` class was passed instead of the config instance
- **Fix: `_CTPP_RESPONSE_MIN_LEN` constant** — replaced magic number `8` in response length guard with a named constant

**Refactor:**
- **Unified door open entry point** — removed `open_door_fast` / `open_door_standalone` / `_open_regular_on_channel` / `_open_actuator_on_channel`; single `open_door` selects fast or standalone path automatically

**Tests:**
- **End-to-end door flow coverage** — new `test_door_flow.py` exercises the full chain with only the TCP client mocked; includes regression test for `send_ack=False`

**Video fixes:**
- **Fix: door open during video triggered CTPP re-establishment** — relay response `0x1840/0x0003` was misclassified as CALL_END; monitor now inspects the sub-field and bare-ACKs relay confirmations
- **Fix: video auto-restarted after door-open ended the call** — user-stopped flag is now set the moment the door button is pressed
- **Fix: `AttributeError` on concurrent `async_stop_video`** — session is now snapshotted and cleared atomically before awaiting stop-callbacks

## 0.1.4.1

- **Fix: door open when notifications are enabled** — restored the full 6-step CTPP sequence that was accidentally simplified in 0.1.4 (added back `encode_door_init` / `encode_actuator_init` between the OPEN/CONFIRM pairs); regular-door and actuator opens now work reliably on the shared CTPP channel
- **Fix: duplicate door_opened warnings** — no longer ACK the `0x1860/0x0003` VIP event; the device retransmits briefly and stops on its own, so the "RETRANSMIT: our previous ACK was not accepted" warnings after each door open are gone

## 0.1.4

> **⚠ Breaking change — entity IDs have changed**
>
> Entity IDs are now derived from the integration's **title** instead of the hardcoded string `"Comelit Intercom"`.
> If you added the integration before this version, your entity IDs may have changed (e.g. from
> `button.comelit_intercom_actuator` to `button.comelit_192_168_1_111_actuator` if no custom name was set).
>
> **Fix:** remove and re-add the integration, giving it a friendly name (e.g. `Front Door`) in the new Name field.
> Entities will then be stable going forward (e.g. `button.front_door_actuator`).

- **Custom integration name** — new optional "Name" field in the config flow sets the integration title and entity prefix; leave blank to use the host IP
- **Options flow** — enable or disable doorbell notifications after setup via Settings → Integrations → Configure without removing and re-adding the integration
- **Reliable doorbell detection** — replaced the FCM-based PUSH mechanism with a persistent CTPP channel listener (VIP events); actual call events are now received as binary messages on the device's local TCP channel, not via cloud FCM
- **Doorbell notification card** — new `comelit-doorbell-card` auto-registered on startup; shows ring alert with Answer/Dismiss buttons and transitions to live stream when answered
- **Door open during active video** — pressing a door button while video is active sends a single message on the existing CTPP channel (PCAP-verified Android app behaviour); no second TCP connection
- **Faster door open** — when notifications are enabled, the CTPP channel is already open so door open skips the init handshake entirely (~30 ms vs ~2 s)
- **Single shared TCP connection** — video signaling, VIP event listening, and door control share the coordinator's TCP connection; eliminates conflicts when the device only accepts one client at a time
- **Door auto-stop** — pressing a door button while video is active automatically stops the video session 10 s later
- **Faster time-to-first-frame** — RTSP `PLAY` response is gated until video RTP is flowing, preventing HA's stream worker from erroring on an empty stream; RTCP Sender Reports eliminate "no reference clock" delays in go2rtc, VLC, and browsers
- **Accurate camera state** — `is_streaming` property reflects the active session so the Lovelace card transitions correctly and go2rtc attaches via WebRTC on the first video session
- **TCP keepalive probe** — push-info re-sent every 90 s keeps the connection alive during idle periods; prevents false reconnect cycles when the device is reachable but quiet

## 0.1.3

- **Video renewal** — inline re-establishment on CALL_END (~30s) without TCP reconnect; video is uninterrupted
- **Custom Lovelace card** — play-button UI auto-registered on HA startup; no manual resource configuration needed
- **Concurrent session protection** — a second video start while one is in progress is immediately rejected, preventing CTPP negotiation conflicts
- **TCP video fallback** — video works via TCP (RTPC2) when UDP is blocked by NAT/firewall
- **Consistent entity naming** — all entities use the `comelit_intercom_` prefix (e.g., `button.comelit_intercom_actuator`, `camera.comelit_intercom_live_feed`)
