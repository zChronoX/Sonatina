"""Capture of what Windows plays to the cable, without the microphone icon (1.3.1).

Until 1.3.0 Sonatina recorded "CABLE Output", the cable's recording end. To Windows that
is a microphone: the taskbar showed the microphone-in-use icon all the time Sonatina ran
(2026-12-13, Giovanni: "non mi piace").

Now it takes the same audio with a WASAPI *loopback* of the cable's playback end
("Sonatina Audio"): the copy of what is being played, which Windows does not count as
microphone use. Two details make it as steady as the old way:

* loopback only delivers while something plays; a silent stream of our own keeps the
  endpoint running, so the audio clock never stops and there is no gap when a player
  starts (the same trick audio recorders use). It runs only while headphones are
  connected: an open playback stream keeps Windows from going to sleep by itself;
* WASAPI converts to 48 kHz 16-bit stereo itself (AUTOCONVERTPCM), whatever format the
  cable is set to in Windows.

Everything runs on one thread of its own (COM objects stay where they were made), polled
every 5 ms (the host sets a 1 ms timer resolution). If anything fails at the start the
host falls back to recording "CABLE Output" as before; Qualita' audio has a switch for it.
"""
from __future__ import annotations

import array
import ctypes
import logging
import sys
import threading
import time
from ctypes import POINTER, c_ubyte, c_uint32, c_ulonglong
from ctypes.wintypes import DWORD

log = logging.getLogger("sonatina")

RATE = 48000
CHANNELS = 2
FRAME_BYTES = 4                        # int16 stereo
AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
BUFFER_HNS = 1_000_000                 # 100 ms of buffer on both streams
POLL_S = 0.005
STALL_S = 3.0                          # no packet for this long: reopen (endpoint gone)


def _interfaces():
    """IAudioCaptureClient / IAudioRenderClient (pycaw has only IAudioClient)."""
    from ctypes import HRESULT

    from comtypes import COMMETHOD, GUID, IUnknown

    class IAudioCaptureClient(IUnknown):
        _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetBuffer",
                      (["out"], POINTER(POINTER(c_ubyte)), "ppData"),
                      (["out"], POINTER(c_uint32), "pNumFramesToRead"),
                      (["out"], POINTER(DWORD), "pdwFlags"),
                      (["out"], POINTER(c_ulonglong), "pu64DevicePosition"),
                      (["out"], POINTER(c_ulonglong), "pu64QPCPosition")),
            COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], c_uint32, "NumFramesRead")),
            COMMETHOD([], HRESULT, "GetNextPacketSize",
                      (["out"], POINTER(c_uint32), "pNumFramesInNextPacket")),
        ]

    class IAudioRenderClient(IUnknown):
        _iid_ = GUID("{F294ACFC-3146-4483-A7BF-ADDCA7C260E2}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetBuffer",
                      (["in"], c_uint32, "NumFramesRequested"),
                      (["out"], POINTER(POINTER(c_ubyte)), "ppData")),
            COMMETHOD([], HRESULT, "ReleaseBuffer",
                      (["in"], c_uint32, "NumFramesWritten"),
                      (["in"], DWORD, "dwFlags")),
        ]

    return IAudioCaptureClient, IAudioRenderClient


def _pcm_format():
    from pycaw.api.audioclient.depend import WAVEFORMATEX
    fmt = WAVEFORMATEX()
    fmt.wFormatTag = 1                 # WAVE_FORMAT_PCM
    fmt.nChannels = CHANNELS
    fmt.nSamplesPerSec = RATE
    fmt.wBitsPerSample = 16
    fmt.nBlockAlign = FRAME_BYTES
    fmt.nAvgBytesPerSec = RATE * FRAME_BYTES
    fmt.cbSize = 0
    return fmt


def find_cable_endpoint(match: str):
    """(IMMDevice, name) of the stereo cable playback end: the same choice as the
    automatic output (pick_cable_output), so we listen where Windows plays."""
    from pycaw.constants import DEVICE_STATE, EDataFlow
    from pycaw.pycaw import AudioUtilities

    from sonatina_audio import pick_cable_output
    enumerator = AudioUtilities.GetDeviceEnumerator()
    endpoints = enumerator.EnumAudioEndpoints(EDataFlow.eRender.value, DEVICE_STATE.ACTIVE.value)
    devs = [endpoints.Item(i) for i in range(endpoints.GetCount())]
    names = [AudioUtilities.CreateDevice(d).FriendlyName or "" for d in devs]
    index = pick_cable_output(names, match)
    if index is None:
        raise RuntimeError(f'no playback endpoint matching "{match}" (is VB-CABLE installed?)')
    return devs[index], names[index]


def float_to_int16(raw: bytes) -> bytes:
    """32-bit float samples (the Windows mix format) to 16-bit, clipped."""
    samples = array.array("f")
    samples.frombytes(raw)
    return array.array("h", (32767 if x >= 1.0 else -32768 if x <= -1.0 else int(x * 32767.0)
                             for x in samples)).tobytes()


class LoopbackCapture:
    """Same interface as CableCapture: start(), stop(), check(), restarts, ring."""

    def __init__(self, ring, match: str, active=None) -> None:
        if sys.platform != "win32":
            raise RuntimeError("WASAPI loopback is Windows only")
        self.ring = ring
        self.match = match
        self.active = active          # () -> bool: headphones connected (keep-alive on)
        self.name: str | None = None
        self.running = False
        self.restarts = 0
        self.last_packet = 0.0
        self.retry_at = 0.0
        self.frames = 0
        self.float_in = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._open_once()            # fails here (and the host falls back) if it cannot work

    # -- lifecycle ----------------------------------------------------------------
    def _open_once(self) -> None:
        """Opens and closes the streams once on a scratch thread, to fail early."""
        result: list[BaseException | str] = []

        def probe():
            try:
                streams = self._open()
                result.append(streams[4])
                self._close(streams)
            except BaseException as error:   # reported to the caller
                result.append(error)

        t = threading.Thread(target=probe, name="sonatina-loopback-probe", daemon=True)
        t.start()
        t.join(10.0)
        if not result:
            raise RuntimeError("loopback probe timed out")
        if isinstance(result[0], BaseException):
            raise result[0]
        self.name = result[0]
        log.info('capture: loopback of "%s" (no microphone in use)', self.name)

    def start(self) -> None:
        self.running = True
        self.last_packet = time.monotonic()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="sonatina-loopback", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.running = False
        self._stop.set()
        if self._thread is not None:
            self._thread.join(2.0)
            self._thread = None

    def check(self) -> None:
        """Watchdog (called by the host like CableCapture.check): the thread reopens by
        itself; this only restarts a thread that died."""
        if self.running and (self._thread is None or not self._thread.is_alive()):
            now = time.monotonic()
            if now >= self.retry_at:
                self.retry_at = now + 5.0
                log.warning("loopback capture thread stopped: restarting it")
                self.restarts += 1
                self.start()

    # -- the capture thread ---------------------------------------------------------
    def _open(self):
        from comtypes import CLSCTX_ALL
        from pycaw.api.audioclient import IAudioClient

        from sonatina_common import com_init
        com_init()
        capture_cls, render_cls = _interfaces()
        device, name = find_cable_endpoint(self.match)

        def client():
            return device.Activate(IAudioClient._iid_, CLSCTX_ALL, None).QueryInterface(IAudioClient)

        flags = AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
        render, loop = client(), client()
        try:      # 48 kHz 16-bit stereo, converted by Windows
            fmt = _pcm_format()
            render.Initialize(AUDCLNT_SHAREMODE_SHARED, flags, BUFFER_HNS, 0, ctypes.byref(fmt), None)
            loop.Initialize(AUDCLNT_SHAREMODE_SHARED, flags | AUDCLNT_STREAMFLAGS_LOOPBACK, BUFFER_HNS, 0,
                            ctypes.byref(fmt), None)
            self.float_in = False
        except Exception as error:   # older Windows: the cable's own format, converted here
            render, loop = client(), client()
            mix = loop.GetMixFormat()
            if mix.contents.nSamplesPerSec != RATE or mix.contents.nChannels != CHANNELS \
                    or mix.contents.wBitsPerSample != 32:
                raise RuntimeError(f"cable format {mix.contents.nSamplesPerSec} Hz "
                                   f"{mix.contents.nChannels} ch {mix.contents.wBitsPerSample} bit "
                                   f"not usable ({error!r})") from error
            render.Initialize(AUDCLNT_SHAREMODE_SHARED, 0, BUFFER_HNS, 0, mix, None)
            loop.Initialize(AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_LOOPBACK, BUFFER_HNS, 0, mix, None)
            self.float_in = True
            log.info("loopback: converting the cable's 32-bit float format")
        # the keep-alive: a silent stream of our own, so the loopback never stops
        render_client = render.GetService(ctypes.byref(render_cls._iid_)).QueryInterface(render_cls)
        capture = loop.GetService(ctypes.byref(capture_cls._iid_)).QueryInterface(capture_cls)
        return render, render_client, loop, capture, name

    @staticmethod
    def _close(streams) -> None:
        render, _rc, loop, _cap, _name = streams
        for client in (loop, render):
            try:
                client.Stop()
            except Exception:
                pass

    def _feed_silence(self, render, render_client, size: int) -> None:
        free = size - render.GetCurrentPadding()
        if free > 0:
            render_client.GetBuffer(free)
            render_client.ReleaseBuffer(free, AUDCLNT_BUFFERFLAGS_SILENT)

    def _drain(self, capture) -> int:
        got = 0
        while True:
            n = capture.GetNextPacketSize()
            if not n:
                return got
            data, frames, flags, _pos, _qpc = capture.GetBuffer()
            if frames:
                size = frames * FRAME_BYTES
                if flags & AUDCLNT_BUFFERFLAGS_SILENT or not data:
                    self.ring.write(bytes(size))
                elif self.float_in:
                    self.ring.write(float_to_int16(ctypes.string_at(data, size * 2)))
                else:
                    self.ring.write(ctypes.string_at(data, size))
                got += frames
            capture.ReleaseBuffer(frames)

    def _run(self) -> None:
        while not self._stop.is_set():
            streams = None
            try:
                streams = self._open()
                render, render_client, loop, capture, name = streams
                if name != self.name:
                    log.info('capture: loopback of "%s"', name)
                    self.name = name
                size = render.GetBufferSize()
                loop.Start()
                rendering = False
                self.last_packet = time.monotonic()
                while not self._stop.is_set():
                    want = self.active() if self.active is not None else True
                    if want != rendering:
                        if want:
                            self._feed_silence(render, render_client, size)
                            render.Start()
                        else:
                            render.Stop()
                        rendering = want
                        self.last_packet = time.monotonic()
                    if rendering:
                        self._feed_silence(render, render_client, size)
                    if self._drain(capture):
                        self.last_packet = time.monotonic()
                    elif rendering and time.monotonic() - self.last_packet > STALL_S:
                        raise RuntimeError(f"no audio for {STALL_S:.0f} s")
                    time.sleep(POLL_S)
            except Exception as error:
                if self._stop.is_set():
                    break
                log.warning("loopback capture: %r, reopening in 2 s", error)
                self.restarts += 1
                self._stop.wait(2.0)
            finally:
                if streams is not None:
                    self._close(streams)
