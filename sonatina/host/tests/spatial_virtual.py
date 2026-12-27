"""1.4.0: the codec library's new parts: spatial audio (levels, direction, no clicks) and the
AAC-ELD decoder with lost and broken frames."""
import array, math, os, random, struct, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import sonatina_codecs as sc
from sonatina_eldmic import EldMic

BLOCK = 128
HERE = os.path.dirname(os.path.abspath(__file__))


def tone(freq, seconds, left=1.0, right=1.0, amp=6000):
    out = array.array('h')
    for i in range(int(48000 * seconds) // BLOCK * BLOCK):
        v = amp * math.sin(2 * math.pi * freq * i / 48000)
        out.append(int(v * left)); out.append(int(v * right))
    return out.tobytes()


def play(fx, pcm):
    out = b''.join(fx.process(pcm[i:i + BLOCK * 4], BLOCK) for i in range(0, len(pcm), BLOCK * 4))
    a = array.array('h'); a.frombytes(out)
    return a


def rms(a, side, start=0.3):
    s = a[side::2]
    s = s[int(len(s) * start):]
    return math.sqrt(sum(v * v for v in s) / len(s))


def main():
    lib = sc.CodecLib()
    assert lib.lib.sont_codec_version() == 9 and lib.has_eld
    # off: not one bit touched
    fx = sc.MusicEffects(lib)
    pcm = tone(440, 0.3)
    assert play(fx, pcm).tobytes() == pcm
    # loudness about the same with the sound in front, both ears equal
    for freq in (100, 440, 3000):
        fx = sc.MusicEffects(lib); fx.set_spatial(True, 0.0, 0.0)
        pcm = tone(freq, 0.5)
        a = play(fx, pcm)
        want = 6000 / math.sqrt(2)
        l, r = rms(a, 0), rms(a, 1)
        assert abs(20 * math.log10(l / want)) < 5 and abs(l - r) < 0.03 * l, (freq, l, r)
    # 1.4.3: a voice in the middle keeps its tone (it lost 10 dB around 1.4 kHz: "su iPhone
    # si sentono meglio", 27/12), and what is on one side only loses nothing either
    for freq in (100, 300, 800, 1200, 1500, 2000, 3000, 5000, 8000, 12000):
        fx = sc.MusicEffects(lib); fx.set_spatial(True, 0.0, 0.0)
        a = play(fx, tone(freq, 0.4))
        db = 20 * math.log10(rms(a, 0) / (6000 / math.sqrt(2)))
        assert -1.5 < db < -0.5, ('middle', freq, db)
        fx = sc.MusicEffects(lib); fx.set_spatial(True, 0.0, 0.0)
        a = play(fx, tone(freq, 0.4, 1.0, 0.0))
        db = 20 * math.log10(math.hypot(rms(a, 0), rms(a, 1)) / (6000 / math.sqrt(2)))
        assert -4.5 < db < 3.0 and rms(a, 0) > rms(a, 1), ('left', freq, db, rms(a, 0), rms(a, 1))
    print('tone OK')
    # head turned left: what was in front is now on the right, and the other way round
    levels = {}
    for degrees in (-90, 0, 90):
        fx = sc.MusicEffects(lib); fx.set_spatial(True, math.radians(degrees), 0.6)
        random.seed(1)
        mono = [random.randint(-6000, 6000) for _ in range(BLOCK * 200)]
        a = play(fx, struct.pack(f'<{len(mono) * 2}h', *[v for v in mono for _ in (0, 1)]))
        levels[degrees] = 20 * math.log10(rms(a, 1) / rms(a, 0))
    assert levels[90] > 6 and levels[-90] < -6 and abs(levels[0]) < 0.5, levels
    print('direction OK', {k: round(v, 1) for k, v in levels.items()})
    # switched on, turning, switched off: no jumps in a slow sine
    fx = sc.MusicEffects(lib)
    pcm = tone(200, 1.5)
    out = array.array('h')
    for n, i in enumerate(range(0, len(pcm), BLOCK * 4)):
        if n == 100: fx.set_spatial(True, 0.0, 0.6)
        if 150 <= n < 400 and n % 15 == 0: fx.set_spatial(True, math.sin(n / 40), 0.6)
        if n == 450: fx.set_spatial(False)
        out.frombytes(fx.process(pcm[i:i + BLOCK * 4], BLOCK))
    step = max(abs(out[i + 2] - out[i]) for i in range(0, len(out) - 2))
    limit = 6000 * 2 * math.pi * 200 / 48000
    assert step < limit * 2.5, (step, limit)
    print('no clicks OK', step, round(limit))
    # full scale noise: bounded, no wrap; nonsense values harmless
    fx = sc.MusicEffects(lib); fx.set_spatial(True, float('nan'), 9.0)
    noise = struct.pack('<9700h', *[random.choice((-32768, 32767)) for _ in range(9700)])   # last block cut short
    play(fx, noise)
    t = time.perf_counter()
    play(fx, tone(1000, 1.0))
    print(f'cost: {(time.perf_counter() - t) * 100:.1f} % of a core here')
    # conversation: down and back, exactly back
    fx = sc.MusicEffects(lib); fx.duck(0.2)
    pcm = tone(440, 1.0)
    a = play(fx, pcm)
    assert abs(rms(a, 0, 0.6) / (6000 / math.sqrt(2)) - 0.2) < 0.01
    fx.duck(1.0); play(fx, tone(440, 1.5))
    assert play(fx, pcm).tobytes() == pcm
    print('conversation OK')

    # AAC-ELD: a lost message is filled in, rubbish does not stop it
    units = [bytes.fromhex(x) for x in open(os.path.join(HERE, 'data', 'eld_1khz.txt')).read().split()]
    got = bytearray()
    mic = EldMic(lib.lib, got.extend, 0.0)

    def message(first, count, stamp):
        body = b''.join(struct.pack('<IB', stamp + 480 * i, len(units[first + i])) + units[first + i]
                        for i in range(count))
        return bytes.fromhex('040004005800') + b'\x01\x00' + bytes(14) + body
    mic.on_message(message(0, 8, 0))
    mic.on_message(message(8, 8, 8 * 480))
    mic.on_message(message(20, 8, 20 * 480))                  # 4 frames never arrived
    assert mic.frames_ok == 24 and mic.frames_lost == 4, mic.stats()
    mic.on_message(bytes.fromhex('040004005800010000000000000000000000000000000100000005ffffffffff'))
    mic.on_message(message(28, 8, 28 * 480)[:-10])           # cut short: the whole frames only
    seconds = len(got) / 4 / 48000
    assert mic.frames_ok >= 31 and 0.24 < seconds < 0.31, (mic.stats(), seconds)
    mic.close(); mic.on_message(message(0, 8, 0))
    print('AAC-ELD OK', mic.frames_ok, 'frames')


main()
print('SPATIAL OK')
