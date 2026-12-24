"""The microphone of the AirPods in high quality (1.4.0, experimental).

The hands-free profile gives 16 kHz voice and takes the music down with it. Over their
control channel the AirPods can instead stream the microphone as AAC-ELD (mono, 480
samples a frame, 64 kHz) while A2DP goes on: this is what an iPhone or a Mac uses. Each
frame is decoded in the codec library, brought to 48 kHz and sent through the same voice
cleaning as the hands-free microphone (sonatina_hfp_audio.MicVoice).
"""
from __future__ import annotations

import ctypes
import logging
import time

import sonatina_aacp as aacp
from sonatina_hfp_audio import MicVoice

log = logging.getLogger("sonatina")

# AudioSpecificConfig: AAC-ELD, mono, 480 samples; it declares 48 kHz (the tables the
# encoder uses) while the samples run at 64 kHz
ELD_CONFIG = bytes.fromhex("F8E63000")
ELD_RATE = 64000
ELD_FRAME = 480


class EldMic(MicVoice):
    MAX_CONCEAL = 8                    # frames (60 ms): a longer hole is left as silence

    def __init__(self, lib, mic_sink, mic_gain_db: float, settings=None) -> None:
        super().__init__(lib, ELD_RATE, mic_sink, mic_gain_db, settings)
        self.codec = "eld"
        self.decoder = lib.sont_eld_create(ELD_CONFIG, len(ELD_CONFIG))
        if not self.decoder:
            self.close_voice()
            raise RuntimeError("AAC-ELD decoder")
        self.pcm = ctypes.create_string_buffer(4096)
        self.started = self.last_rx = time.monotonic()
        self.frames_ok = 0
        self.frames_lost = 0
        self.messages = 0
        self.bytes = 0
        self.stamp: int | None = None       # timestamp of the last frame
        self.step: int | None = None        # its increase per frame, learnt from the stream
        self.dump = None

    def on_message(self, sdu: bytes) -> None:
        if self.closed:
            return
        self.last_rx = time.monotonic()
        self.messages += 1
        try:
            for stamp, unit in aacp.mic_units(sdu):
                for _ in range(self._missing(stamp)):
                    self._decode(None)
                self._decode(unit)
        except Exception as error:           # never let audio errors reach the HCI layer
            log.debug("eld microphone: %r", error)

    def _missing(self, stamp: int) -> int:
        """Frames that never arrived before this one, from the timestamps."""
        last, self.stamp = self.stamp, stamp
        if last is None:
            return 0
        delta = (stamp - last) & 0xFFFFFFFF
        if delta == 0 or delta > 0x7FFFFFFF:
            return 0
        if self.step is None or delta < self.step:
            self.step = delta
            return 0
        missing = round(delta / self.step) - 1
        return missing if missing <= self.MAX_CONCEAL else 0

    def _decode(self, unit: bytes | None) -> None:
        n = self.lib.sont_eld_decode(self.decoder, unit, len(unit) if unit else 0, self.pcm,
                                     len(self.pcm) // 2)
        if unit is None or n <= 0:
            self.frames_lost += 1
        else:
            self.frames_ok += 1
            self.bytes += len(unit)
        self.feed(self.pcm.raw[:n * 2] if n > 0 else bytes(ELD_FRAME * 2))

    def silent_for(self) -> float:
        return time.monotonic() - self.last_rx

    def stats(self) -> str:
        secs = max(0.001, time.monotonic() - self.started)
        return (f"AAC-ELD {self.bytes * 8 / secs / 1000:.0f} kbit/s, frames ok {self.frames_ok} "
                f"({self.frames_ok / secs:.0f}/s) lost {self.frames_lost}, mic peak {self.mic_peak} "
                f"(limited {self.limited}), voice {self.voice_summary()}")

    window_stats = stats

    def close(self) -> None:
        self.closed = True
        self.close_voice()
        if self.decoder:
            self.lib.sont_eld_destroy(self.decoder)
            self.decoder = None
