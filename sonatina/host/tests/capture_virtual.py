"""1.3.1: capture by loopback (no microphone icon), fallback to "CABLE Output", live swap."""
import asyncio, ctypes, logging, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import sonatina_host as sh
import sonatina_loopback as lb

logging.basicConfig(level=logging.INFO, format="%(levelname).1s %(name)s: %(message)s")


class FakeRender:
    def __init__(self):
        self.padding, self.size, self.silent = 0, 4800, 0
    def GetCurrentPadding(self): return self.padding
    def GetBufferSize(self): return self.size


class FakeRenderClient:
    def __init__(self, render): self.render = render
    def GetBuffer(self, n): return None
    def ReleaseBuffer(self, n, flags):
        assert flags == lb.AUDCLNT_BUFFERFLAGS_SILENT
        self.render.silent += n
        self.render.padding += n


class FakeCapture:
    """Packets of 480 frames; some marked silent (nothing playing)."""
    def __init__(self, packets):
        self.packets = list(packets)
        self.bufs = []
        self.released = 0
    def GetNextPacketSize(self): return 480 if self.packets else 0
    def GetBuffer(self):
        kind = self.packets.pop(0)
        if kind == 'silent':
            return None, 480, lb.AUDCLNT_BUFFERFLAGS_SILENT, 0, 0
        buf = (ctypes.c_ubyte * (480 * 4))(*([7] * (480 * 4)))
        self.bufs.append(buf)
        return ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)), 480, 0, 0, 0
    def ReleaseBuffer(self, n): self.released += n


def drain_and_feed():
    ring = sh.PcmRing(prefill_ms=0, max_ms=1000)
    cap = lb.LoopbackCapture.__new__(lb.LoopbackCapture)
    cap.ring = ring
    cap.float_in = False
    fake = FakeCapture(['audio', 'silent', 'audio'])
    got = cap._drain(fake)
    assert got == 1440 and fake.released == 1440, got
    data = bytes(ring.buf)
    assert len(data) == 1440 * 4
    assert data[:1920] == bytes([7]) * 1920 and data[1920:3840] == bytes(1920) and data[3840:] == bytes([7]) * 1920
    r = FakeRender(); r.padding = 1000
    cap._feed_silence(r, FakeRenderClient(r), r.size)
    assert r.silent == 3800 and r.padding == r.size, 'keep-alive tops the buffer up'
    cap._feed_silence(r, FakeRenderClient(r), r.size)
    assert r.silent == 3800, 'nothing to add when full'
    import array
    f = array.array('f', [0.0, 0.5, -0.5, 1.2, -1.5, 1.0]).tobytes()
    assert array.array('h', lb.float_to_int16(f)).tolist() == [0, 16383, -16383, 32767, -32768, 32767]
    print('drain / keep-alive / float OK')


def fallback():
    s = sh.Settings()
    opened = []
    class FakeCable:
        def __init__(self, ring, name): opened.append(('cable', name)); self.name = name
    FakeCable.__name__ = 'CableCapture'
    orig = sh.CableCapture
    sh.CableCapture = FakeCable
    try:
        cap = sh.open_capture(s, sh.PcmRing())        # Linux: no loopback -> cable
        assert opened == [('cable', 'CABLE Output')] and sh.capture_kind(cap) == 'cable'
        real = sys.platform
        sys.platform = 'win32'
        try:
            class Broken(lb.LoopbackCapture):
                def __init__(self, ring, match, active=None): raise OSError('E_INVALIDARG')
            orig_lb = lb.LoopbackCapture
            lb.LoopbackCapture = Broken
            cap = sh.open_capture(s, sh.PcmRing())    # loopback fails -> cable, logged
            assert sh.capture_kind(cap) == 'cable' and len(opened) == 2
            class Works:
                name = 'Sonatina Audio (VB-Audio Virtual Cable)'
                def __init__(self, ring, match, active=None): self.match = match
            Works.__name__ = 'LoopbackCapture'
            lb.LoopbackCapture = Works
            cap = sh.open_capture(s, sh.PcmRing())
            assert sh.capture_kind(cap) == 'loopback' and cap.match == 'VB-Audio Virtual Cable'
            s.capture_loopback = False
            cap = sh.open_capture(s, sh.PcmRing())
            assert sh.capture_kind(cap) == 'cable', 'switch off: the old way'
            lb.LoopbackCapture = orig_lb
        finally:
            sys.platform = real
    finally:
        sh.CableCapture = orig
    print('fallback OK')


async def swap():
    host = sh.SonatinaHost(sh.Settings())
    events = []
    class Cap:
        def __init__(self, kind): self.kind = kind
        def start(self): events.append(('start', self.kind))
        def stop(self): events.append(('stop', self.kind))
        def check(self): pass
    host.capture = Cap('old')
    orig = sh.open_capture
    sh.open_capture = lambda s, ring, active=None: Cap('new')
    try:
        await host.set_option('capture_loopback', False)
    finally:
        sh.open_capture = orig
    assert events == [('stop', 'old'), ('start', 'new')] and host.capture.kind == 'new', events
    assert host.snapshot()['options']['capture_loopback'] is False
    assert host.snapshot()['capture']['kind'] == 'tone'          # a fake, not a known class
    print('live swap OK')


def thread_loop():
    """Keep-alive only while headphones are connected; a stalled loopback reopens."""
    import threading, time
    lb.STALL_S = 0.3
    state = {'active': False, 'opens': 0}
    class R(FakeRender):
        def __init__(self): super().__init__(); self.started = 0; self.stopped = 0
        def Start(self): self.started += 1
        def Stop(self): self.stopped += 1
    class L:
        def Start(self): pass
        def Stop(self): pass
    renders = []
    cap = lb.LoopbackCapture.__new__(lb.LoopbackCapture)
    cap.ring, cap.float_in, cap.name, cap.restarts = sh.PcmRing(), False, 'x', 0
    cap.active = lambda: state['active']
    cap._stop = threading.Event()
    def fake_open():
        state['opens'] += 1
        r = R(); renders.append(r)
        return r, FakeRenderClient(r), L(), FakeCapture([]), 'x'
    cap._open = fake_open
    t = threading.Thread(target=cap._run, daemon=True); t.start()
    time.sleep(0.5)
    assert state['opens'] == 1 and renders[0].started == 0, 'no keep-alive, no stall while idle'
    state['active'] = True
    time.sleep(0.15)
    assert renders[0].started == 1 and renders[0].silent > 0, 'keep-alive on'
    time.sleep(0.5)
    assert cap.restarts >= 1, 'stalled while active'
    time.sleep(2.0)
    assert state['opens'] >= 2, 'reopened after 2 s'
    state['active'] = False
    time.sleep(2.5)
    n = state['opens']; time.sleep(0.5)
    assert state['opens'] == n, 'idle again: no more reopens'
    cap._stop.set(); t.join(3)
    print('thread loop OK')


drain_and_feed()
thread_loop()
fallback()
asyncio.run(swap())
print('CAPTURE OK')
