"""AirPods, controlled from Windows as from an iPhone (1.4.0).

One AACP channel (sonatina_aacp) next to the music: battery of each AirPod and of the case,
listening modes, wear detection, conversation awareness, stem gestures, microphone side,
name, head motion, and the AAC-ELD microphone stream. Opened once the music is playing
(sonatina_host._session), reopened if it closes, given up quietly if the headset is not
Apple's or does not answer: the music never depends on it.

What the AirPods report is the truth: a setting is shown only if they sent its value, and a
change is remembered when they confirm it.
"""
from __future__ import annotations

import asyncio
import logging
import time

import sonatina_aacp as aacp
from sonatina_common import tr

log = logging.getLogger("sonatina")

STEM_ACTIONS = ("mode", "mic", "window")
SPATIAL_MODES = ("off", "fixed", "head")
MODE_NAMES = {"off": ("Spenta", "Off"), "anc": ("Cancellazione del rumore", "Noise cancellation"),
              "adaptive": ("Adattiva", "Adaptive"), "transparency": ("Trasparenza", "Transparency")}
MODE_ORDER = ("off", "anc", "adaptive", "transparency")
MTU = 4096                   # a microphone message can exceed 1 KB


def mode_name(mode: str) -> str:
    return tr(*MODE_NAMES[mode]) if mode in MODE_NAMES else mode


async def apple_product(connection) -> bool | None:
    """Asks the Device ID record of the headset who made it (None: no answer)."""
    from bumble import core, sdp

    try:
        async with sdp.Client(connection) as client:
            found = await client.search_attributes([core.BT_PNP_INFORMATION_SERVICE], [(0x0200, 0x0205)])
    except asyncio.CancelledError:
        raise
    except Exception as error:
        log.debug("device id: %r", error)
        return None
    for record in found:
        values = {a.id: a.value.value for a in record}
        vendor, source = values.get(0x0201), values.get(0x0205, 1)
        if vendor is not None:
            log.info("headset maker: vendor 0x%04X (source %s), product 0x%04X, version 0x%04X", vendor,
                     source, values.get(0x0202) or 0, values.get(0x0203) or 0)
            return vendor == (aacp.APPLE_USB_VENDOR if source == 2 else aacp.APPLE_BLUETOOTH_VENDOR)
    return None


class AirPods:
    RETRY_S = (1.0, 3.0, 8.0, 20.0)
    OPEN_S = 12.0                    # the AirPods give up by themselves after 6: let them close it
    GAP_S = 0.2                      # between the packets of the handshake
    RESUME_WITHIN_S = 600.0          # AirPods back in the ears later than this: no automatic play
    MOTION_WAIT_S = 3.0

    def __init__(self, host) -> None:
        self.host = host
        self.connection = None
        self.channel = None
        self.task: asyncio.Task | None = None
        self.jobs: set[asyncio.Task] = set()
        self.mic_sink = None                  # callable(sdu) while the microphone streams
        self.on_window = None                 # opens the dashboard (tray)
        self.yaw = 0.0
        self._reset()

    @property
    def s(self):
        return self.host.s

    def _reset(self) -> None:
        self.status = "off"                   # off | connecting | ready | failed
        self.info: dict[str, str] = {}
        self.battery: dict[str, dict] = {}
        self.ear: dict[str, str] = {}
        self.primary = "left"
        self.controls: dict[int, bytes] = {}
        self.capabilities = b""
        self.packets = 0
        self.seen: dict[int | None, int] = {}
        self.first_data: asyncio.Event = asyncio.Event()
        self.acked: asyncio.Event = asyncio.Event()
        self.paused_at: float | None = None   # we paused the player: an AirPod came out
        self.worn_before = 0
        self.conversation_was: bool | None = None
        # head motion
        self.motion_task: asyncio.Task | None = None
        self.motion_service: int | None = None
        self.motion_seq = 0
        self.motion_at = 0.0
        self.motion_count = 0
        self.reference = None
        self.yaw = 0.0

    # -- life of the connection --------------------------------------------------
    def on_connected(self, connection) -> None:
        self.on_disconnected()
        self.connection = connection

    def on_streaming(self) -> None:
        """The music is playing: find out who made the headset and open the channel."""
        if self.connection is None or not self.s.airpods_controls:
            return
        if self.task is None or self.task.done():
            self.task = asyncio.get_running_loop().create_task(self._run(self.connection))

    def on_disconnected(self) -> None:
        for task in (self.task, self.motion_task, *self.jobs):
            if task is not None:
                task.cancel()
        self.task = None
        self.jobs.clear()
        self.channel = None
        self.connection = None
        self.mic_sink = None
        self._reset()
        self.host.apply_spatial()
        self.host.set_duck(1.0)

    async def option_changed(self) -> None:
        """The general switch: off closes the channel, on opens it, music untouched."""
        connection = self.connection
        if self.s.airpods_controls:
            if self.host.state == "streaming":
                self.on_streaming()
            return
        channel = self.channel
        self.on_disconnected()
        self.connection = connection
        if channel is not None:
            try:
                await asyncio.wait_for(channel.disconnect(), 3.0)
            except Exception as error:
                log.debug("AirPods channel close: %r", error)

    async def is_airpods(self, connection) -> bool:
        entry = self.s.headsets.setdefault(self.host.peer or "", {}) if self.host.peer else {}
        if "airpods" in str(entry.get("name", "")).lower():
            entry["apple"] = True
        elif not isinstance(entry.get("apple"), bool):
            answer = await asyncio.wait_for(apple_product(connection), 8.0)
            if answer is None:
                return False
            entry["apple"] = answer
            self.host._changed()
        return bool(entry.get("apple"))

    async def _run(self, connection) -> None:
        try:
            if not await self.is_airpods(connection):
                return
            failures = 0
            while connection is self.connection:
                self.status = "connecting"
                closed = asyncio.Event()
                try:
                    await self._open(connection, closed, ertm=failures % 2 == 1)
                    await self._greet()
                    failures = 0
                    await closed.wait()
                    log.info("AirPods: control channel closed by the headset, opening it again")
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    failures += 1
                    log.info("AirPods: control channel attempt %d failed (%s)", failures,
                             str(error) or type(error).__name__)
                    await self._close_channel()
                self.channel = None
                self.mic_sink = None
                if failures >= len(self.RETRY_S):
                    self.status = "failed"
                    log.warning("AirPods: no control channel, only the music for this connection")
                    self.host._changed_state()
                    return
                await asyncio.sleep(self.RETRY_S[failures])
        except asyncio.CancelledError:
            pass
        except Exception as error:
            self.status = "failed"
            log.warning("AirPods: %r", error)

    async def _close_channel(self) -> None:
        channel, self.channel = self.channel, None
        if channel is not None:
            try:
                await asyncio.wait_for(channel.disconnect(), 2.0)
            except Exception:
                pass

    async def _open(self, connection, closed: asyncio.Event, ertm: bool) -> None:
        """Basic mode first; a headset that insists on retransmission mode gets that."""
        from bumble import l2cap

        mode = l2cap.TransmissionMode.ENHANCED_RETRANSMISSION if ertm else l2cap.TransmissionMode.BASIC
        channel = await asyncio.wait_for(connection.create_l2cap_channel(
            l2cap.ClassicChannelSpec(psm=aacp.PSM, mtu=MTU, mode=mode, fcs_enabled=ertm)), self.OPEN_S)
        if ertm:                     # the checksum is dropped only if both sides ask for it: we do not
            channel.fcs_enabled = True
        self.first_data, self.acked = asyncio.Event(), asyncio.Event()
        channel.sink = self._on_sdu
        channel.on("close", closed.set)
        self.channel = channel
        log.info("AirPods: control channel open (%s mode, MTU %s)", mode.name.lower(),
                 getattr(channel, "peer_mtu", "?"))

    async def _greet(self) -> None:
        self.send(aacp.HANDSHAKE)
        try:
            await asyncio.wait_for(self.acked.wait(), 1.0)
        except asyncio.TimeoutError:
            log.info("AirPods: no answer to the greeting yet, going on")
        for attempt in range(3):
            for packet in (aacp.FEATURES, aacp.NOTIFICATIONS):
                self.send(packet)
                await asyncio.sleep(self.GAP_S)
            try:
                await asyncio.wait_for(self.first_data.wait(), 3.0)
                break
            except asyncio.TimeoutError:
                log.info("AirPods: silent after the greeting (attempt %d)", attempt + 1)
                self.send(aacp.HANDSHAKE)
        else:
            raise RuntimeError("the AirPods do not answer")
        await asyncio.sleep(0.5)             # let the first burst of values arrive
        self.status = "ready"
        log.info("AirPods: ready: %s", self.describe())
        self._apply_stem()
        self.host.apply_spatial()
        self.update_motion()
        self.host._changed_state()

    def describe(self) -> str:
        parts = [self.info.get("model_name") or "?", self.info.get("firmware", "")]
        parts += [f"{k} {v['percent']}%{'+' if v['charging'] else ''}" for k, v in self.battery.items()]
        parts += [f"mode {self.mode}", "ears " + "/".join(self.ear.get(k, "?") for k in ("left", "right"))]
        return ", ".join(p for p in parts if p) + \
            ", settings " + " ".join(f"{k:02X}={v.hex()}" for k, v in sorted(self.controls.items()))

    @property
    def ready(self) -> bool:
        return self.status == "ready" and self.channel is not None

    # -- packets -----------------------------------------------------------------
    def send(self, packet: bytes) -> None:
        if self.channel is None:
            raise RuntimeError(tr("AirPods non collegate", "AirPods not connected"))
        self.channel.write(packet)

    def _on_sdu(self, sdu: bytes) -> None:
        sdu = bytes(sdu)
        if aacp.is_mic_audio(sdu):
            if self.mic_sink is not None:
                self.mic_sink(sdu)
            return
        opcode = aacp.opcode_of(sdu)
        self._trace(opcode, sdu)
        try:
            if sdu[:4] == aacp.HANDSHAKE_ACK:
                self.acked.set()
            elif opcode is not None:
                self._handle(opcode, sdu[6:])
        except Exception as error:             # a packet nobody has seen before must not hurt
            log.warning("AirPods: packet not understood (%r): %s", error, sdu[:64].hex(" "))

    def _trace(self, opcode: int | None, sdu: bytes) -> None:
        """Everything at the start, then the first few of each kind: enough to learn a new
        model from the log without filling it (head motion comes 25 times a second)."""
        self.packets += 1
        count = self.seen[opcode] = self.seen.get(opcode, 0) + 1
        if opcode != aacp.OP_INFORMATION and (count <= 4 or (self.packets <= 80 and opcode != aacp.OP_RTBUDDY)):
            log.info("AirPods < %s%s", sdu[:96].hex(" "), " ..." if len(sdu) > 96 else "")

    def _handle(self, opcode: int, payload: bytes) -> None:
        if opcode == aacp.OP_RTBUDDY:
            self._on_motion(payload)
            return
        if opcode not in (aacp.OP_FEATURES_ACK,):
            self.first_data.set()
        if opcode == aacp.OP_BATTERY:
            self._on_battery(payload)
        elif opcode == aacp.OP_CONTROL and len(payload) >= 2:
            self.controls[payload[0]] = payload[1:5]
            self._changed()
        elif opcode == aacp.OP_BUD_ROLE and payload[:1] in (b"\x01", b"\x02"):
            self.primary = "left" if payload[0] == 1 else "right"
        elif opcode == aacp.OP_EAR:
            ear = aacp.parse_ear(payload, self.primary)
            if ear is not None:
                self._on_ear(ear)
        elif opcode == aacp.OP_STEM:
            press = aacp.parse_stem(payload)
            if press is not None:
                self._on_stem(*press)
        elif opcode == aacp.OP_CONVERSATION:
            gain = aacp.conversation_gain(payload)
            if gain is not None and self.s.airpods_duck:
                self.host.set_duck(gain)
        elif opcode == aacp.OP_INFORMATION:
            info = aacp.parse_information(payload)
            if not info.get("model"):
                return
            self.info = info
            shown = {k: v for k, v in self.info.items() if "serial" not in k}
            log.info("AirPods: %s", shown)
            self._remember()
        elif opcode == aacp.OP_CAPABILITIES:
            self.capabilities = payload
        elif opcode == aacp.OP_SLEEP:
            log.info("AirPods: sleep message %s", payload.hex(" "))

    def _changed(self) -> None:
        self.host._changed_state()

    def _remember(self) -> None:
        """Model and name for the window when the AirPods are away."""
        peer = self.host.peer
        if peer:
            entry = self.s.headsets.setdefault(peer, {})
            kept = {k: self.info[k] for k in ("model", "model_name", "firmware") if self.info.get(k)}
            if entry.get("airpods") != kept or not entry.get("apple"):
                entry["airpods"], entry["apple"] = kept, True
                self.host._changed()

    # -- battery -------------------------------------------------------------------
    def _on_battery(self, payload: bytes) -> None:
        first = aacp.first_bud(payload)
        if first and not self.seen.get(aacp.OP_BUD_ROLE):
            self.primary = first
        fresh = aacp.parse_battery(payload)
        for part, value in fresh.items():
            self.battery[part] = {**value, "at": int(time.time())}
        for part in list(self.battery):
            if part not in fresh:              # out of reach: the case closed elsewhere
                self.battery[part]["away"] = True
        buds = [v["percent"] for k, v in fresh.items() if k != "case" and not v["charging"]] or \
            [v["percent"] for k, v in fresh.items() if k != "case"]
        if buds:
            self.host.on_battery(min(buds), "airpods")
        self._changed()

    # -- wear detection --------------------------------------------------------------
    def _on_ear(self, ear: dict[str, str]) -> None:
        worn, before = sum(v == "in" for v in ear.values()), self.worn_before
        known = bool(self.ear)
        self.ear = ear
        self.worn_before = worn
        self._changed()
        if not known or worn == before:
            return
        log.info("AirPods: left %s, right %s", ear["left"], ear["right"])
        media = self.host.remote.media
        if not self.s.airpods_ear_pause or media is None or not media.available:
            return
        now = time.monotonic()
        if worn < before:
            if media.status == "playing":
                log.info("AirPods: one taken out: pause")
                media.command("pause")
                self.paused_at = now
        elif self.paused_at is not None:
            recent, self.paused_at = now - self.paused_at < self.RESUME_WITHIN_S, None
            if recent and media.status == "paused":
                log.info("AirPods: back in the ear: play")
                media.command("play")

    # -- listening mode and settings ---------------------------------------------------
    @property
    def mode(self) -> str | None:
        value = self.controls.get(aacp.C_MODE)
        return aacp.MODES.get(value[0]) if value else None

    def modes(self) -> list[str]:
        """The modes to offer. "Off" only when the AirPods allow it, as on an iPhone."""
        allow = self.controls.get(aacp.C_ALLOW_OFF)
        modes = [m for m in MODE_ORDER if m != "off" or allow is None or allow[0] == 1 or self.mode == "off"]
        if aacp.C_ADAPTIVE_LEVEL not in self.controls:
            modes = [m for m in modes if m != "adaptive" or self.mode == "adaptive"]
        return modes

    def _write(self, ident: int, *values: int) -> None:
        packet = aacp.control(ident, *values)
        self.send(packet)
        log.info("AirPods > %s", packet.hex(" "))
        old = self.controls.get(ident, bytes(4))
        self.controls[ident] = (bytes(v & 0xFF for v in values) + old[len(values):])[:4]
        self._changed()

    def set_mode(self, mode: str) -> None:
        if mode not in aacp.MODE_VALUES:
            raise ValueError("mode")
        if mode == "off" and self.controls.get(aacp.C_ALLOW_OFF, b"\x01")[0] != 1:
            self._write(aacp.C_ALLOW_OFF, 1)      # otherwise the AirPods refuse it
        self._write(aacp.C_MODE, aacp.MODE_VALUES[mode])

    def cycle(self) -> list[str]:
        value = self.controls.get(aacp.C_CYCLE)
        bits = value[0] if value else 0
        return [m for m in MODE_ORDER if bits & aacp.CYCLE_BITS[m]]

    def next_mode(self) -> str:
        """What the stem would choose, when Sonatina handles the stem itself."""
        ring = [m for m in self.cycle() if m in self.modes()] or [m for m in self.modes() if m != "off"]
        if self.mode in ring:
            return ring[(ring.index(self.mode) + 1) % len(ring)]
        return ring[0]

    async def set(self, name: str, value) -> None:
        """One setting from the window or the tray."""
        if not self.ready:
            raise RuntimeError(tr("AirPods non collegate", "AirPods not connected"))
        if name == "mode":
            self.set_mode(str(value))
        elif name == "adaptive_level":            # 0 = lets most noise in, 100 = least
            self._write(aacp.C_ADAPTIVE_LEVEL, max(0, min(100, int(value))))
        elif name in aacp.SWITCHES:
            self._write(aacp.SWITCHES[name], 1 if value else 2)
        elif name in aacp.NUMBERS:
            ident, low, high = aacp.NUMBERS[name]
            number = max(low, min(high, int(value)))
            if name == "tone_volume":
                self._write(ident, number, 0x50)
            else:
                self._write(ident, number)
        elif name == "mic_side":
            sides = {v: k for k, v in aacp.MIC_SIDES.items()}
            self._write(aacp.C_MIC_SIDE, sides[str(value)])
        elif name == "cycle":
            chosen = [m for m in MODE_ORDER if m in value]
            if len(chosen) < 2:
                raise ValueError(tr("Servono almeno due modalità", "At least two modes are needed"))
            self._write(aacp.C_CYCLE, sum(aacp.CYCLE_BITS[m] for m in chosen))
        elif name in ("stem_left", "stem_right"):
            if value not in STEM_ACTIONS:
                raise ValueError("action")
            stem = {**self.stem(), name[5:]: value}
            self.s.headsets.setdefault(self.host.peer or "", {})["stem"] = stem
            self.host._changed()
            self._apply_stem()
        elif name == "name":
            text = " ".join(str(value).split())[:32]
            if not text:
                raise ValueError("name")
            self.send(aacp.rename(text))
            self.info["name"] = text
            self.s.headsets.setdefault(self.host.peer or "", {})["name"] = text
            log.info("AirPods renamed")
            self.host._changed()
        else:
            raise ValueError("setting")

    # -- stem --------------------------------------------------------------------------
    def stem(self) -> dict[str, str]:
        saved = self.s.headsets.get(self.host.peer or "", {}).get("stem") or {}
        return {side: str(saved[side]) if saved.get(side) in STEM_ACTIONS else "mode"
                for side in ("left", "right")}

    def _apply_stem(self) -> None:
        """Both stems on "change mode": the AirPods do it alone, faster. Otherwise a long
        press is reported to us (raw gesture) and we do what was chosen."""
        custom = any(action != "mode" for action in self.stem().values())
        raw = self.controls.get(aacp.C_RAW_GESTURES, b"\x00")[0]
        if custom or raw & 8:
            self._write(aacp.C_RAW_GESTURES, raw & ~8 | (8 if custom else 0))

    def _on_stem(self, press: str, bud: str) -> None:
        log.info("AirPods: %s press on the %s stem", press, bud)
        if press != "long":
            return
        action = self.stem()[bud]
        if action == "mode":
            mode = self.next_mode()
            self.set_mode(mode)
        elif action == "mic":
            muted = self.host.hfp.toggle_mute()
            if self.host.on_notice is not None:
                self.host.on_notice(tr("Nessuna app sta usando il microfono", "No app is using the microphone")
                                    if muted is None else tr("Microfono silenziato", "Microphone muted")
                                    if muted else tr("Microfono riattivato", "Microphone on again"))
        elif action == "window" and self.on_window is not None:
            self.on_window()

    # -- microphone stream --------------------------------------------------------------
    @property
    def can_stream_mic(self) -> bool:
        return self.ready and self.s.airpods_hires_mic and getattr(self.host.lib, "has_eld", False)

    def start_mic(self, sink) -> None:
        self.mic_sink = sink
        self.send(aacp.MIC_START)
        value = self.controls.get(aacp.C_CONVERSATION)
        if value and value[0] == 1:            # our own voice on the call would lower the music
            self.conversation_was = True
            self.send(aacp.switch(aacp.C_CONVERSATION, False))

    def stop_mic(self) -> None:
        self.mic_sink = None
        try:
            self.send(aacp.MIC_STOP)
            if self.conversation_was:
                self.send(aacp.switch(aacp.C_CONVERSATION, True))
        except Exception as error:
            log.debug("microphone stop: %r", error)
        self.conversation_was = None

    # -- head motion -----------------------------------------------------------------------
    def update_motion(self) -> None:
        """Asks for the head motion only while the spatial audio follows the head."""
        wanted = self.ready and self.s.airpods_spatial == "head" and getattr(self.host.lib, "has_eld", False)
        running = self.motion_task is not None and not self.motion_task.done()
        if wanted and not running:
            self.motion_task = asyncio.get_running_loop().create_task(self._motion())
        elif not wanted and running and self.motion_task is not None:
            self.motion_task.cancel()

    def _services(self) -> tuple[int, ...]:
        if self.info.get("model_name") == "AirPods 5":
            return aacp.CMA_COMMAND, aacp.DEVMOTION6, aacp.ACTIVITY
        return aacp.DEVMOTION6, aacp.ACTIVITY, aacp.CMA_COMMAND

    def _ask_motion(self, service: int, interval_us: int) -> None:
        self.motion_seq += 1
        self.send(aacp.sensor_interval(service, interval_us, self.motion_seq))

    async def _motion(self) -> None:
        service = None
        try:
            for service in self._services():
                self.motion_count = 0
                self._ask_motion(service, 40_000)
                await asyncio.sleep(self.MOTION_WAIT_S)
                if self.motion_count:
                    log.info("AirPods: head motion from service %d, %.0f reports/s", service,
                             self.motion_count / self.MOTION_WAIT_S)
                    break
                self._ask_motion(service, 0)
            else:
                service = None
                log.warning("AirPods: no head motion from this model: spatial audio stays fixed")
                return
            self.motion_service = service
            last_log = time.monotonic()
            while True:
                await asyncio.sleep(1.0)
                now = time.monotonic()
                if now - self.motion_at > 2.0 and self.yaw != 0.0:   # no data: back to the front
                    self._set_yaw(0.0)
                if now - last_log >= 60.0:
                    last_log = now
                    log.info("AirPods: head %.0f degrees to the left, %d reports", self.yaw * 57.3,
                             self.motion_count)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.info("AirPods: head motion: %r", error)
        finally:
            self.motion_service = None
            self.reference = None
            self._set_yaw(0.0)
            if service is not None and self.channel is not None:
                try:
                    self._ask_motion(service, 0)
                except Exception:
                    pass

    def _on_motion(self, payload: bytes) -> None:
        motion = aacp.parse_motion(payload)
        if motion is None:
            return
        now = time.monotonic()
        self.motion_count += 1
        if self.reference is None or now - self.motion_at > 5.0:
            self.reference = motion.quaternion
        gap = min(0.2, now - self.motion_at)
        self.motion_at = now
        yaw = aacp.head_yaw(self.reference, motion.quaternion)
        # the front follows slowly (30 s): it absorbs the drift of the gyroscope, and whoever
        # stays turned gets the music in front again, as on an iPhone
        if abs(yaw) > 0.01:
            share = 1.0 - pow(2.718281828, -gap / 30.0)
            self.reference = _towards(self.reference, motion.quaternion, share)
        self._set_yaw(-yaw if self.s.airpods_spatial_invert else yaw)

    def _set_yaw(self, yaw: float) -> None:
        self.yaw = yaw
        self.host.set_head(yaw)

    def recenter(self) -> None:
        self.reference = None

    # -- jobs, status -----------------------------------------------------------------------
    def snapshot(self) -> dict | None:
        """For the dashboard; None when the connected headset is not from Apple."""
        if self.status == "off" or self.connection is None:
            return None
        c = self.controls
        numbers = {name: c[ident][0] for name, (ident, _l, _h) in aacp.NUMBERS.items() if ident in c}
        return {
            "status": self.status, "address": self.host.peer, "info": dict(self.info),
            "battery": {k: dict(v) for k, v in self.battery.items()}, "ear": dict(self.ear),
            "mode": self.mode, "modes": self.modes() if self.mode else [], "cycle": self.cycle(),
            "adaptive_level": c[aacp.C_ADAPTIVE_LEVEL][0] if aacp.C_ADAPTIVE_LEVEL in c else None,
            "switches": {name: c[ident][0] == 1 for name, ident in aacp.SWITCHES.items() if ident in c},
            "numbers": numbers, "stem": self.stem(),
            "mic_side": aacp.MIC_SIDES.get(c[aacp.C_MIC_SIDE][0], "auto") if aacp.C_MIC_SIDE in c else None,
            "can_stream_mic": self.ready and bool(getattr(self.host.lib, "has_eld", False)),
            "head": self.motion_service is not None, "yaw": round(self.yaw * 57.3),
        }

    def tray_battery(self) -> str:
        letters = (("left", tr("S", "L")), ("right", tr("D", "R")), ("case", tr("custodia", "case")))
        return " · ".join(f"{letter} {self.battery[k]['percent']}%" for k, letter in letters if k in self.battery)


def _towards(a, b, share: float):
    """Normalised step of `share` from quaternion a to b."""
    if sum(x * y for x, y in zip(a, b)) < 0:
        b = tuple(-x for x in b)
    q = tuple(x + (y - x) * share for x, y in zip(a, b))
    size = sum(x * x for x in q) ** 0.5 or 1.0
    return tuple(x / size for x in q)
