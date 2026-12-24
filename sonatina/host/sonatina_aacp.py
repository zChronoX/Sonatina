"""AACP, the control protocol of the AirPods: packets in and out, nothing else (1.4.0).

L2CAP channel on PSM 0x1001. After a handshake every message is
    04 00 04 00  opcode (LE16)  payload
Written from the protocol as documented by the reverse-engineering community (LibrePods'
notes and the Wireshark dissectors); no code of those projects is used here. Everything in
this module is a pure function: bytes to Python values and back.
"""
from __future__ import annotations

import math
import struct
from dataclasses import dataclass

PSM = 0x1001
APPLE_BLUETOOTH_VENDOR = 0x004C       # Bluetooth SIG id
APPLE_USB_VENDOR = 0x05AC

HEADER = b"\x04\x00\x04\x00"
HANDSHAKE = bytes.fromhex("00000400010002000000000000000000")
HANDSHAKE_ACK = b"\x01\x00\x04\x00"
FEATURES = bytes.fromhex("040004004d00d700000000000000")
NOTIFICATIONS = bytes.fromhex("040004000f00ffffffff")
MIC_START = bytes.fromhex("04000400580000000900000182000000049600")
MIC_STOP = bytes.fromhex("040004005800000002000301")

OP_CAPABILITIES = 0x02
OP_BATTERY = 0x04
OP_EAR = 0x06
OP_BUD_ROLE = 0x08
OP_CONTROL = 0x09
OP_AUDIO_SOURCE = 0x0E
OP_RTBUDDY = 0x17
OP_STEM = 0x19
OP_RENAME = 0x1A
OP_INFORMATION = 0x1D
OP_FEATURES_ACK = 0x2B
OP_CONVERSATION = 0x4B
OP_SLEEP = 0x57
OP_MIC = 0x58

# control ids (opcode 0x09)
C_MIC_SIDE = 0x01
C_EAR_DETECTION = 0x0A
C_MODE = 0x0D
C_HOLD_ACTION = 0x16
C_PRESS_SPEED = 0x17
C_HOLD_DURATION = 0x18
C_CYCLE = 0x1A
C_ONE_BUD_ANC = 0x1B
C_TONE_VOLUME = 0x1F
C_SWIPE_INTERVAL = 0x23
C_VOLUME_SWIPE = 0x25
C_PERSONAL_VOLUME = 0x26
C_CONVERSATION = 0x28
C_ADAPTIVE_LEVEL = 0x2E
C_ALLOW_OFF = 0x34
C_SLEEP = 0x35
C_RAW_GESTURES = 0x39

MODES = {1: "off", 2: "anc", 3: "transparency", 4: "adaptive"}
MODE_VALUES = {name: value for value, name in MODES.items()}
CYCLE_BITS = {"off": 1, "anc": 2, "transparency": 4, "adaptive": 8}
MIC_SIDES = {0: "auto", 1: "right", 2: "left"}

# name -> control id of the settings that are plain on/off switches on the AirPods
SWITCHES = {"ear_detection": C_EAR_DETECTION, "one_bud_anc": C_ONE_BUD_ANC,
            "volume_swipe": C_VOLUME_SWIPE, "personal_volume": C_PERSONAL_VOLUME,
            "conversation": C_CONVERSATION, "allow_off": C_ALLOW_OFF, "sleep": C_SLEEP}
# name -> (control id, lowest, highest)
NUMBERS = {"tone_volume": (C_TONE_VOLUME, 15, 100), "press_speed": (C_PRESS_SPEED, 0, 2),
           "hold_duration": (C_HOLD_DURATION, 0, 2), "swipe_interval": (C_SWIPE_INTERVAL, 0, 2)}

MODELS = {
    "A2032": "AirPods 2", "A2031": "AirPods 2", "A1523": "AirPods 1", "A1722": "AirPods 1",
    "A2565": "AirPods 3", "A2564": "AirPods 3",
    "A3050": "AirPods 4", "A3053": "AirPods 4", "A3054": "AirPods 4",
    "A3055": "AirPods 4 ANC", "A3056": "AirPods 4 ANC", "A3057": "AirPods 4 ANC",
    "A3531": "AirPods 5", "A3532": "AirPods 5", "A3533": "AirPods 5",
    "A3439": "AirPods 5", "A3440": "AirPods 5", "A3441": "AirPods 5",
    "A2083": "AirPods Pro", "A2084": "AirPods Pro",
    "A2931": "AirPods Pro 2", "A2698": "AirPods Pro 2", "A2699": "AirPods Pro 2",
    "A3047": "AirPods Pro 2", "A3048": "AirPods Pro 2", "A3049": "AirPods Pro 2",
    "A3063": "AirPods Pro 3", "A3064": "AirPods Pro 3", "A3065": "AirPods Pro 3",
    "A2096": "AirPods Max", "A3184": "AirPods Max", "A3454": "AirPods Max 2",
}


def message(opcode: int, payload: bytes) -> bytes:
    return HEADER + struct.pack("<H", opcode) + payload


def control(ident: int, *values: int) -> bytes:
    data = bytes(v & 0xFF for v in values)[:4]
    return message(OP_CONTROL, bytes([ident]) + data + bytes(4 - len(data)))


def switch(ident: int, on: bool) -> bytes:
    return control(ident, 1 if on else 2)


def rename(name: str) -> bytes:
    raw = name.encode("utf-8")[:32]
    raw = raw.decode("utf-8", "ignore").encode("utf-8")      # never half a character
    return message(OP_RENAME, bytes([0x01, len(raw), 0x00]) + raw)


def opcode_of(sdu: bytes) -> int | None:
    """None when it is not a message (handshake answer, something new)."""
    if len(sdu) < 6 or sdu[0] != 0x04 or sdu[2] != 0x04:
        return None
    return int.from_bytes(sdu[4:6], "little")


# ----------------------------------------------------------------------------- notifications
def parse_battery(payload: bytes) -> dict[str, dict]:
    """{"left": {"percent", "charging"}, ...}; parts that are not connected are left out."""
    parts = {4: "left", 2: "right", 8: "case", 1: "single"}
    out: dict[str, dict] = {}
    for i in range(payload[0] if payload else 0):
        item = payload[1 + 5 * i:6 + 5 * i]
        if len(item) < 5:
            break
        name, level, status = parts.get(item[0]), item[2], item[3]
        if name is None or status == 4 or level > 100:       # 4: disconnected
            continue
        out[name] = {"percent": level, "charging": status == 1}
    return out


def first_bud(payload: bytes) -> str | None:
    """The bud listed first in a battery message is the primary one."""
    for i in range(payload[0] if payload else 0):
        item = payload[1 + 5 * i:6 + 5 * i]
        if item[:1] in (b"\x04", b"\x02"):
            return "left" if item[0] == 4 else "right"
    return None


def parse_ear(payload: bytes, primary: str) -> dict[str, str] | None:
    states = {0: "in", 1: "out", 2: "case"}
    if len(payload) < 2:
        return None
    first, second = states.get(payload[0], "out"), states.get(payload[1], "out")
    return {"left": first, "right": second} if primary == "left" else {"left": second, "right": first}


def parse_information(payload: bytes) -> dict[str, str]:
    """Name, model, serials, firmware: zero-terminated strings after a short header."""
    start = 0
    while start < len(payload) and (payload[start] < 0x20 or start < 4):
        start += 1
    texts = [t.decode("utf-8", "replace") for t in payload[start:].split(b"\x00")]
    keys = ("name", "model", "manufacturer", "serial", "firmware", "firmware2", "hardware",
            "updater", "left_serial", "right_serial", "version")
    out = {key: text for key, text in zip(keys, texts) if text}
    model = out.get("model", "")
    out["model_name"] = MODELS.get(model, model)
    return out


def parse_stem(payload: bytes) -> tuple[str, str] | None:
    """(press, bud)"""
    presses = {5: "single", 6: "double", 7: "triple", 8: "long"}
    if len(payload) < 2 or payload[0] not in presses:
        return None
    return presses[payload[0]], "left" if payload[1] == 1 else "right"


def conversation_gain(payload: bytes) -> float | None:
    """How loud the music should be while somebody is talking (1.0 = as before)."""
    if len(payload) < 4:
        return None
    level = payload[3]
    if level in (1, 2):
        return 0.2
    if level == 3:                 # stopped talking: half way back
        return 0.5
    if level >= 8:
        return 1.0
    return None


# ----------------------------------------------------------------------------- microphone
def is_mic_audio(sdu: bytes) -> bool:
    return len(sdu) >= 8 and opcode_of(sdu) == OP_MIC and sdu[6:8] == b"\x01\x00"


def mic_units(sdu: bytes) -> list[tuple[int, bytes]]:
    """[(timestamp, AAC-ELD access unit)] of one microphone message."""
    out, at = [], 22
    while at + 5 <= len(sdu):
        stamp, size = struct.unpack_from("<IB", sdu, at)
        unit = sdu[at + 5:at + 5 + size]
        if len(unit) < size:
            break
        out.append((stamp, bytes(unit)))
        at += 5 + size
    return out


# ----------------------------------------------------------------------------- head motion
SENSOR_WX = 0x00100000
DEVMOTION6 = 16
CMA = 15
ACTIVITY = 14
CMA_COMMAND = 79


def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _fields(data: bytes) -> list[tuple[int, int | bytes]]:
    """Top-level protobuf fields (varint and length-delimited; others skipped)."""
    out: list[tuple[int, int | bytes]] = []
    at = 0

    def varint() -> int:
        nonlocal at
        value = shift = 0
        while True:
            b = data[at]
            at += 1
            value |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                return value
            if shift > 63:
                raise ValueError("varint")

    while at < len(data):
        tag = varint()
        kind = tag & 7
        if kind == 0:
            out.append((tag >> 3, varint()))
        elif kind == 2:
            size = varint()
            if at + size > len(data):
                raise ValueError("length")
            out.append((tag >> 3, data[at:at + size]))
            at += size
        elif kind in (1, 5):
            at += 8 if kind == 1 else 4
        else:
            raise ValueError("wire type")
    return out


def sensor_interval(service: int, interval_us: int, seq: int) -> bytes:
    """Asks a sensor service for a report every interval_us (0 = stop)."""
    config = b"\x01" + struct.pack("<I", interval_us)
    setting = b"\x08" + _varint(service) + b"\x10\x02" + b"\x1a" + _varint(len(config)) + config
    data = b"\x08" + _varint(seq) + b"\x42" + _varint(len(setting)) + setting
    return message(OP_RTBUDDY, struct.pack("<IH", SENSOR_WX, len(data)) + data)


@dataclass
class Motion:
    quaternion: tuple[float, float, float, float]     # x, y, z, w (sensor axes)
    rate: tuple[float, float, float]
    timestamp_us: int
    sequence: int


def request_descriptors(seq: int) -> bytes:
    """Asks the AirPods to announce their sensor services again."""
    data = b"\x08" + _varint(seq) + b"\x22\x00"
    return message(OP_RTBUDDY, struct.pack("<IH", SENSOR_WX, len(data)) + data)


@dataclass
class Sensors:
    """What an RTBuddy sensor message says, besides the motion itself."""
    announced: dict[int, bytes]                       # service -> its description
    ready: list[int]                                  # services acknowledged as running
    reports: list[tuple[int, bytes]]                  # (service, raw report)


def parse_sensors(payload: bytes) -> Sensors:
    out = Sensors({}, [], [])
    if len(payload) < 6:
        return out
    descriptor, size = struct.unpack_from("<IH", payload)
    if descriptor != SENSOR_WX:
        return out
    try:
        for number, value in _fields(payload[6:6 + size]):
            if not isinstance(value, bytes):
                continue
            if number in (5, 7, 12):
                inner = dict(_fields(value))
                service = inner.get(1)
                if not isinstance(service, int):
                    continue
                body = inner.get(2 if number == 5 else 3, b"")
                if number == 12:
                    out.ready.append(service)
                elif isinstance(body, bytes) and number == 5:
                    out.announced[service] = body
                elif isinstance(body, bytes):
                    out.reports.append((service, body))
    except (ValueError, IndexError):
        pass
    return out


def parse_motion(payload: bytes) -> Motion | None:
    """A head motion report out of an RTBuddy message (payload after the opcode)."""
    if len(payload) < 6:
        return None
    descriptor, size = struct.unpack_from("<IH", payload)
    if descriptor != SENSOR_WX:
        return None
    try:
        for number, value in _fields(payload[6:6 + size]):
            if number != 7 or not isinstance(value, bytes):
                continue
            command = dict(_fields(value))
            report = command.get(3)
            if command.get(1) in (DEVMOTION6, CMA, ACTIVITY) and isinstance(report, bytes):
                return _motion_report(report[9:])          # 9: header of the service
    except (ValueError, IndexError):
        return None
    return None


def _motion_report(r: bytes) -> Motion | None:
    if not r or (r[0] == 3 and len(r) != 49) or (r[0] >= 4 and len(r) != 47) or r[0] < 3:
        return None
    if int.from_bytes(r[1:3], "little") & 0x0080:         # dropped
        return None
    x, y, z = (v / 32767 for v in struct.unpack_from("<3h", r, 11))
    if x == y == z == 0:
        return None
    w = math.sqrt(max(0.0, 1.0 - x * x - y * y - z * z))
    rx, ry, rz = (v / 512 for v in struct.unpack_from("<3h", r, 17))
    return Motion((x, y, z, w), (rx, ry, rz), int.from_bytes(r[3:11], "little"),
                  int.from_bytes(r[45:47], "little"))


def quat_mul(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (aw * bx + ax * bw + ay * bz - az * by, aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw, aw * bw - ax * bx - ay * by - az * bz)


def head_yaw(reference, now) -> float:
    """Radians turned to the left since `reference`. The sensor sits tilted in the ear: the
    axis pointing up is about 0.78 x + 0.62 y of its frame, with the sign reversed."""
    rx, ry, rz, rw = reference
    x, y, _z, w = quat_mul((-rx, -ry, -rz, rw), now)
    up = -(0.78 * x + 0.62 * y)
    angle = 2.0 * math.atan2(up, w)
    return math.atan2(math.sin(angle), math.cos(angle))
