"""SonatinaHost (phase U1): Windows audio -> LDAC/SBC -> A2DP over a dedicated USB dongle.

Windows apps play to VB-CABLE ("CABLE Input"); this program captures "CABLE Output",
encodes with the Sonatina codecs (sonatina_codec.dll, same encoder code as the kernel
driver) and streams to the headset through a user-mode Bluetooth host (Bumble) that
drives a USB dongle bound to WinUSB. No kernel component of ours: Secure Boot stays on.

Usage (from this folder):
    python sonatina_host.py                      # LDAC to the configured headset
    python sonatina_host.py --codec sbc
    python sonatina_host.py --tone               # 1 kHz test tone instead of VB-CABLE
    python sonatina_host.py --list-devices       # audio capture devices
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
import sys
import time
from typing import Any

from bumble.a2dp import (
    A2DP_MPEG_2_4_AAC_CODEC_TYPE,
    A2DP_NON_A2DP_CODEC_TYPE,
    A2DP_SBC_CODEC_TYPE,
    SbcMediaCodecInformation,
    VendorSpecificMediaCodecInformation,
    make_audio_source_service_sdp_records,
)
from bumble.avdtp import (
    AVDTP_AUDIO_MEDIA_TYPE,
    AVDTP_DELAY_REPORTING_SERVICE_CATEGORY,
    MediaCodecCapabilities,
    find_avdtp_service_with_connection,
)
from bumble.avdtp import Protocol as AvdtpProtocol
from bumble.core import AdvertisingData, DeviceClass, PhysicalTransport
from bumble.device import Connection, Device, DeviceConfiguration
from bumble.pairing import PairingConfig

import sonatina_avrcp
import sonatina_hfp
import sonatina_l2cap
import sonatina_media
import sonatina_output
import sonatina_radio
import sonatina_winbt
import sonatina_lowlat
import sonatina_tidy
from sonatina_airpods import SPATIAL_MODES, AirPods
from sonatina_fallback import CodecFallback
from sonatina_common import (
    AAC_FRAME,
    AAC_LATM_OVERHEAD,
    APP_DIR,
    app_version,
    APTX_CODEC_ID,
    APTX_HD_CODEC_ID,
    APTX_HD_VENDOR_ID,
    APTX_VENDOR_ID,
    CHANNELS,
    CODEC_CHAIN,
    CODEC_NAMES,
    com_init,
    FRAME_BYTES,
    HERE,
    IPC_PATH,
    LDAC_CODEC_ID,
    LDAC_DELAY_MS,
    LDAC_EQMID,
    LDAC_KBPS,
    LDAC_VENDOR_ID,
    LOW_LATENCY_PACKET_MS,
    LOW_LATENCY_TARGET_MS,
    norm_addr,
    NORMAL_TARGET_MS,
    PUSH_SAMPLES,
    pushes_for,
    RATE,
    RTP_HEADER,
    SETTINGS_PATH,
    SSRC,
    tr,
    UI_ITALIAN,
    VENDOR_CODECS,
)
from sonatina_codecs import (
    aac_config,
    aac_sink_usable,
    AacEncoder,
    aptx_config,
    AptxEncoder,
    CodecLib,
    eq_gains,
    EQ_FREQS,
    EQ_PRESETS,
    Equalizer,
    ldac_config,
    LdacEncoder,
    MusicEffects,
    sbc_config,
    SbcEncoder,
)
from sonatina_settings import (
    load_settings,
    save_settings,
    SAVED_FIELDS,
    Settings,
)
from sonatina_audio import (
    CableCapture,
    EndpointVolume,
    find_capture_device,
    fix_default_output,
    LdacAdapter,
    QualityAdapter,
    LinkBacklog,
    MediaPump,
    not_silent,
    PcmRing,
    set_default_output,
    SILENCE,
    ToneSource,
)

log = logging.getLogger("sonatina")


# Kept importable as sonatina_host.<name> (tray, dashboard channel, tests).
REEXPORTED = (
    AAC_FRAME,
    AAC_LATM_OVERHEAD,
    APP_DIR,
    app_version,
    APTX_CODEC_ID,
    APTX_HD_CODEC_ID,
    APTX_HD_VENDOR_ID,
    APTX_VENDOR_ID,
    CHANNELS,
    CODEC_CHAIN,
    CODEC_NAMES,
    com_init,
    FRAME_BYTES,
    HERE,
    IPC_PATH,
    LDAC_CODEC_ID,
    LDAC_DELAY_MS,
    LDAC_EQMID,
    LDAC_KBPS,
    LDAC_VENDOR_ID,
    LOW_LATENCY_PACKET_MS,
    LOW_LATENCY_TARGET_MS,
    norm_addr,
    NORMAL_TARGET_MS,
    PUSH_SAMPLES,
    pushes_for,
    RATE,
    RTP_HEADER,
    SETTINGS_PATH,
    SSRC,
    tr,
    UI_ITALIAN,
    VENDOR_CODECS,
    aac_config,
    aac_sink_usable,
    AacEncoder,
    aptx_config,
    AptxEncoder,
    CodecLib,
    eq_gains,
    EQ_FREQS,
    EQ_PRESETS,
    Equalizer,
    ldac_config,
    LdacEncoder,
    sbc_config,
    SbcEncoder,
    load_settings,
    save_settings,
    SAVED_FIELDS,
    Settings,
    CableCapture,
    EndpointVolume,
    find_capture_device,
    fix_default_output,
    LdacAdapter,
    QualityAdapter,
    LinkBacklog,
    MediaPump,
    not_silent,
    PcmRing,
    set_default_output,
    SILENCE,
    ToneSource,
)


AUDIO_VIDEO_MAJOR_CLASS = 0x04


def connect_failure_reason(error: BaseException) -> str:
    """The HCI reason of a failed page (PAGE_TIMEOUT_ERROR: headphones off or busy)."""
    name = getattr(error, "error_name", "") or ""
    code = getattr(error, "error_code", None)
    if name:
        return name
    if isinstance(code, int):
        return f"0x{code:02X}"
    return type(error).__name__


class SonatinaHost:
    def __init__(self, settings: Settings, codec_lib: CodecLib | None = None) -> None:
        self.s = settings
        self.lib = codec_lib or CodecLib()
        self.ring = PcmRing()
        self.volume = EndpointVolume(self.lib, settings.volume_endpoint)
        self.remote = sonatina_avrcp.RemoteControl(self, sonatina_media.sessions())
        self.connection: Connection | None = None
        self.session_task: asyncio.Task | None = None
        self.pump: MediaPump | None = None
        self.state = "idle"
        self.peer: str | None = None          # address of the connected headset
        self.paired: set[str] = set()
        self.pairing_target: str | None = None
        self.pairing_done = asyncio.Event()
        self.pairing_done.set()
        self.discovering = False
        self.discovered: dict[str, str] = {}  # address -> name
        self.headset_delay_ms: float | None = None
        self.on_change = None                 # called after settings changed (save)
        self.ready = False                    # True once powered on and keys loaded
        self.stream = None                    # the A2DP stream (suspended during calls)
        self.codec_in_use: str | None = None  # key in CODEC_CHAIN of the running stream
        self.avdtp = None                     # AVDTP signalling of the connection (codec switch)
        self.mtu_holder = {"mtu": 679}
        self.switch_lock = asyncio.Lock()
        self.media_lock = asyncio.Lock()      # A2DP being restarted for the AirPods microphone
        self.ldac_quality_in_use: str | None = None
        self.hfp = sonatina_hfp.HfpGateway(self)
        self.output = sonatina_output.OutputSwitcher(self)
        self.radio = sonatina_radio.RadioMonitor(self)
        self.winlink = sonatina_winbt.WindowsLinkCheck()   # N2: headphones held by Windows
        self.lowlat = sonatina_lowlat.LowLatency(self)      # M3: live, per app
        self.eq = Equalizer(self.lib) if getattr(self.lib, "has_adaptive", False) else None   # M4
        self.windows_bt: bool | None = None   # Windows has its own Bluetooth radio (setup guide)
        self.capture = None                   # where Windows' audio comes from (amain)
        self.fallback = CodecFallback(self)   # 1.3.1: lighter codec when aptX breaks up
        self.fx = MusicEffects(self.lib) if getattr(self.lib, "has_gain", False) else None   # 1.4.0
        self.duck_at = 0.0
        self.airpods = AirPods(self)          # 1.4.0: control channel of the AirPods
        self.tidy: dict | None = None          # 1.3.1: what tidying the audio devices would do
        self.devnodes: list[dict] = []
        self.winlink.on_found = self._on_windows_holds
        self.on_notice = None                 # tray balloon (text)
        self.battery: int | None = None       # headset battery %, this connection
        self.battery_source: str | None = None
        self.battery_warned = 101             # lowest threshold already announced

    # -- settings ---------------------------------------------------------------
    def headset_name(self, address: str | None) -> str:
        if not address:
            return "-"
        return self.s.headsets.get(address, {}).get("name") or address

    def codec_for(self, address: str) -> tuple[str, str]:
        h = self.s.headsets.get(address, {})
        codec = self.fallback.codec_for(address) or h.get("codec", self.s.codec)
        return codec, h.get("ldac_quality", self.s.ldac_quality)

    def _changed_state(self) -> None:
        """Something the tray shows changed (it polls every second: nothing to do)."""

    def _changed(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change(self.s)
            except Exception as error:
                log.warning("saving settings failed: %r", error)

    async def refresh_paired(self) -> None:
        self.paired = set()
        if self.device.keystore is not None:
            for name, _keys in await self.device.keystore.get_all():
                self.paired.add(norm_addr(name))
        changed = False
        for address in self.paired:
            if address not in self.s.headsets:
                self.s.headsets[address] = {}
                changed = True
        if not self.s.address and self.paired:
            self.s.address = sorted(self.paired)[0]
            changed = True
        if changed:
            self._changed()

    async def after_power_on(self) -> None:
        """Connectable for paired headsets, never discoverable (nobody else can find us)."""
        await self.device.set_discoverable(False)
        await self.device.set_connectable(True)
        await self.refresh_paired()
        self.ready = True

    # -- device setup ---------------------------------------------------------
    @staticmethod
    def configure_device(device: Device) -> None:
        device.sdp_service_records = {
            0x00010001: make_audio_source_service_sdp_records(0x00010001),
            **sonatina_avrcp.sdp_records(0x00010002, 0x00010003),
        }
        device.pairing_config_factory = lambda connection: PairingConfig(mitm=False)

    def attach(self, device: Device) -> None:
        sonatina_l2cap.install()               # before any channel: Apple options (1.4.1)
        self.device = device
        self.configure_device(device)
        self.hfp.attach(device)
        self.remote.listen(device)
        device.on("connection", self._on_connection)

    def _on_connection(self, connection: Connection) -> None:
        if connection.transport != PhysicalTransport.BR_EDR:
            return
        peer = norm_addr(connection.peer_address)
        loop = asyncio.get_running_loop()
        known = peer in self.paired or peer == self.pairing_target or self.s.allow_unknown
        if not known or self.connection is not None:
            log.warning("refusing %s (%s)", peer, "busy" if known else "not paired")
            loop.create_task(connection.disconnect())
            return
        log.info("connected: %s %s (we are %s)", self.headset_name(peer), peer,
                 "CENTRAL" if connection.role == 0 else "PERIPHERAL")
        self.connection = connection
        self.peer = peer
        self.winlink.reset()
        connection.on("disconnection", self._on_disconnection)
        self.hfp.on_connected(connection)
        self.airpods.on_connected(connection)
        self.remote.start(connection)
        self.session_task = loop.create_task(self._session(connection, peer))

    def _on_windows_holds(self, address: str) -> None:
        if self.on_notice is not None:
            self.on_notice(tr(f"{self.headset_name(address)} sono collegate al Bluetooth di Windows: "
                              "scollegale da lì e si collegheranno a Sonatina",
                              f"{self.headset_name(address)} are connected to Windows' own Bluetooth: "
                              "disconnect them there and they will connect to Sonatina"))

    def _on_delay_report(self, delay: int) -> None:
        """AVDTP delay report, in 1/10 ms: the headset's own buffer + decoding."""
        self.headset_delay_ms = delay / 10
        log.info("headset delay %.1f ms", self.headset_delay_ms)

    def latency_ms(self) -> int | None:
        """Estimated delay from Windows to the ears (None while not streaming)."""
        if self.state != "streaming" or self.pump is None or self.pump.encoder is None:
            return None
        return self.pump.latency_ms() + int(self.headset_delay_ms or 0)

    # -- battery (1.2.0) ----------------------------------------------------------
    BATTERY_WARN = (15, 5)

    def on_battery(self, percent: int, source: str) -> None:
        """Battery level reported by the headset (HFP, or the AirPods themselves)."""
        if source != "airpods" and self.airpods.battery:
            return                         # one number for both AirPods, less precise
        percent = max(0, min(100, int(percent)))
        old = self.battery
        self.battery, self.battery_source = percent, source
        if old is None or abs(percent - old) >= 10 or percent <= 20 and percent != old:
            log.info("headset battery %d%% (%s)", percent, source)
        if self.peer:
            entry = self.s.headsets.setdefault(self.peer, {})
            if entry.get("battery") != percent:
                entry["battery"], entry["battery_at"] = percent, int(time.time())
                self._changed()
        if percent >= 25:
            self.battery_warned = 101      # charged again: warn again next time
        for level in self.BATTERY_WARN:
            if percent <= level < self.battery_warned:
                self.battery_warned = level
                if self.on_notice is not None:
                    self.on_notice(tr(f"Batteria delle cuffie al {percent}%", f"Headphone battery at {percent}%")
                                   + (f": {self.headset_name(self.peer)}" if self.peer else ""))
                break

    def battery_text(self) -> str:
        return "" if self.battery is None else tr(" · batteria ", " · battery ") + f"{self.battery}%"

    def _on_disconnection(self, reason) -> None:
        log.info("disconnected (reason 0x%02X)", reason)
        self.fallback.reset()
        self.battery = None
        self.battery_warned = 101
        self.connection = None
        self.peer = None
        self.state = "idle"
        self.stream = None
        self.avdtp = None
        self.codec_in_use = None
        self.ldac_quality_in_use = None
        self.hfp.on_disconnected()
        self.airpods.on_disconnected()
        self.remote.stop()
        if self.pump:
            asyncio.get_running_loop().create_task(self.pump.stop())
        if self.session_task and not self.session_task.done():
            self.session_task.cancel()

    async def _secure(self, connection: Connection) -> None:
        # Lesson from U0: encryption alone hangs on reconnect, authenticate first.
        if not connection.is_encrypted:
            try:
                await connection.authenticate()
            except Exception as error:  # the headset may already be authenticating
                log.debug("authenticate: %s", error)
            if not connection.is_encrypted:
                await connection.encrypt()

    async def _session(self, connection: Connection, peer: str) -> None:
        try:
            self.state = "securing"
            if peer == self.pairing_target:
                await self.pairing_done.wait()   # pair() authenticates this link
            await self._secure(connection)
            if not self.s.headsets.get(peer, {}).get("name"):
                try:
                    name = await asyncio.wait_for(connection.request_remote_name(), 5)
                    self.s.headsets.setdefault(peer, {})["name"] = name
                    self._changed()
                    log.info("headset name: %s", name)
                except Exception as error:
                    log.debug("remote name: %r", error)
            self.state = "negotiating"
            version = await find_avdtp_service_with_connection(connection) or (1, 3)
            protocol = await AvdtpProtocol.connect(connection, version)
            await protocol.discover_remote_endpoints()

            mtu_holder = self.mtu_holder = {"mtu": 679}
            self.avdtp = protocol
            codec, ldac_quality = self.codec_for(peer)
            log.info("headset codecs: %s", ", ".join(self._sink_names(protocol)) or "?")
            usable = [k for k in CODEC_CHAIN if self._choose(protocol, k, ldac_quality, mtu_holder) is not None]
            entry = self.s.headsets.setdefault(peer, {})
            if entry.get("codecs") != usable:      # remembered for the dashboard
                entry["codecs"] = usable
                self._changed()
            picked = self._pick(protocol, codec, ldac_quality)
            if picked is None:
                raise RuntimeError("no usable sink on the headset (not even SBC)")
            await self._open_stream(protocol, *picked, ldac_quality)
            self.state = "streaming"
            self.remote.on_streaming()
            self.airpods.on_streaming()
            self.hfp.start_slc()
            if self.s.address != peer:   # the headset in use becomes the active one
                self.s.address = peer
                self._changed()
            await asyncio.get_running_loop().create_future()  # until disconnection
        except asyncio.CancelledError:
            pass
        except Exception as error:
            log.error("session failed: %r", error)
            self.state = "error"
            try:
                await connection.disconnect()
            except Exception:
                pass

    def _pick(self, protocol, codec: str, ldac_quality: str):
        """(codec key, (sink, configuration, encoder factory)): `codec` or the next usable
        one down CODEC_CHAIN; None if the headset has none."""
        start = CODEC_CHAIN.index(codec) if codec in CODEC_CHAIN else 0
        for candidate in CODEC_CHAIN[start:]:
            choice = self._choose(protocol, candidate, ldac_quality, self.mtu_holder)
            if choice is not None:
                return candidate, choice
            log.info("%s not usable with this headset, trying the next codec", CODEC_NAMES[candidate])
        return None

    async def _open_stream(self, protocol, codec: str, choice, ldac_quality: str) -> None:
        """New local source + stream to `sink`, opened and started (state -> streaming)."""
        sink, config, make_encoder = choice
        delay_reporting = any(
            c.service_category == AVDTP_DELAY_REPORTING_SERVICE_CATEGORY for c in sink.capabilities)
        self.pump = MediaPump(self.ring, make_encoder, self.volume, self.jitter_target_ms())
        self.pump.adaptive = bool(self.s.ldac_adaptive)
        self.pump.eq = self.eq
        self.pump.fx = self.fx
        self._apply_eq()
        self.headset_delay_ms = None
        source = protocol.add_source(config, self.pump, delay_reporting)
        source.on("delay_report", self._on_delay_report)
        stream = await protocol.create_stream(source, sink)
        await stream.open()
        if stream.rtp_channel is not None:
            self.mtu_holder["mtu"] = stream.rtp_channel.peer_mtu
            log.info("media channel MTU %d", self.mtu_holder["mtu"])
        await stream.start()
        self.stream = stream
        self.codec_in_use = codec
        self.ldac_quality_in_use = ldac_quality

    async def switch_codec(self) -> bool:
        """Codec (or LDAC quality) change on the running connection, without dropping the
        link: AVDTP SUSPEND + CLOSE of the stream, then a new stream on the headset's other
        endpoint. Under a second of silence instead of a 5-10 s reconnection (N1, 1.3.0).
        False when it could not be done this way (the caller reconnects instead)."""
        from bumble.avdtp import State
        protocol, stream, peer = self.avdtp, self.stream, self.peer
        if (protocol is None or stream is None or peer is None or self.connection is None
                or self.state != "streaming" or self.hfp.in_call or self.media_lock.locked()):
            return False
        async with self.switch_lock:
            codec, quality = self.codec_for(peer)
            picked = self._pick(protocol, codec, quality)
            if picked is None:
                return False
            key, choice = picked
            if key == self.codec_in_use and key != "ldac":
                log.info("codec change: %s already in use", CODEC_NAMES[key])
                return True
            if key == "ldac" and self.codec_in_use == "ldac":
                return self._ldac_quality_live(choice, quality)
            started = time.perf_counter()
            old = CODEC_NAMES.get(self.codec_in_use or "", "?")
            self.output.expect_reconnect()        # headset buttons during the switch are not the user's
            self.state = "switching"
            # far away the radio needs seconds for what is already queued: no more audio,
            # let the queue go out, then the AVDTP commands behind it are not late
            # (2026-12-20 and 23: SUSPEND timed out at -47 dB)
            try:
                if self.pump is not None:
                    link = self.pump.link
                    await self.pump.stop()
                    for _ in range(20):
                        if link is None or not link.waiting():
                            break
                        await asyncio.sleep(0.1)
                if stream.state == State.STREAMING:
                    await asyncio.wait_for(stream.stop(), 8.0)
                await asyncio.wait_for(stream.close(), 8.0)
                self.stream = None
                try:
                    await asyncio.wait_for(self._open_stream(protocol, key, choice, quality), 8.0)
                except Exception as error:     # some headsets need a moment after CLOSE
                    log.info("codec change: headset not ready (%r), retrying", error)
                    await asyncio.sleep(0.5)
                    await asyncio.wait_for(self._open_stream(protocol, key, choice, quality), 8.0)
            except Exception as error:
                log.warning("codec change on the running link failed (%r): reconnecting", error)
                self.state = "error"
                self.fallback.hold()               # the codec we were moving to stays chosen
                try:
                    if self.connection is not None:
                        await self.connection.disconnect()
                except Exception:
                    pass
                return True                        # the reconnection applies the new codec
            self.state = "streaming"
            log.info("codec changed without reconnecting: %s -> %s in %.1f s", old,
                     CODEC_NAMES[key], time.perf_counter() - started)
            self._changed()
            return True

    def _ldac_quality_live(self, choice, quality: str) -> bool:
        """LDAC quality changed: the encoder switches in place, not even a gap."""
        pump = self.pump
        encoder = pump.encoder if pump is not None else None
        if encoder is None or not hasattr(encoder, "set_eqmid"):
            return False
        eqmid = LDAC_EQMID.get(quality, 1)
        pump.make_encoder = choice[2]             # used again after a call (resume)
        if pump.adapter is not None:
            pump.adapter.set_ceiling(eqmid, time.perf_counter())
        else:
            encoder.set_eqmid(eqmid)
        self.ldac_quality_in_use = quality
        log.info("LDAC quality changed in place: %d kbit/s", encoder.kbps)
        return True

    def _choose(self, protocol, codec: str, ldac_quality: str, mtu_holder: dict):
        """(sink, configuration, encoder factory) for `codec`, or None if not usable."""
        mtu = lambda: mtu_holder["mtu"]  # noqa: E731 - known only once the stream is open
        if codec == "ldac":
            sink = protocol.find_remote_sink_by_codec(
                AVDTP_AUDIO_MEDIA_TYPE, A2DP_NON_A2DP_CODEC_TYPE, LDAC_VENDOR_ID, LDAC_CODEC_ID)
            if sink is None:
                return None
            eqmid = LDAC_EQMID.get(ldac_quality, 1)
            return sink, ldac_config(), lambda: LdacEncoder(self.lib, eqmid, mtu())
        if codec in ("aptx_hd", "aptx"):
            hd = codec == "aptx_hd"
            vendor, codec_id = (APTX_HD_VENDOR_ID, APTX_HD_CODEC_ID) if hd else (APTX_VENDOR_ID,
                                                                                APTX_CODEC_ID)
            sink = protocol.find_remote_sink_by_codec(
                AVDTP_AUDIO_MEDIA_TYPE, A2DP_NON_A2DP_CODEC_TYPE, vendor, codec_id)
            info = self._codec_info(sink)
            value = bytes(getattr(info, "value", b"") or b"")
            if sink is None or not self.lib.has_aptx:
                return None
            if value and (value[0] & 0x12) != 0x12:   # 48 kHz + stereo
                log.info("%s sink without 48 kHz stereo (0x%02X)", CODEC_NAMES[codec], value[0])
                return None
            cap = self.max_packet_ms()
            return sink, aptx_config(hd), lambda: AptxEncoder(self.lib, hd, mtu(), cap)
        if codec == "aac":
            sink = protocol.find_remote_sink_by_codec(AVDTP_AUDIO_MEDIA_TYPE,
                                                      A2DP_MPEG_2_4_AAC_CODEC_TYPE)
            info = self._codec_info(sink)
            if sink is None or not aac_sink_usable(info) or not self.lib.has_aac:
                return None
            config = aac_config(info, self.s.aac_bitrate)
            log.info("AAC limits of the headset: %s kbit/s", (info.bitrate or 0) // 1000 or "?")
            bitrate = config.media_codec_information.bitrate
            return sink, config, lambda: AacEncoder(self.lib, bitrate, mtu())
        sink = protocol.find_remote_sink_by_codec(AVDTP_AUDIO_MEDIA_TYPE, A2DP_SBC_CODEC_TYPE)
        if sink is None:
            return None
        info = self._codec_info(sink)
        remote_max = info.maximum_bitpool_value if isinstance(info, SbcMediaCodecInformation) else 53
        bitpool = max(2, min(self.s.sbc_max_bitpool, remote_max))
        cap = self.max_packet_ms()
        return sink, sbc_config(bitpool), lambda: SbcEncoder(self.lib, bitpool, mtu(), cap)

    async def suspend_media(self) -> None:
        """A2DP off for a call (AVDTP SUSPEND): the headset can only do one at a time."""
        from bumble.avdtp import State
        stream = self.stream
        if stream is not None and stream.state == State.STREAMING:
            try:
                await asyncio.wait_for(stream.stop(), 3.0)
            except Exception as error:
                log.debug("A2DP suspend: %r", error)
        if self.pump is not None:
            await self.pump.stop()

    async def resume_media(self) -> None:
        from bumble.avdtp import State
        stream = self.stream
        if self.connection is None or stream is None:
            return
        if stream.state == State.STREAMING:
            if self.pump is not None and self.pump.task is None and stream.rtp_channel is not None:
                await self.pump.start(stream.rtp_channel)
            return
        try:
            await asyncio.wait_for(stream.start(), 5.0)
            log.info("A2DP resumed")
        except Exception as error:
            log.warning("A2DP resume failed (%r): reconnecting", error)
            try:
                await self.connection.disconnect()
            except Exception:
                pass

    async def restart_media(self) -> None:
        """A short A2DP stop and start: the AirPods change audio session (with or without
        their microphone) only when the music starts again."""
        if self.connection is None or self.state != "streaming":
            return
        async with self.media_lock:
            self.output.expect_reconnect()      # a PAUSE from the headset now is not the user's
            await self.suspend_media()
            await asyncio.sleep(0.1)
            await self.resume_media()

    # -- AirPods (1.4.0) -----------------------------------------------------------
    def apply_spatial(self) -> None:
        if self.fx is None:
            return
        on = self.s.airpods_spatial != "off" and self.airpods.ready
        yaw = self.airpods.yaw if self.s.airpods_spatial == "head" else 0.0
        self.fx.set_spatial(on, yaw, max(0, min(100, int(self.s.airpods_spatial_room))) / 100)

    def set_head(self, yaw: float) -> None:
        if self.fx is not None and self.fx.spatial:
            self.fx.set_spatial(True, yaw, max(0, min(100, int(self.s.airpods_spatial_room))) / 100)

    def set_duck(self, gain: float) -> None:
        """Conversation awareness: 1.0 = the music as it was."""
        if self.fx is None or gain == self.fx.want:
            return
        log.info("conversation: music at %.0f%%", gain * 100)
        self.fx.duck(gain)
        self.duck_at = time.monotonic()

    async def airpods_set(self, name: str, value) -> None:
        """A setting of the AirPods page: Sonatina's own ones first, then the AirPods'."""
        a = self.airpods
        if name == "spatial":
            if value not in SPATIAL_MODES:
                raise ValueError("spatial")
            self.s.airpods_spatial = value
            self._changed()
            log.info("spatial audio: %s", value)
        elif name == "spatial_room":
            self.s.airpods_spatial_room = max(0, min(100, int(value)))
            self._changed()
        elif name == "recenter":
            a.recenter()
            return
        elif name == "ear_detection":           # ours, and the sensor if they let us
            self.s.airpods_ear_pause = bool(value)
            self._changed()
            if name in (a.snapshot() or {}).get("switches", {}):
                await a.set(name, value)
            return
        else:
            await a.set(name, value)
            return
        self.apply_spatial()
        a.update_motion()

    def max_packet_ms(self) -> int:
        """Audio waits until its packet is full: smaller packets in low-latency mode."""
        return LOW_LATENCY_PACKET_MS if self.lowlat.active else 0

    def jitter_target_ms(self) -> int:
        return LOW_LATENCY_TARGET_MS if self.lowlat.active else NORMAL_TARGET_MS

    def apply_low_latency(self) -> None:
        """Low latency turned on or off while playing: the jitter buffer moves to the new
        target through the clock servo (a few seconds, no gap, no reconnection)."""
        pump = self.pump
        if pump is None:
            return
        target = self.jitter_target_ms()
        if not self.lowlat.active:
            target = max(target, pump.target_ms)   # keep what late audio already taught it
        pump.set_target(target)

    def headphones_connected(self) -> bool:
        """For the loopback keep-alive (any thread: reads one attribute)."""
        return self.state in ("streaming", "switching")

    async def reopen_capture(self) -> None:
        old = self.capture
        if old is None or self.s.tone:
            return
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, old.stop)
        new = await loop.run_in_executor(None, open_capture, self.s, self.ring,
                                         self.headphones_connected)
        new.start()
        self.capture = new
        log.info("capture now: %s", capture_kind(new))
        self._changed()

    async def refresh_tidy(self, with_devices: bool = False, log_inventory: bool = False) -> None:
        """The tidy plan for the banner (1.3.1); Device Manager only when asked (slow)."""
        loop = asyncio.get_running_loop()
        try:
            eps = await loop.run_in_executor(None, sonatina_tidy.list_endpoints)
            if with_devices:
                self.devnodes = await loop.run_in_executor(None, sonatina_tidy.list_devnodes)
        except Exception as error:
            log.debug("tidy check: %r", error)
            return
        if log_inventory:
            log.info("audio devices: %s", sonatina_tidy.inventory_line(eps, self.devnodes))
        plan = sonatina_tidy.make_plan(eps, self.devnodes, capture_kind(self.capture) == "loopback")
        tidy = {"actions": plan.labels()}
        if tidy != self.tidy:
            self.tidy = tidy
            self._changed_state()

    async def watch_tidy(self) -> None:
        if sys.platform != "win32":
            return
        await asyncio.sleep(5.0)
        await self.refresh_tidy(with_devices=True, log_inventory=True)
        while True:
            await asyncio.sleep(60.0)
            await self.refresh_tidy()

    async def tidy_audio(self) -> bool:
        """UAC prompt, then Sonatina.exe --tidy-audio; the plan is checked again after."""
        loopback = capture_kind(self.capture) == "loopback"
        ok = await asyncio.get_running_loop().run_in_executor(None, sonatina_tidy.run_elevated, loopback)
        await asyncio.sleep(2.0)
        await self.refresh_tidy(with_devices=True, log_inventory=True)
        return ok

    async def check_windows_bt(self) -> None:
        try:
            self.windows_bt = await asyncio.to_thread(sonatina_winbt.windows_has_bluetooth)
        except Exception as error:
            log.debug("Windows Bluetooth check: %r", error)

    # -- equalizer (M4) -----------------------------------------------------------
    def _apply_eq(self) -> None:
        if self.eq is None:
            return
        entry = self.s.headsets.get(self.peer or self.s.address or "", {}).get("eq")
        gains = eq_gains(entry)
        if gains != self.eq.gains:
            self.eq.set(gains)
            log.info("equalizer: %s", "off" if not any(gains) else
                     f"{(entry or {}).get('preset')} {gains} (preamp {self.eq.preamp_db} dB)")

    async def set_eq(self, address: str, on: bool | None = None, preset: str | None = None,
                     custom: list | None = None) -> None:
        """Remembered per headset; applied at once when it is the one playing."""
        entry = self.s.headsets.setdefault(norm_addr(address), {})
        eq: dict[str, Any] = dict(entry.get("eq") or {"on": False, "preset": "flat", "custom": [0] * len(EQ_FREQS)})
        if on is not None:
            eq["on"] = bool(on)
        if preset is not None:
            if preset != "custom" and preset not in EQ_PRESETS:
                raise ValueError("preset")
            if preset == "custom" and not any(eq.get("custom") or []) and eq.get("preset") in EQ_PRESETS:
                eq["custom"] = list(EQ_PRESETS[eq["preset"]])   # start from what was playing
            eq["preset"] = preset
        if custom is not None:
            eq["custom"] = eq_gains({"on": True, "preset": "custom", "custom": custom})
        entry["eq"] = eq
        self._changed()
        if norm_addr(address) == (self.peer or self.s.address):
            self._apply_eq()

    async def set_low_latency(self, mode: str, apps: list[str] | None = None) -> None:
        if mode not in sonatina_lowlat.MODES:
            raise ValueError("mode")
        self.s.low_latency_mode = mode
        self.s.low_latency = mode == "on"              # 1.2 settings, tray tick
        if apps is not None:
            seen, clean = set(), []
            for a in apps:
                a = str(a).strip()
                if a and a.lower() not in seen:
                    seen.add(a.lower())
                    clean.append(a)
            self.s.low_latency_apps = clean[:20]
        self._changed()
        await self.lowlat.update()

    @staticmethod
    def _sink_names(protocol) -> list[str]:
        """Codecs the headset offers, for the log (helps when adding headsets)."""
        names = []
        for endpoint in protocol.remote_endpoints.values():
            for cap in endpoint.capabilities:
                if not isinstance(cap, MediaCodecCapabilities):
                    continue
                info = cap.media_codec_information
                if cap.media_codec_type == A2DP_SBC_CODEC_TYPE:
                    names.append("SBC")
                elif cap.media_codec_type == A2DP_MPEG_2_4_AAC_CODEC_TYPE:
                    names.append("AAC")
                elif isinstance(info, VendorSpecificMediaCodecInformation):
                    key = (info.vendor_id, info.codec_id)
                    names.append(VENDOR_CODECS.get(key, f"vendor 0x{key[0]:04X}/0x{key[1]:04X}"))
                else:
                    names.append(f"type 0x{cap.media_codec_type:02X}")
        return names

    @staticmethod
    def _codec_info(sink) -> Any:
        if sink is None:
            return None
        for cap in sink.capabilities:
            if isinstance(cap, MediaCodecCapabilities):
                return cap.media_codec_information
        return None

    # -- connection management -------------------------------------------------
    # Pause between two calls to the headset. A call lasts 5 s, and one that is on when the
    # headset comes out of its case finds it, so this is the longest wait. It grew to 20 s
    # until 1.4.3: AirPods never call us, and seemed to need the window (2026-12-28). Not 0:
    # other headsets call us, and the adapter hears them in the pauses.
    RETRY_FIRST_S, RETRY_MAX_S = 3.0, 4.0

    async def keep_connected(self) -> None:
        """Wait a little for a headset to connect to us, then page the preferred one;
        retry forever. Any paired headset that connects by itself is accepted too."""
        await asyncio.sleep(3)
        backoff = self.RETRY_FIRST_S
        failures = 0
        next_summary = 0.0
        while True:
            busy = self.discovering or self.pairing_target is not None
            if self.connection is None and self.s.address and not busy:
                # the first attempts in full, then one line every 5 minutes (2026-11-22:
                # 200 identical lines in 17 minutes said nothing about the cause)
                verbose = failures < 4
                try:
                    if verbose:
                        log.info("connecting to %s ...", self.headset_name(self.s.address))
                    await self.device.connect(self.s.address, transport=PhysicalTransport.BR_EDR)
                    backoff = self.RETRY_FIRST_S
                    failures = 0
                except Exception as error:
                    failures += 1
                    reason = connect_failure_reason(error)
                    now = time.monotonic()
                    if verbose:
                        log.info("connect failed (%s), retry in %.0f s", reason, backoff)
                        next_summary = now + 300.0
                    elif now >= next_summary:
                        next_summary = now + 300.0
                        log.info("still not connected to %s: %d attempts, last %s%s",
                                 self.headset_name(self.s.address), failures, reason,
                                 " (headphones off or connected to another device?)"
                                 if "TIMEOUT" in reason.upper() else "")
                    backoff = min(backoff * 1.5, self.RETRY_MAX_S)
                    if self.s.bt_conflict_check:
                        try:
                            await self.winlink.after_failure(self.s.address, failures,
                                                             "TIMEOUT" in reason.upper())
                        except Exception as check_error:
                            log.debug("Windows link check: %r", check_error)
            elif self.connection is not None:
                failures = 0
            await asyncio.sleep(backoff if self.connection is None else 2.0)

    # -- headset management (called from the tray) ------------------------------
    async def discover(self, seconds: float = 12.0) -> dict[str, str]:
        """Looks for headsets in pairing mode (Audio/Video class of device)."""
        self.discovering = True
        self.discovered = {}
        unnamed: list = []

        def on_result(address, class_of_device, data, rssi) -> None:
            _services, major, _minor = DeviceClass.split_class_of_device(class_of_device)
            if major != AUDIO_VIDEO_MAJOR_CLASS:
                return
            key = norm_addr(address)
            name = None
            try:
                name = data.get(AdvertisingData.COMPLETE_LOCAL_NAME) or data.get(
                    AdvertisingData.SHORTENED_LOCAL_NAME)
            except Exception:
                pass
            if key not in self.discovered:
                log.info("found %s %s", name or "?", key)
                if not name:
                    unnamed.append(address)
            self.discovered[key] = str(name) if name else self.discovered.get(key, key)

        self.device.on("inquiry_result", on_result)
        try:
            await self.device.start_discovery(auto_restart=False)
            await asyncio.sleep(seconds)
            await self.device.stop_discovery()
            for address in unnamed:
                try:
                    name = await asyncio.wait_for(self.device.request_remote_name(address), 5)
                    self.discovered[norm_addr(address)] = name
                except Exception:
                    pass
        finally:
            self.device.remove_listener("inquiry_result", on_result)
            self.discovering = False
        return dict(self.discovered)

    async def pair(self, address: str, name: str | None = None) -> bool:
        address = norm_addr(address)
        self.pairing_target = address
        self.pairing_done.clear()
        try:
            if self.connection is not None:
                self.output.expect_reconnect()
                await self.connection.disconnect()
                await asyncio.sleep(1)
            log.info("pairing with %s %s ...", name or "?", address)
            connection = await self.device.connect(address, transport=PhysicalTransport.BR_EDR)
            await connection.authenticate()
            if not connection.is_encrypted:
                await connection.encrypt()
            await self.refresh_paired()
            entry = self.s.headsets.setdefault(address, {})
            if name:
                entry["name"] = name
            self.s.address = address
            self._changed()
            log.info("paired with %s", self.headset_name(address))
            return True
        except Exception as error:
            log.error("pairing with %s failed: %r", address, error)
            return False
        finally:
            self.pairing_target = None
            self.pairing_done.set()

    async def select(self, address: str) -> None:
        """Makes `address` the preferred headset and switches to it."""
        address = norm_addr(address)
        self.s.address = address
        self._changed()
        if self.connection is not None and self.peer != address:
            self.output.expect_reconnect()
            await self.connection.disconnect()

    async def set_codec(self, address: str, codec: str, ldac_quality: str | None = None) -> None:
        entry = self.s.headsets.setdefault(norm_addr(address), {})
        entry["codec"] = codec
        if ldac_quality:
            entry["ldac_quality"] = ldac_quality
        self.fallback.override = None             # the user's choice wins over the fallback
        self._changed()
        if self.connection is not None and self.peer == norm_addr(address):
            if self.hfp.in_call:
                log.info("codec change applied after the call")
                return
            if self.s.codec_switch_live and await self.switch_codec():
                return
            self.output.expect_reconnect()
            await self.connection.disconnect()   # renegotiates with the new codec

    async def set_hfp_mode(self, mode: str) -> bool:
        """Returns True when the Bluetooth host must restart (HFP turned on or off)."""
        old = self.s.hfp_mode
        self.s.hfp_mode = mode
        self._changed()
        self.hfp.dismissed = False
        self.hfp.sco_failures = 0
        if mode == "auto" and self.hfp.in_call:
            pass   # the watcher decides at its next poll
        return (old == "off") != (mode == "off")

    async def set_option(self, name: str, value: bool) -> None:
        """absolute_volume and hfp_battery need a reconnection to take effect, the others not."""
        setattr(self.s, name, value)
        if name == "hfp_msbc" and value:   # asked again: give mSBC another chance everywhere
            for entry in self.s.headsets.values():
                entry.pop("msbc_broken", None)
        self._changed()
        if name == "ldac_adaptive" and self.pump is not None:
            self.pump.adaptive = bool(value)        # live, no reconnection
        if name == "auto_output" and value:
            self.output.option_changed()
        if name == "airpods_controls":
            await self.airpods.option_changed()
        if name == "airpods_duck" and not value:
            self.set_duck(1.0)
        if name == "airpods_hires_mic":
            self.hfp.eld_failures = self.hfp.eld_stalls = 0
            if not value and self.hfp.codec == "eld":
                await self.hfp.leave_call()          # the hands-free profile takes over
        if name == "airpods_spatial_invert":
            self.airpods.recenter()
        if name == "wifi_avoid":
            self.radio.option_changed()
        if name == "capture_loopback":              # 1.3.1: swapped while running
            await self.reopen_capture()
            return
        if name == "low_latency":                   # live since 1.3.0 (M3)
            await self.set_low_latency("on" if value else "off")
            return
        if name in ("absolute_volume", "hfp_battery") and self.connection is not None:
            self.output.expect_reconnect()
            await self.connection.disconnect()

    async def set_fallback_output(self, endpoint_id: str) -> None:
        """The output for when the headphones are off ("" = automatic)."""
        name = ""
        if endpoint_id:
            match = [e for e in self.output.outputs if e.id == endpoint_id]
            if not match:
                raise ValueError("unknown output")
            name = match[0].name
        self.s.fallback_output, self.s.fallback_output_name = endpoint_id, name
        self._changed()
        log.info("output when the headphones are off: %s", name or "automatic")
        if self.connection is None:
            self.output.option_changed()

    async def set_mic_denoise(self, mode: str) -> None:
        """Noise reduction of the headset microphone: off | normal | strong (live)."""
        if mode not in ("off", "normal", "strong"):
            raise ValueError("mode")
        self.s.mic_denoise = mode
        self._changed()
        log.info("microphone noise reduction: %s", mode)

    async def set_wifi_channel(self, channel: int) -> None:
        """Wi-Fi channel to keep Bluetooth away from, chosen by hand (0 = automatic)."""
        self.s.wifi_channel = max(0, min(14, int(channel)))
        self._changed()
        self.radio.option_changed()

    async def forget(self, address: str) -> None:
        address = norm_addr(address)
        if self.connection is not None and self.peer == address:
            await self.connection.disconnect()
        if self.device.keystore is not None:
            for name, _keys in await self.device.keystore.get_all():
                if norm_addr(name) == address:
                    await self.device.keystore.delete(name)
        self.s.headsets.pop(address, None)
        if self.s.address == address:
            self.s.address = ""
        await self.refresh_paired()
        self._changed()
        log.info("forgot %s", address)

    def audio_age(self) -> float:
        """Seconds since non-silent audio was streamed (AVRCP play/pause logic)."""
        if self.pump is None or not self.pump.last_audio:
            return 1e9
        return time.perf_counter() - self.pump.last_audio

    async def follow_volume(self) -> None:
        while True:
            self.volume.poll()
            self.remote.on_windows_volume()
            if self.fx is not None and self.fx.want < 1.0 and time.monotonic() - self.duck_at > 60.0:
                self.set_duck(1.0)               # the "talking is over" message got lost
            await asyncio.sleep(0.1)

    def snapshot(self) -> dict:
        """Everything the dashboard shows, as plain JSON values. Called from the dashboard
        channel's thread: only reads."""
        p = self.pump
        enc = p.encoder if p is not None else None
        hf = self.hfp
        audio = hf.audio
        headsets = []
        for address in sorted(set(self.paired) | set(self.s.headsets)):
            h = self.s.headsets.get(address, {})
            codec, quality = self.codec_for(address)
            headsets.append({
                "address": address, "name": self.headset_name(address), "codec": codec,
                "ldac_quality": quality, "supported": list(h.get("codecs", [])),
                "preferred": address == self.s.address, "connected": address == self.peer,
                "paired": address in self.paired, "msbc_broken": bool(h.get("msbc_broken")),
                "battery": h.get("battery"), "battery_at": h.get("battery_at"),
                "apple": bool(h.get("apple")), "airpods": h.get("airpods"),
                "eq": {"on": bool((h.get("eq") or {}).get("on")),
                       "preset": (h.get("eq") or {}).get("preset", "flat"),
                       "custom": list((h.get("eq") or {}).get("custom") or [0] * len(EQ_FREQS))}})
        last = self.volume.last
        apps = []
        if hf.watcher is not None:
            ignored = getattr(hf.watcher, "IGNORED", ())
            apps = [a for a in getattr(hf.watcher, "last_apps", ()) if a.lower() not in ignored]
        return {
            "state": self.state,
            "transport": self.s.transport,
            "summary": self.summary(),
            "peer": self.peer,
            "headsets": headsets,
            "discovering": self.discovering,
            "found": [{"address": a, "name": n} for a, n in sorted(self.discovered.items())
                      if a not in self.paired],
            "pairing": self.pairing_target,
            "stream": None if enc is None else {
                "codec": self.codec_in_use, "name": enc.name, "kbps": enc.kbps,
                "levels": list(getattr(enc, "levels", ()) or ()),
                "level": getattr(enc, "level", 0),
                "ceiling": (self.pump.adapter.ceiling if self.pump is not None
                            and self.pump.adapter is not None else getattr(enc, "level", 0)),
                "latency_ms": self.latency_ms(), "headset_delay_ms": self.headset_delay_ms},
            "volume": {"percent": last[1] if last else None, "muted": bool(last and last[0]),
                       "absolute": bool(getattr(self.remote, "absolute", False))},
            "options": {k: bool(getattr(self.s, k)) for k in
                        ("absolute_volume", "low_latency", "media_keys", "hfp_msbc", "ldac_adaptive",
                         "auto_output", "pause_on_disconnect", "wifi_avoid", "hfp_battery",
                         "mic_agc", "mic_gate", "codec_switch_live", "bt_conflict_check",
                         "cable_rename_hint", "setup_done", "capture_loopback",
                         "codec_fallback", "airpods_controls", "airpods_ear_pause", "airpods_duck",
                         "airpods_hires_mic", "airpods_spatial_invert")},
            "airpods": self.airpods.snapshot(),
            "spatial": {"mode": self.s.airpods_spatial, "room": self.s.airpods_spatial_room,
                        "active": bool(self.fx is not None and self.fx.spatial)},
            "output": self.output.snapshot(),
            "low_latency": self.lowlat.snapshot(),
            "fallback": self.fallback.snapshot(),
            "tidy": self.tidy,
            "setup": {"done": bool(self.s.setup_done), "windows_bt": self.windows_bt},
            "capture": None if self.capture is None else {
                "kind": capture_kind(self.capture), "name": getattr(self.capture, "name", None)},
            "eq": None if self.eq is None else {
                "freqs": list(EQ_FREQS), "presets": EQ_PRESETS, "gains": self.eq.gains,
                "preamp_db": self.eq.preamp_db},
            "conflict": None if not (self.winlink.conflict and self.winlink.conflict == self.s.address
                                     and self.s.bt_conflict_check) else {
                "address": self.winlink.conflict, "name": self.headset_name(self.winlink.conflict)},
            "battery": None if self.battery is None else {"percent": self.battery, "source": self.battery_source},
            "radio": self.radio.snapshot(),
            "mic": {"mode": self.s.hfp_mode, "msbc": bool(self.s.hfp_msbc), "cable": hf.mic_key,
                    "ready": hf.ready or hf.eld_ready, "muted": hf.muted, "in_call": hf.in_call, "codec": hf.codec, "apps": apps,
                    "dismissed": hf.dismissed, "level": round(audio.level, 3) if audio else 0.0,
                    "frames_ok": audio.frames_ok if audio else 0,
                    "frames_lost": audio.frames_lost if audio else 0,
                    "voice": {"available": bool(getattr(self.lib, "has_voice", False)),
                              "denoise": self.s.mic_denoise, "agc": bool(self.s.mic_agc),
                              "gate": bool(self.s.mic_gate),
                              "level_in": round(audio.level_in, 3) if audio else 0.0,
                              "vad": round(audio.vad, 2) if audio else 0.0,
                              "gain_db": round(audio.agc_db, 1) if audio else None},
                    "status": hf.status_line()},
            "link": {"ring_ms": self.ring.level_ms(), "underruns": self.ring.underruns,
                     "target_ms": p.target_ms if p else None,
                     "margin_ms": None if p is None or p.margin_ms is None else round(p.margin_ms, 1),
                     "rate_ppm": round((p.rate - 1) * 1e6) if p else None,
                     "packets": p.packets if p else 0,
                     "radio_dropped": p.radio_dropped if p else 0,
                     "call": audio.stats() if audio else None},
        }

    def stats_line(self) -> str:
        p = self.pump
        return (f"[{self.state}] ring={self.ring.level_ms()} ms underruns={self.ring.underruns} "
                f"dropped={self.ring.dropped // FRAME_BYTES} smp"
                + (f" packets={p.packets} skips={p.skips} radio_dropped={p.radio_dropped}"
                   f" max_late={p.max_late_ms:.1f} ms"
                   f" margin={p.margin_ms if p.margin_ms is None else round(p.margin_ms, 1)} ms"
                   f" target={p.target_ms} ms rate={(p.rate - 1) * 1e6:+.0f} ppm"
                   f" latency={self.latency_ms()} ms" if p else "")
                + self.radio.stats()
                + (f" call: {self.hfp.audio.stats()}" if self.hfp.audio is not None else ""))

    def summary(self) -> str:
        """One line for the tray tooltip."""
        p = self.pump
        if self.hfp.voice_link:
            return f"{self.headset_name(self.peer)}: {self.hfp.summary()}{self.battery_text()}"
        if self.state == "streaming" and p is not None and p.encoder is not None:
            vol = "" if self.volume.last is None else (
                tr(" · muto", " · muted") if self.volume.last[0] else f" · vol {self.volume.last[1]}%")
            if self.remote.absolute and vol:
                vol += tr(" (cuffie)", " (headset)")
            latency = self.latency_ms()
            if latency is not None and self.headset_delay_ms is not None:
                vol += tr(" · ritardo ~", " · delay ~") + f"{latency} ms"
            if self.radio.level == "weak":
                vol += tr(" · segnale debole", " · weak signal")
            vol += self.battery_text()
            if self.hfp.in_call:
                vol += tr(" · microfono HD", " · HD microphone")
            return f"{self.headset_name(self.peer)}: {p.encoder.name} {p.encoder.kbps} kbit/s{vol}"
        if self.discovering:
            return tr("Sonatina: ricerca cuffie...", "Sonatina: looking for headphones...")
        if self.pairing_target:
            return tr("Sonatina: abbinamento con ", "Sonatina: pairing with ") + \
                f"{self.headset_name(self.pairing_target)}..."
        return {"idle": tr("Sonatina: in attesa delle cuffie", "Sonatina: waiting for the headphones"),
                "securing": tr("Sonatina: connessione...", "Sonatina: connecting..."),
                "negotiating": tr("Sonatina: connessione...", "Sonatina: connecting..."),
                "switching": tr("Sonatina: cambio codec...", "Sonatina: changing codec..."),
                "error": tr("Sonatina: errore (vedi log)", "Sonatina: error (see the log)"),
                }.get(self.state, f"Sonatina: {self.state}")

    async def print_stats(self, interval: float = 5.0, to_log: bool = False) -> None:
        last = None
        while True:
            await asyncio.sleep(interval)
            line = self.stats_line()
            if to_log:
                if line != last:
                    log.info("%s", line)
                last = line
            else:
                print(line, flush=True)


# ----------------------------------------------------------------------------- robustness
class SystemResumed(Exception):
    """The PC slept: USB, the radio link and WASAPI streams are stale. Start over."""


async def watch_suspend(interval: float = 2.0, gap: float = 10.0) -> None:
    """A 2 s sleep that takes more than 10 s means the PC was suspended (monotonic time
    keeps counting during sleep on Windows) or the process was frozen."""
    while True:
        t0 = time.monotonic()
        await asyncio.sleep(interval)
        elapsed = time.monotonic() - t0
        if elapsed > gap:
            raise SystemResumed(f"{elapsed:.0f} s")


def open_capture(settings: Settings, ring, active=None):
    """Where the audio of Windows comes from. 1.3.1: a loopback of the cable's playback
    end (no microphone icon in the taskbar); recording "CABLE Output" stays as the
    fallback and as the choice of whoever turns capture_loopback off."""
    if settings.tone:
        return ToneSource(ring)
    if settings.capture_loopback and sys.platform == "win32":
        try:
            from sonatina_loopback import LoopbackCapture
            return LoopbackCapture(ring, settings.volume_endpoint, active)
        except Exception as error:
            log.warning("loopback capture not available (%r): recording %s as before "
                        "(Windows shows the microphone in use)", error, settings.capture)
    try:
        return CableCapture(ring, settings.capture)
    except Exception as error:
        if sys.platform != "win32":
            raise
        # tidied away when the loopback worked (1.3.1): show it again and retry
        log.warning("%s not available (%r): showing it again", settings.capture, error)
        if not sonatina_tidy.reveal_cable_capture(settings.volume_endpoint):
            raise
        try:
            import sounddevice as sd
            sd._terminate()
            sd._initialize()
        except Exception as refresh_error:
            log.debug("PortAudio refresh: %r", refresh_error)
        return CableCapture(ring, settings.capture)


def capture_kind(capture) -> str:
    return {"LoopbackCapture": "loopback", "CableCapture": "cable"}.get(type(capture).__name__, "tone")


async def watch_capture(host) -> None:
    while True:
        await asyncio.sleep(1.0)
        if host.capture is not None:
            host.capture.check()


BARROT_VENDOR_IDS = ("33FA",)


class StrictEventSplitter:
    """HCI event splitter for controllers that pad USB interrupt transfers.

    Barrot (UGREEN BT 6.0, 33FA:0012) sends one spurious byte after the Read Local
    Extended Features event; Bumble's splitter, reading a byte stream, then takes it as
    the start of the next event and every later event is misparsed. Each interrupt
    transfer holds whole events, so bytes that cannot be a complete event at the end of
    a transfer are dropped here."""

    def __init__(self, emit) -> None:
        self.emit = emit
        self.dropped = 0

    def feed(self, data: bytes) -> None:
        data = bytes(data)
        while data:
            if len(data) < 2 or len(data) < 2 + data[1]:
                self.dropped += len(data)
                log.debug("HCI: dropped %d spurious byte(s) %s", len(data), data.hex())
                return
            size = 2 + data[1]
            self.emit(data[:size])
            data = data[size:]


def apply_transport_quirks(spec: str, hci_source) -> None:
    vid = spec.split(":")[1].upper() if spec.lower().startswith("usb:") and spec.count(":") >= 2 else ""
    splitters = getattr(hci_source, "splitters", None)
    if vid in BARROT_VENDOR_IDS and isinstance(splitters, dict):
        from bumble import hci as bumble_hci

        old = splitters.get(bumble_hci.HCI_EVENT_PACKET)
        if old is not None:
            splitters[bumble_hci.HCI_EVENT_PACKET] = StrictEventSplitter(old.emit)
            log.info("Barrot adapter: spurious-byte quirk on")


# ----------------------------------------------------------------------------- main
def set_timer_resolution() -> None:
    if sys.platform == "win32":
        try:
            ctypes.WinDLL("winmm").timeBeginPeriod(1)  # 1 ms sleeps for the media pump
        except OSError:
            pass


ADAPTER_STUCK = False   # a close timed out: only a new process frees the adapter


async def close_transport(transport, timeout: float = 6.0) -> None:
    """Closes the adapter even if a second restart arrives meanwhile. An interrupted close
    leaves WinUSB open inside this process and every reopen fails with
    LIBUSB_ERROR_ACCESS (2026-11-20: two menu clicks 7 s apart)."""
    t0 = time.monotonic()
    task = asyncio.ensure_future(transport.close())
    while not task.done():
        left = timeout - (time.monotonic() - t0)
        if left <= 0:
            global ADAPTER_STUCK
            ADAPTER_STUCK = True
            log.warning("adapter close still running after %.0f s", timeout)
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), left)
        except asyncio.CancelledError:
            log.info("restart requested while closing the adapter: finishing the close first")
        except asyncio.TimeoutError:
            pass
        except Exception:
            break
    if task.done() and not task.cancelled() and task.exception() is not None:
        log.warning("adapter close: %r", task.exception())
    else:
        log.info("adapter closed (%.1f s)", time.monotonic() - t0)


async def amain(settings: Settings, on_host=None, stats_to_log: bool = False) -> None:
    """Runs until the dongle goes away (unplugged) or the task is cancelled.
    on_host(host) is called once the host object exists (used by the tray)."""
    from bumble.transport import open_transport

    set_timer_resolution()
    host = SonatinaHost(settings)
    if on_host is not None:
        on_host(host)
    host.capture = open_capture(settings, host.ring, host.headphones_connected)

    spec = settings.transport
    if settings.hfp_mode != "off" and spec.lower().startswith("usb"):
        libusb = sonatina_hfp.use_bundled_libusb()
        if libusb is None and sys.platform == "win32":
            log.warning("libusb 1.0.29 not found: headset microphone off")
        else:
            sonatina_hfp.install_safe_iso()
            sonatina_hfp.tune_usb_transport()
            spec = sonatina_hfp.transport_spec(spec, int(settings.sco_alt))
    log.info("transport %s", spec)

    transport = await open_transport(spec)
    hci_source, hci_sink = transport.source, transport.sink
    try:
        apply_transport_quirks(settings.transport, hci_source)
        if "+sco=" in spec:
            host.hfp.lane = sonatina_hfp.ScoOutLane.install(hci_sink)
            host.hfp.usb_alt = sonatina_hfp.UsbScoAlt.install(transport)
        config = DeviceConfiguration()
        config.name = "Sonatina"
        config.class_of_device = DeviceClass.pack_class_of_device(
            DeviceClass.AUDIO_SERVICE_CLASS,
            DeviceClass.AUDIO_VIDEO_MAJOR_DEVICE_CLASS,
            DeviceClass.AUDIO_VIDEO_UNCATEGORIZED_MINOR_DEVICE_CLASS,
        )
        config.keystore = "JsonKeyStore"
        config.classic_enabled = True
        config.le_enabled = False
        config.classic_sc_enabled = False
        config.classic_smp_enabled = False
        device = Device.from_config_with_hci(config, hci_source, hci_sink)
        host.attach(device)
        await device.power_on()
        await host.after_power_on()
        log.info("Sonatina on %s, paired: %s, preferred: %s", device.public_address,
                 ", ".join(host.headset_name(a) for a in sorted(host.paired)) or "none",
                 host.headset_name(settings.address))
        host.capture.start()
        tasks = [asyncio.create_task(host.keep_connected()),
                 asyncio.create_task(host.output.run()),
                 asyncio.create_task(host.radio.run()),
                 asyncio.create_task(host.lowlat.run()),
                 asyncio.create_task(host.fallback.run()),
                 asyncio.create_task(host.watch_tidy()),
                 asyncio.create_task(host.check_windows_bt()),
                 asyncio.create_task(host.follow_volume()),
                 asyncio.create_task(watch_capture(host)),
                 asyncio.create_task(host.hfp.run())]
        if settings.stats:
            tasks.append(asyncio.create_task(host.print_stats(
                interval=60.0 if stats_to_log else 5.0, to_log=stats_to_log)))
        suspend = asyncio.create_task(watch_suspend())
        try:
            await asyncio.wait([asyncio.ensure_future(hci_source.terminated), suspend],
                               return_when=asyncio.FIRST_COMPLETED)
            if suspend.done():
                suspend.result()   # raises SystemResumed
        finally:
            suspend.cancel()
            for t in tasks:
                t.cancel()
            if host.capture is not None:
                host.capture.stop()
            try:
                await host.hfp.shutdown()
            except BaseException as error:
                log.debug("hfp shutdown: %r", error)
            host.hfp._stop_audio()
            host.hfp.close_com()
            if host.pump is not None:
                await host.pump.stop()
    finally:
        await close_transport(transport)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="SonatinaHost: A2DP source on a dedicated USB dongle. "
                    f"Options not given come from {SETTINGS_PATH}.")
    parser.add_argument("--transport")
    parser.add_argument("--address", help="headset to connect (AA:BB:CC:DD:EE:FF)")
    parser.add_argument("--codec", choices=CODEC_CHAIN)
    parser.add_argument("--ldac-quality", choices=["hq", "sq", "mq"])
    parser.add_argument("--sbc-bitpool", type=int)
    parser.add_argument("--capture", help="capture device name (substring)")
    parser.add_argument("--volume-endpoint",
                        help="playback endpoint whose Windows volume is followed (substring)")
    parser.add_argument("--tone", action="store_true", help="1 kHz test tone instead of VB-CABLE")
    parser.add_argument("--hfp", choices=["auto", "on", "off"],
                        help="headset microphone: auto (when an app opens it), on, off")
    parser.add_argument("--list-devices", action="store_true")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname).1s %(name)s: %(message)s", datefmt="%H:%M:%S")
    if not args.debug:
        logging.getLogger("bumble").setLevel(logging.WARNING)

    if args.list_devices:
        import sounddevice as sd
        print(sd.query_devices())
        return

    settings = load_settings(SETTINGS_PATH)
    for name, value in (("transport", args.transport), ("address", args.address),
                        ("codec", args.codec), ("ldac_quality", args.ldac_quality),
                        ("sbc_max_bitpool", args.sbc_bitpool), ("capture", args.capture),
                        ("volume_endpoint", args.volume_endpoint), ("hfp_mode", args.hfp)):
        if value is not None:
            setattr(settings, name, norm_addr(value) if name == "address" else value)
    if args.codec or args.ldac_quality:   # explicit choice wins over the per-headset one
        for entry in settings.headsets.values():
            entry.pop("codec", None)
            entry.pop("ldac_quality", None)
    settings.tone = args.tone
    while True:
        try:
            asyncio.run(amain(settings))
            return
        except SystemResumed as gap:
            log.info("PC resumed from sleep (%s): restarting", gap)
            time.sleep(2.0)
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    main()
