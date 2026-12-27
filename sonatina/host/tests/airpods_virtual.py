"""1.4.0: AirPods on a virtual controller. The control channel (basic and retransmission mode,
recognised by name or by Device ID), battery, modes, ears -> play/pause, conversation, stem,
rename, head motion -> spatial audio, and the AAC-ELD microphone next to the music."""
import array, asyncio, json, logging, math, os, struct, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import sonatina_aacp as aacp
import sonatina_host as sh
import sonatina_l2cap
from bumble import avdtp, core, l2cap, sdp
from bumble.controller import Controller
from bumble.core import PhysicalTransport
from bumble.device import Device
from bumble.host import Host
from bumble.link import LocalLink
from bumble.transport.common import AsyncPipeSink
from e2e_virtual import aac_sink_caps, sbc_sink_caps
from hfp_virtual import FakeMicOut, FakeWatcher, freq_of

logging.basicConfig(level=logging.INFO, format="%(relativeCreated)6d %(levelname).1s %(name)s: %(message)s", force=True)
logging.getLogger("bumble").setLevel(logging.CRITICAL)
ADDRS = ['F0:F1:F2:F3:F4:F5', 'AC:DE:48:00:11:22']
HERE = os.path.dirname(os.path.abspath(__file__))
ELD = [bytes.fromhex(line) for line in open(os.path.join(HERE, 'data', 'eld_1khz.txt')).read().split()]


def protocol_checks():
    assert sonatina_l2cap.accepted_options(bytes.fromhex('010200080202c8008a0100')) == bytes.fromhex('01020008')
    assert sonatina_l2cap.accepted_options(b'\x06\x01\x00') == b'\x06\x01\x00', 'really unknown: still refused'
    b = aacp.parse_battery(bytes.fromhex('03 02 01 64 02 01 04 01 5f 01 01 08 01 00 04 01'))
    assert b == {'right': {'percent': 100, 'charging': False}, 'left': {'percent': 95, 'charging': True}}, b
    assert aacp.first_bud(bytes.fromhex('0302016402010401630101')) == 'right'
    assert aacp.parse_ear(b'\x00\x02', 'right') == {'left': 'case', 'right': 'in'}
    assert aacp.control(0x0D, 2) == bytes.fromhex('04000400 0900 0d02000000')
    assert aacp.switch(0x28, False)[-4:] == b'\x02\0\0\0'
    assert aacp.rename('Giò')[6:] == b'\x01\x04\x00' + 'Giò'.encode()
    assert aacp.opcode_of(b'\x01\x00\x04\x00') is None
    # the start packet of a capture by the community, up to the sequence number
    real = bytes.fromhex('0400040017000000100010 0008A102 420B 080E 1002 1A05 01409C0000')
    assert aacp.sensor_interval(14, 40000, 0x121) == real, aacp.sensor_interval(14, 40000, 0x121).hex()
    # rubbish never raises
    for n in range(0, 60):
        junk = bytes((i * 37 + n) & 0xFF for i in range(n))
        aacp.parse_battery(junk); aacp.parse_ear(junk, 'left'); aacp.parse_stem(junk)
        aacp.parse_motion(junk); aacp.parse_motion(struct.pack('<IH', aacp.SENSOR_WX, n) + junk)
        aacp.mic_units(junk); aacp.parse_information(junk); aacp.conversation_gain(junk)
    # yaw: a turn of the head around the up axis of the tilted sensor
    for degrees in (-90, -30, 0, 45, 120):
        got = math.degrees(aacp.head_yaw(quat(17), quat(17 + degrees)))
        assert abs(got - degrees) < 1, (degrees, got)
    print('protocol OK')


def quat(degrees):
    """Sensor quaternion of a head turned left by `degrees`."""
    half = math.radians(degrees) / 2
    n = math.hypot(0.78, 0.62)
    return (-0.78 / n * math.sin(half), -0.62 / n * math.sin(half), 0.0, math.cos(half))


def motion_message(service, degrees, seq):
    q = quat(degrees)
    if q[3] < 0:
        q = tuple(-v for v in q)
    report = bytearray(47)
    report[0] = 5
    struct.pack_into('<Q', report, 3, seq * 40000)
    struct.pack_into('<3h', report, 11, *[int(v * 32767) for v in q[:3]])
    struct.pack_into('<H', report, 45, seq)
    payload = bytes(9) + bytes(report)
    command = b'\x08' + bytes([service]) + b'\x1a' + bytes([len(payload)]) + payload
    data = b'\x08\x01\x3a' + bytes([len(command)]) + command
    return aacp.message(aacp.OP_RTBUDDY, struct.pack('<IH', aacp.SENSOR_WX, len(data)) + data)


class FakePods:
    """The AirPods end of the control channel."""

    def __init__(self, device, mode=l2cap.TransmissionMode.BASIC, motion_service=aacp.CMA_COMMAND, mic=True,
                 lazy=False):
        self.got = []
        self.lazy, self.greetings, self.announced = lazy, 0, False
        self.values = {0x0D: 2, 0x1A: 0x0E, 0x2E: 50, 0x28: 1, 0x26: 2, 0x1B: 2, 0x34: 2, 0x17: 0, 0x18: 0,
                       0x0A: 1, 0x01: 0, 0x1F: 80, 0x35: 2, 0x16: 1}
        self.channel = None
        self.opened = 0
        self.motion_service, self.motion_on, self.degrees = motion_service, False, 5.0
        self.mic, self.mic_on, self.tasks = mic, False, []
        self.stamp = 1000
        device.create_l2cap_server(l2cap.ClassicChannelSpec(
            psm=aacp.PSM, mtu=2048, mode=mode, fcs_enabled=mode != l2cap.TransmissionMode.BASIC), self.on_channel)
        # the real ones (24/12) add options Bumble rejects: flush timeout, QoS, a hint
        manager = device.l2cap_channel_manager
        send = manager.send_control_frame

        def with_apple_options(connection, cid, frame):
            if isinstance(frame, l2cap.L2CAP_Configure_Request):
                frame = l2cap.L2CAP_Configure_Request(
                    identifier=frame.identifier, destination_cid=frame.destination_cid, flags=0,
                    options=bytes.fromhex('0202c800') + frame.options + b'\x03\x16' + bytes(22) + b'\x8a\x01\x00')
            send(connection, cid, frame)
        manager.send_control_frame = with_apple_options

    def on_channel(self, channel):
        self.channel = channel
        self.opened += 1
        channel.sink = self.on_sdu

    def send(self, data):
        self.channel.write(data)

    def on_sdu(self, sdu):
        self.got.append(sdu)
        loop = asyncio.get_running_loop()
        if sdu == aacp.HANDSHAKE:
            self.send(bytes.fromhex('0100040000000000'))
        elif sdu == aacp.FEATURES:
            self.send(bytes.fromhex('040004002b0001'))
        elif sdu == aacp.NOTIFICATIONS and self.lazy and self.greetings == 0:
            self.greetings = 1                       # as the real ones: battery and ears only
            self.battery(94, 90, 0)
            self.ears(0, 0)
        elif sdu == aacp.NOTIFICATIONS:
            loop.call_later(0.3, self.announce)
            self.send(aacp.message(aacp.OP_INFORMATION, bytes.fromhex('02d5000400') + b'\0'.join(
                [b'AirPods di Giovanni', b'A3531', b'Apple Inc.', b'SER123', b'81.2675000075000000.7000',
                 b'81.2675000075000000.7000', b'1.0.0', b'com.apple.accessory.updater', b'L1', b'R1', b'8454624'])
                + b'\0'))
            self.battery(90, 80, 55)
            for ident, value in self.values.items():
                self.send(aacp.control(ident, value))
            self.ears(0, 0)
        elif sdu == aacp.MIC_START:
            self.mic_on = True
            if self.mic:
                self.tasks.append(loop.create_task(self.stream_mic()))
        elif sdu == aacp.MIC_STOP:
            self.mic_on = False
        elif aacp.opcode_of(sdu) == aacp.OP_CONTROL:
            self.values[sdu[6]] = sdu[7]
            self.send(sdu[:11])
        elif aacp.opcode_of(sdu) == aacp.OP_RTBUDDY:
            on = sdu != aacp.sensor_interval(self.motion_service, 0, sdu[13])
            if on and self.announced and bytes([0x08, self.motion_service, 0x10, 0x02]) in sdu and not self.motion_on:
                self.motion_on = True
                self.tasks.append(loop.create_task(self.stream_motion()))
            elif not on:
                self.motion_on = False

    def announce(self):
        """Sensors 15, 12 and 17, as in the log of 24/12."""
        self.announced = True
        for seq, services in ((1, (15,)), (2, (12, 17))):
            data = bytes([0x08, seq, 0x10, 0x01])
            for service in services:
                text = b'\xd3\x00\x00\x00\x0d\x00\x00\x81VendorID@' + bytes(100)
                inner = bytes([0x08, service, 0x12, len(text)]) + text
                data += b'\x2a' + aacp._varint(len(inner)) + inner
            self.send(aacp.message(aacp.OP_RTBUDDY, struct.pack('<IH', aacp.SENSOR_WX, len(data)) + data))
        self.send(bytes.fromhex('0400040017000000100008000803100162' + '02080f'))

    def battery(self, left, right, case):
        self.send(aacp.message(aacp.OP_BATTERY, bytes([3, 4, 1, left, 2, 1, 2, 1, right, 2, 1, 8, 1, case, 1, 1])))

    def ears(self, left, right):
        self.send(aacp.message(aacp.OP_EAR, bytes([left, right])))

    async def stream_mic(self):
        """8 frames a message, as the real ones: 60 ms."""
        n = 0
        while self.mic_on:
            body = b''
            for _ in range(8):
                unit = ELD[4 + n % 36]
                body += struct.pack('<IB', self.stamp, len(unit)) + unit
                self.stamp += 480
                n += 1
            self.send(aacp.HEADER + struct.pack('<HH', aacp.OP_MIC, 1) + bytes(14) + body)
            await asyncio.sleep(0.060)

    async def stream_motion(self):
        seq = 0
        while self.motion_on:
            seq += 1
            self.send(motion_message(aacp.DEVMOTION6, self.degrees, seq))
            await asyncio.sleep(0.04)


class FakeMedia:
    available = True

    def __init__(self):
        self.status, self.sent = 'playing', []

    def command(self, name):
        self.sent.append(name)
        self.status = {'pause': 'paused', 'play': 'playing'}.get(name, self.status)
        return True


def pnp_record(vendor, source):
    U16 = sdp.DataElement.unsigned_integer_16
    return {0x00010009: [
        sdp.ServiceAttribute(sdp.SDP_SERVICE_RECORD_HANDLE_ATTRIBUTE_ID, sdp.DataElement.unsigned_integer_32(0x10009)),
        sdp.ServiceAttribute(sdp.SDP_SERVICE_CLASS_ID_LIST_ATTRIBUTE_ID,
                             sdp.DataElement.sequence([sdp.DataElement.uuid(core.BT_PNP_INFORMATION_SERVICE)])),
        sdp.ServiceAttribute(0x0201, U16(vendor)), sdp.ServiceAttribute(0x0202, U16(0x2030)),
        sdp.ServiceAttribute(0x0203, U16(0x0100)), sdp.ServiceAttribute(0x0205, U16(source))]}


async def until(check, seconds=6.0, what=''):
    for _ in range(int(seconds * 20)):
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f'timeout: {what or check}')


async def connect(name, records=None, pods=True, saved=None, **kw):
    link = LocalLink()
    ctrls = [Controller(f'C{i}', link=link, public_address=a) for i, a in enumerate(ADDRS)]
    devs = [Device(address=a, host=Host(c, AsyncPipeSink(c))) for a, c in zip(ADDRS, ctrls)]
    for d in devs:
        d.classic_enabled = True
    fake = FakePods(devs[1], **kw) if pods else None
    rx = []

    def on_avdtp(server):
        for caps in (aac_sink_caps(), sbc_sink_caps()):
            server.add_sink(caps).on('rtp_packet', rx.append)
    avdtp.Listener.for_device(devs[1]).on('connection', on_avdtp)
    if records:
        devs[1].sdp_service_records = records
    settings = sh.Settings(tone=True, address=ADDRS[1], allow_unknown=True, headsets={ADDRS[1]: {'name': name, **(saved or {})}},
                           mic_device='Hi-Fi Cable', mic_denoise='off', mic_agc=False)
    host = sh.SonatinaHost(settings)
    host.hfp.make_watcher, host.hfp.make_mic_out = FakeWatcher, FakeMicOut
    host.hfp.ENTER_AFTER_S, host.hfp.LEAVE_AFTER_S = 0.2, 0.6
    host.airpods.RETRY_S = (0.1, 0.2, 0.3, 0.4)
    host.airpods.MOTION_WAIT_S = 1.0
    host.remote.media = FakeMedia()
    host.attach(devs[0])
    for d in devs:
        await d.power_on()

    async def nosec(c):
        return None
    host._secure = nosec
    tone = sh.ToneSource(host.ring)
    tone.start()
    await asyncio.gather(devs[0].connect(ADDRS[1], transport=PhysicalTransport.BR_EDR),
                         devs[1].accept(devs[0].public_address))
    await until(lambda: host.state == 'streaming', what='streaming')
    return host, fake, rx, tone


async def controls():
    host, pods, rx, tone = await connect('AirPods di Giovanni')
    a = host.airpods
    await until(lambda: a.ready, what='control channel')
    snap = json.loads(json.dumps(host.snapshot()))['airpods']
    assert snap['info']['model_name'] == 'AirPods 5' and snap['info']['name'] == 'AirPods di Giovanni', snap['info']
    assert snap['info']['left_serial'] == 'L1' and snap['info']['firmware'].startswith('81.'), snap['info']
    assert [snap['battery'][k]['percent'] for k in ('left', 'right', 'case')] == [90, 80, 55], snap['battery']
    assert snap['mode'] == 'anc' and snap['ear'] == {'left': 'in', 'right': 'in'} and snap['adaptive_level'] == 50
    assert snap['cycle'] == ['anc', 'adaptive', 'transparency'] and 'off' not in snap['modes'], snap['modes']
    assert 'volume_swipe' not in snap['switches'], 'not on this model: not shown'
    assert host.battery == 80 and host.battery_source == 'airpods'
    host.on_battery(50, 'hf indicator')
    assert host.battery == 80, 'the hands-free number does not win'
    print('state OK:', a.tray_battery(), '| encoder', host.pump.encoder.name)

    # settings go out, and what the AirPods answer is shown
    for name, value, expect in (
            ('mode', 'transparency', aacp.control(0x0D, 3)), ('adaptive_level', 20, aacp.control(0x2E, 20)),
            ('conversation', False, aacp.control(0x28, 2)), ('tone_volume', 5, aacp.control(0x1F, 15, 0x50)),
            ('hold_duration', 2, aacp.control(0x18, 2)), ('mic_side', 'left', aacp.control(0x01, 2)),
            ('cycle', ['off', 'anc'], aacp.control(0x1A, 3)), ('name', 'Le mie', aacp.rename('Le mie'))):
        await host.airpods_set(name, value)
        await asyncio.sleep(0.05)
        assert pods.got[-1] == expect, (name, pods.got[-1].hex(), expect.hex())
    assert host.snapshot()['airpods']['mode'] == 'transparency' and host.headset_name(ADDRS[1]) == 'Le mie'
    await host.airpods_set('mode', 'off')          # "off" has to be allowed first
    await asyncio.sleep(0.1)
    assert pods.got[-2:] == [aacp.control(0x34, 1), aacp.control(0x0D, 1)] and 'off' in a.modes()
    for bad in (('mode', 'x'), ('cycle', ['anc']), ('stem_left', 'x'), ('what', 1), ('name', '  ')):
        try:
            await host.airpods_set(*bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    print('settings OK')

    # ears
    media = host.remote.media
    pods.ears(1, 0)
    await until(lambda: media.sent == ['pause'], what='pause')
    pods.ears(0, 0)
    await until(lambda: media.sent == ['pause', 'play'], what='play')
    media.status = 'paused'                         # paused by the user: an AirPod does not start it
    pods.ears(2, 2); pods.ears(0, 0)
    await asyncio.sleep(0.2)
    assert media.sent == ['pause', 'play'], media.sent
    await host.airpods_set('ear_detection', False)
    media.status = 'playing'
    pods.ears(1, 1)
    await asyncio.sleep(0.2)
    assert media.sent == ['pause', 'play'] and pods.values[0x0A] == 2
    print('ears OK')

    # conversation: the music goes down and comes back
    talk = lambda level: pods.send(aacp.message(aacp.OP_CONVERSATION, bytes([2, 0, 1, level])))
    talk(1)
    await until(lambda: host.fx.gain < 0.25, what='lower')
    talk(9)
    await until(lambda: host.fx.gain == 1.0, what='back')
    print('conversation OK')

    # stem: ours only when asked
    opened = []
    a.on_window = lambda: opened.append(1)
    assert not [g for g in pods.got if g[4:7] == bytes([9, 0, 0x39])], 'native stem untouched so far'
    await host.airpods_set('stem_right', 'window')
    await asyncio.sleep(0.05)
    assert pods.got[-1] == aacp.control(0x39, 8)
    pods.send(aacp.message(aacp.OP_STEM, b'\x08\x02'))
    await until(lambda: opened, what='window')
    pods.send(aacp.message(aacp.OP_STEM, b'\x08\x01'))       # left: change mode, now by us
    await until(lambda: pods.values[0x0D] == 2, what='next mode')     # off -> anc (cycle off, anc)
    await host.airpods_set('stem_right', 'mode')
    await asyncio.sleep(0.05)
    assert pods.got[-1] == aacp.control(0x39, 0)
    print('stem OK')

    # packets never seen before, or cut short, change nothing
    for junk in (b'', b'\x04', b'\x04\x00\x04\x00\x99\x00', aacp.message(4, b'\x09\x04'), aacp.message(6, b''),
                 aacp.message(0x1D, b''), aacp.message(9, b'\x01'), b'\xff' * 300):
        if junk:
            pods.send(junk)
    await asyncio.sleep(0.2)
    assert a.ready

    # head motion and spatial audio
    await host.airpods_set('spatial', 'head')
    await until(lambda: a.motion_service is not None, what='head motion')
    assert a.motion_service == aacp.CMA_COMMAND and host.fx.spatial
    pods.degrees = 65.0
    await until(lambda: 50 < math.degrees(a.yaw) < 65, what='yaw')
    await host.airpods_set('recenter', None)
    await until(lambda: abs(math.degrees(a.yaw)) < 5, what='recenter')
    await host.airpods_set('spatial', 'off')
    await until(lambda: not pods.motion_on and not host.fx.spatial, what='motion stopped')
    print('spatial OK')

    # the channel closes: opened again; general switch off: closed for good, music untouched
    await pods.channel.disconnect()
    await until(lambda: pods.opened == 2 and a.ready, what='reopened')
    await host.set_option('airpods_controls', False)
    await asyncio.sleep(0.3)
    count = len(rx)
    await asyncio.sleep(0.5)
    assert host.snapshot()['airpods'] is None and len(rx) > count and host.state == 'streaming'
    await host.set_option('airpods_controls', True)
    await until(lambda: pods.opened == 3 and a.ready, what='switched on again')
    print('channel life OK')
    tone.stop()
    await host.pump.stop()


async def microphone(mic=True):
    host, pods, rx, tone = await connect('AirPods', mic=mic)
    await until(lambda: host.airpods.ready, what='control channel')
    FakeWatcher.apps = []
    runner = asyncio.get_running_loop().create_task(host.hfp.run())
    await host.set_option('airpods_hires_mic', True)
    await asyncio.sleep(0.7)
    starts = []
    real_start = host.stream.start

    async def counted():
        starts.append(1)
        await real_start()
    host.stream.start = counted
    FakeWatcher.apps = ['Discord.exe']
    if not mic:                                     # they ignore us: twice, then never again
        await until(lambda: host.hfp.eld_failures == 2 and not host.hfp.audio, 15, 'gives up')
        await asyncio.sleep(1.0)
        assert not host.hfp.in_call and not host.hfp.eld_ready and host.state == 'streaming'
        count = len(rx)
        await asyncio.sleep(0.4)
        assert len(rx) > count, 'the music is still there'
        print('no stream: hands-free instead OK')
    else:
        await until(lambda: host.hfp.in_call, 10, 'microphone')
        assert host.hfp.codec == 'eld' and starts, 'A2DP restarted once'
        assert pods.values[0x28] == 2, 'conversation awareness off meanwhile'
        FakeMicOut.last.pcm.clear()
        count = len(rx)
        await asyncio.sleep(1.5)
        assert len(rx) > count + 20, 'the music goes on'
        snap = json.loads(json.dumps(host.snapshot()))
        assert snap['mic']['in_call'] and snap['mic']['codec'] == 'eld' and snap['stream'], snap['mic']
        assert host.pump.encoder.name in snap['summary'], snap['summary']
        a = array.array('h'); a.frombytes(bytes(FakeMicOut.last.pcm))
        f, p = freq_of(a[0::2], 48000)
        print(f'microphone: {len(a) / 96000:.2f} s, {f:.0f} Hz, peak {p} | {host.hfp.audio.stats()}')
        assert len(a) > 96000 * 1.2 and 960 < f < 1040 and p > 8000, (len(a), f, p)
        # muted from the stem
        await host.airpods_set('stem_left', 'mic')
        pods.send(aacp.message(aacp.OP_STEM, b'\x08\x01'))
        await until(lambda: host.hfp.muted, what='mute')
        await asyncio.sleep(0.1)
        FakeMicOut.last.pcm.clear()
        await asyncio.sleep(0.4)
        assert FakeMicOut.last.pcm and not any(FakeMicOut.last.pcm), 'silence'
        # the stream dries up: started again, still muted
        pods.mic_on = False
        await until(lambda: not host.hfp.in_call, 6, 'stall seen')
        await until(lambda: host.hfp.in_call, 6, 'started again')
        assert host.hfp.muted and host.hfp.audio.muted
        FakeWatcher.apps = []
        await until(lambda: not host.hfp.in_call and pods.values[0x28] == 1, 6, 'closed, conversation back')
        assert not pods.mic_on and host.state == 'streaming' and not host.hfp.muted
        print('microphone OK')
    runner.cancel()
    tone.stop()
    await host.pump.stop()


async def lazy():
    """24/12: only battery and ears at first; spatial audio already on; the first request
    for the head motion must wait for the sensors."""
    last = {'0D': '03000000', '28': '01000000', '1F': '50500000', 'zz': 5}
    host, pods, _rx, tone = await connect('AirPods', lazy=True, saved={
        'airpods': {'model': 'A3531', 'model_name': 'AirPods 5'}, 'airpods_last': last})
    host.airpods.AGAIN_S = (1.0,)
    await until(lambda: host.airpods.ready, what='ready')
    snap = host.snapshot()['airpods']
    assert snap['mode'] == 'transparency' and snap['complete'] and not host.airpods.complete, snap
    await until(lambda: host.airpods.complete and host.airpods.mode == 'anc', 5, 'the real ones win')
    await until(lambda: host.s.headsets[ADDRS[1]]['airpods_last'].get('0D') == '02000000', 3, 'kept')
    tone.stop()
    await host.pump.stop()
    host, pods, _rx, tone = await connect('AirPods', lazy=True)
    host.airpods.AGAIN_S = (0.3,)
    host.s.airpods_spatial = 'head'
    await until(lambda: host.airpods.ready, what='ready with little')
    assert host.snapshot()['airpods']['mode'] is None and not host.snapshot()['airpods']['complete']
    await until(lambda: host.airpods.complete, 4, 'the rest after greeting again')
    await until(lambda: host.airpods.motion_service is not None, 8, 'motion')
    assert host.airpods.motion_service == 79 and host.airpods.sensors == {12, 15, 17}
    snap = host.snapshot()['airpods']
    assert snap['motion'] == 'on' and snap['mode'] == 'anc', snap
    # settings the AirPods 5 do not report: what was chosen here
    for ident in (aacp.C_CYCLE, aacp.C_MIC_SIDE):
        host.airpods.controls.pop(ident)
    assert host.snapshot()['airpods']['mic_side'] == 'auto' and len(host.snapshot()['airpods']['cycle']) == 3
    await host.airpods_set('cycle', ['anc', 'transparency'])
    host.airpods.controls.pop(aacp.C_CYCLE)
    assert host.snapshot()['airpods']['cycle'] == ['anc', 'transparency']
    # the stream stops (the other AirPod becomes the primary one): asked again
    pods.motion_on = False
    await until(lambda: pods.motion_on, 8, 'asked again')
    tone.stop()
    await host.pump.stop()
    print('late settings OK')


async def recognised():
    # renamed AirPods: the Device ID says Apple; the peer insists on retransmission mode
    host, pods, _rx, tone = await connect('Le cuffie', pnp_record(0x004C, 1),
                                          mode=l2cap.TransmissionMode.ENHANCED_RETRANSMISSION)
    await until(lambda: host.airpods.ready, 12, 'retransmission mode')
    assert host.s.headsets[ADDRS[1]]['apple'] is True
    tone.stop()
    await host.pump.stop()
    # somebody else's headphones: no channel attempt, nothing in the window
    host, _p, rx, tone = await connect('CMF Buds', pnp_record(0x2D01, 1), pods=False)
    await until(lambda: host.s.headsets[ADDRS[1]].get('apple') is False, what='not Apple')
    assert host.snapshot()['airpods'] is None
    tone.stop()
    await host.pump.stop()
    # AirPods that do not open the channel: the music does not care
    host, _p, rx, tone = await connect('AirPods', pods=False)
    await until(lambda: host.airpods.status == 'failed', 12, 'gives up')
    count = len(rx)
    await asyncio.sleep(0.4)
    assert len(rx) > count and host.state == 'streaming'
    tone.stop()
    await host.pump.stop()
    print('recognition OK')


async def main():
    protocol_checks()
    await controls()
    await microphone()
    await microphone(mic=False)
    await lazy()
    await recognised()
    print('AIRPODS OK')


if __name__ == '__main__':
    asyncio.run(main())
