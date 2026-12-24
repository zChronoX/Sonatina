"""1.3.1: aptX losing a quarter of the audio for 20 s -> AAC on the same link, once."""
import asyncio, logging, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import sonatina_host as sh
from bumble import avdtp
from bumble.controller import Controller
from bumble.device import Device
from bumble.host import Host
from bumble.link import LocalLink
from bumble.core import PhysicalTransport
from bumble.transport.common import AsyncPipeSink
from e2e_virtual import aptx_sink_caps, aac_sink_caps, sbc_sink_caps

logging.basicConfig(level=logging.INFO, format="%(levelname).1s %(name)s: %(message)s")
logging.getLogger("bumble").setLevel(logging.ERROR)


async def main():
    addrs = ['F0:F1:F2:F3:F4:F5', '98:80:BB:41:8B:A7']
    link = LocalLink()
    ctrls = [Controller(f'C{i}', link=link, public_address=a) for i, a in enumerate(addrs)]
    devs = [Device(address=a, host=Host(c, AsyncPipeSink(c))) for a, c in zip(addrs, ctrls)]
    for d in devs:
        d.classic_enabled = True
        await d.power_on()
    rx = {'aptX': [], 'AAC': [], 'SBC': []}
    def on_avdtp(server):
        for name, caps in (('aptX', aptx_sink_caps(False)), ('AAC', aac_sink_caps()), ('SBC', sbc_sink_caps())):
            server.add_sink(caps).on('rtp_packet', rx[name].append)
    avdtp.Listener.for_device(devs[1]).on('connection', on_avdtp)
    host = sh.SonatinaHost(sh.Settings(codec='aptx', address=addrs[1], tone=True, allow_unknown=True))
    async def nosec(c): return None
    host._secure = nosec
    notices = []
    host.on_notice = notices.append
    host.attach(devs[0])
    tone = sh.ToneSource(host.ring); tone.start()
    await asyncio.gather(devs[0].connect(addrs[1], transport=PhysicalTransport.BR_EDR),
                         devs[1].accept(devs[0].public_address))
    for _ in range(50):
        await asyncio.sleep(0.1)
        if host.state == 'streaming':
            break
    assert host.pump.encoder.name.startswith('aptX'), host.pump.encoder.name
    conn = host.connection
    fb = host.fallback
    t = [0.0]
    fb.clock = lambda: t[0]

    async def second(lost_share):
        t[0] += 1.0
        host.pump.radio_dropped += int(lost_share / host.pump.packet_s)
        await fb.tick()

    await second(0)                              # new stream seen
    for _ in range(40):
        await second(0.1)                         # 10 %: tolerated
    assert host.pump.encoder.name.startswith('aptX') and fb.override is None
    for _ in range(25):
        await second(0.5)                         # half the audio lost
        if fb.override:
            break
    await asyncio.sleep(1.0)
    assert fb.override == (addrs[1], 'aac'), fb.override
    assert host.connection is conn and host.state == 'streaming', 'same link'
    assert host.pump.encoder.name == 'AAC' and len(rx['AAC']) > 10, (host.pump.encoder.name, len(rx['AAC']))
    assert notices and 'AAC' in notices[0], notices
    assert host.snapshot()['fallback'] == {'codec': 'aac'}
    assert host.s.headsets[addrs[1]].get('codec') in (None, 'aptx'), 'the preference is not changed'
    print('fell back to AAC on the same link:', notices[0])
    # AAC adapts by itself: no further fallback even with losses
    for _ in range(60):
        await second(0.5)
    assert host.pump.encoder.name == 'AAC'
    # 1.4.0: the change does not work on the running link (20 and 23/12): we reconnect, and
    # the lighter codec must still be chosen there; the notice comes when it really plays
    fb.reset()
    notices.clear()
    await host.set_codec(addrs[1], 'aptx')
    await asyncio.sleep(0.5)
    assert host.pump.encoder.name.startswith('aptX')

    async def never_answers():
        raise asyncio.TimeoutError()
    host.stream.stop = never_answers
    await second(0)
    for _ in range(40):
        await second(0.5)
        if fb.override:
            break
    assert host.state in ('error', 'idle') and fb.override == (addrs[1], 'aac') and not notices, (host.state, notices)
    for _ in range(30):
        await asyncio.sleep(0.1)
        if host.connection is None:
            break
    assert host.connection is None and fb.override == (addrs[1], 'aac'), 'kept across our reconnection'
    await devs[0].connect(addrs[1], transport=PhysicalTransport.BR_EDR)
    for _ in range(50):
        await asyncio.sleep(0.1)
        if host.state == 'streaming':
            break
    assert host.pump.encoder.name == 'AAC', host.pump.encoder.name
    await second(0)
    assert len(notices) == 1 and 'AAC' in notices[0], notices
    await host.connection.disconnect()          # a normal disconnection: the preference is back
    await asyncio.sleep(0.2)
    assert fb.override is None and fb.codec_for(addrs[1]) is None
    print('override kept across our own reconnection only OK')
    # switched off: nothing happens
    host.fallback.reset()
    host.s.codec_fallback = False
    assert fb.codec_for(addrs[1]) is None
    print('reset / toggle OK')
    tone.stop()
    print('FALLBACK OK')

asyncio.run(main())
