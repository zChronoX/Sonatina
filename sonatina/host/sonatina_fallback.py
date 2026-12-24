"""A lighter codec when a fixed-bitrate one keeps breaking up (1.3.1).

aptX and aptX HD have one bitrate only: when the radio cannot carry it, audio is dropped
and adaptive quality cannot help. On 2026-12-10 the SOUNDPEATS Air5 in aptX lost 50-60 %
of the audio for almost an hour, twice, with a strong signal (probably sharing the radio
with a phone). Now, after 20 s losing at least a quarter of the audio, Sonatina moves the
connection to the next codec of the headset that can adapt (AAC, then SBC) without
disconnecting (N1), and tells the user. Only for this connection: the next one tries the
preferred codec again.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import time

from sonatina_common import CODEC_CHAIN, CODEC_NAMES, tr

log = logging.getLogger("sonatina")

WINDOW_S = 20.0
LOST_SHARE = 0.25          # of the audio in the window
SETTLE_S = 10.0            # the first seconds of a stream do not count
ADAPTIVE = ("ldac", "aac", "sbc")


class CodecFallback:
    def __init__(self, host, clock=time.monotonic) -> None:
        self.host = host
        self.clock = clock
        self.samples: collections.deque = collections.deque()   # (t, lost_s)
        self.last_dropped: int | None = None
        self.pump = None
        self.since = 0.0
        self.override: tuple[str, str] | None = None    # (address, codec) for this connection
        self.done_for: int | None = None                 # connection handle already moved
        self.held_until = 0.0            # the disconnection about to come is ours: keep the override
        self.announce: tuple[str, str] | None = None     # (from, to) to tell once it really plays

    def reset(self) -> None:
        """Disconnected: the next connection starts from the preferred codec, unless we
        disconnected on purpose to change it (2026-12-20 and 23: the override was lost here,
        and the headphones came back in aptX)."""
        if self.clock() < self.held_until:
            self.held_until = 0.0
        else:
            self.override = None
            self.announce = None
        self.done_for = None
        self.samples.clear()
        self.last_dropped = None
        self.pump = None

    def hold(self, seconds: float = 90.0) -> None:
        """The codec change did not work on the running link and we are reconnecting."""
        if self.override is not None:
            self.held_until = self.clock() + seconds

    def codec_for(self, address: str) -> str | None:
        if self.override and self.override[0] == address:
            return self.override[1]
        return None

    def lighter(self, current: str) -> str | None:
        """The next codec down the chain that the headset has and that adapts."""
        protocol = self.host.avdtp
        if protocol is None or current not in CODEC_CHAIN:
            return None
        for key in CODEC_CHAIN[CODEC_CHAIN.index(current) + 1:]:
            if key in ADAPTIVE and self.host._choose(protocol, key, "mq", self.host.mtu_holder) is not None:
                return key
        return None

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.warning("codec fallback: %r", error)
            await asyncio.sleep(1.0)

    async def tick(self) -> None:
        host, now = self.host, self.clock()
        pump, connection = host.pump, host.connection
        if (pump is None or connection is None or host.state != "streaming"
                or not getattr(host.s, "codec_fallback", True)):
            self.samples.clear()
            self.last_dropped = None
            return
        if self.announce is not None and host.codec_in_use == self.announce[1]:
            self._tell(*self.announce)
        if pump is not self.pump:                    # a new stream (codec change, resume)
            self.pump, self.since = pump, now
            self.samples.clear()
            self.last_dropped = pump.radio_dropped
            return
        dropped = pump.radio_dropped
        lost = max(0, dropped - (self.last_dropped or 0)) * pump.packet_s
        self.last_dropped = dropped
        self.samples.append((now, lost))
        while self.samples and self.samples[0][0] <= now - WINDOW_S:
            self.samples.popleft()
        codec = host.codec_in_use
        if (codec in ADAPTIVE or now - self.since < SETTLE_S + WINDOW_S
                or self.done_for == connection.handle):
            return
        lost_s = sum(x for _t, x in self.samples)
        if lost_s < LOST_SHARE * WINDOW_S:
            return
        target = self.lighter(codec)
        self.done_for = connection.handle
        if target is None:
            log.info("codec fallback: %.1f s of %s lost in %.0f s, no lighter codec on this headset",
                     lost_s, CODEC_NAMES.get(codec, codec), WINDOW_S)
            return
        log.warning("codec fallback: %.1f s of %s lost in %.0f s: %s for this connection",
                    lost_s, CODEC_NAMES[codec], WINDOW_S, CODEC_NAMES[target])
        self.override = (host.peer, target)
        self.announce = (codec, target)
        if not await host.switch_codec():
            self.override = self.announce = None
        elif host.codec_in_use == target and host.state == "streaming":
            self._tell(codec, target)

    def _tell(self, codec: str, target: str) -> None:
        """Only when the new codec is really playing."""
        self.announce = None
        host = self.host
        name = host.headset_name(host.peer)
        if host.on_notice is not None:
            host.on_notice(tr(
                f"{name}: l'audio in {CODEC_NAMES[codec]} si interrompeva, ora uso {CODEC_NAMES[target]} "
                "(si adatta alla radio). Alla prossima connessione si riprova.",
                f"{name}: {CODEC_NAMES[codec]} kept breaking up, now using {CODEC_NAMES[target]} "
                "(it adapts to the radio). The next connection tries again."))

    def snapshot(self) -> dict | None:
        if not self.override:
            return None
        return {"codec": self.override[1]}
