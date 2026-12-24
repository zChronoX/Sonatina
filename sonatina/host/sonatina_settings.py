"""Sonatina settings (settings.json in %LOCALAPPDATA%\\Sonatina)."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field

log = logging.getLogger("sonatina")


@dataclass
class Settings:
    transport: str = "usb:0BDA:8771"
    address: str = ""             # preferred headset ("" = the first paired one)
    codec: str = "ldac"           # preferred codec: ldac | aptx_hd | aptx | aac | sbc (per headset
                                  # in `headsets`); unsupported -> the next one in CODEC_CHAIN
    aac_bitrate: int = 256000     # AAC target, lowered to fit the headset MTU and max bitrate
    ldac_quality: str = "sq"      # hq | sq | mq
    sbc_max_bitpool: int = 53
    capture: str = "CABLE Output"
    volume_endpoint: str = "VB-Audio Virtual Cable"
    tone: bool = False
    stats: bool = True
    allow_unknown: bool = False   # accept connections from headsets we never paired
    audio_configured: bool = False  # VB-CABLE already made the default output once
    absolute_volume: bool = True  # AVRCP: volume on the headset when it supports it
    low_latency: bool = False     # smaller jitter buffer and packets (games, video)
    media_keys: bool = True       # AVRCP: headset buttons -> Windows media keys
    ldac_adaptive: bool = True    # adaptive quality (LDAC, SBC, AAC): lower the bitrate while the
                                  # radio cannot keep up (name kept from 1.0 for saved settings)
    headsets: dict = field(default_factory=dict)  # "AA:BB:..": {"name", "codec", "ldac_quality"}
    hfp_mode: str = "auto"        # headset microphone: auto (when an app opens the virtual mic) |
                                  # on (call mode whenever connected) | off (no HFP, no SCO)
    hfp_msbc: bool = True         # wide-band speech (mSBC 16 kHz) when the headset has it
    mic_device: str = ""          # virtual cable for the microphone ("" = first found of
                                  # CABLE-A, Hi-Fi Cable, Steam Streaming Microphone)
    mic_gain_db: float = 6.0      # headset microphones are quiet
    sco_alt: int = 2              # USB alternate setting for CVSD (2 = one 16-bit link)
    sco_alt_msbc: int = 1         # USB alternate setting for mSBC (transparent, 24-byte packets)
    # automatic Windows output (sonatina_output)
    auto_output: bool = True      # headphones on: "Sonatina Audio"; off: the fallback below
    pause_on_disconnect: bool = True
    fallback_output: str = ""     # endpoint id chosen by the user ("" = automatic)
    fallback_output_name: str = ""
    last_output: str = ""         # the last real output the user had (automatic fallback)
    last_output_name: str = ""
    # radio (sonatina_radio)
    wifi_avoid: bool = True       # keep Bluetooth off the channels of nearby 2.4 GHz Wi-Fi
    wifi_channel: int = 0         # Wi-Fi channel to avoid chosen by hand (0 = from the PC's Wi-Fi)
    # headset battery and voice (1.2.0)
    hfp_battery: bool = True      # HF indicators: the headset reports its battery
    mic_denoise: str = "normal"   # off | normal | strong (RNNoise)
    mic_agc: bool = True          # automatic level instead of the fixed mic_gain_db
    mic_gate: bool = False        # silence between words
    # 1.3.0
    codec_switch_live: bool = True  # codec change on the running link (no reconnection)
    bt_conflict_check: bool = True  # tell when the headphones are connected to Windows' Bluetooth
    cable_rename_hint: bool = True  # suggest renaming the cable "Sonatina Audio"
    codec_fallback: bool = True   # 1.3.1: lighter adaptive codec when aptX keeps breaking up
    capture_loopback: bool = True  # 1.3.1: loopback of the cable, no microphone icon
    # AirPods (1.4.0)
    airpods_controls: bool = True  # the control channel (battery L/R/case, modes, ears...)
    airpods_ear_pause: bool = True  # pause when one comes out of the ear, play when it is back
    airpods_duck: bool = True     # conversation awareness lowers the music
    airpods_hires_mic: bool = False  # experimental: AAC-ELD microphone while the music plays
    airpods_spatial: str = "off"  # experimental: off | fixed | head (follows the head)
    airpods_spatial_room: int = 60  # 0..100: how much of the virtual room
    airpods_spatial_invert: bool = False  # the sound turns the wrong way: other sign
    setup_done: bool = False      # the setup guide (M6) was finished or skipped
    low_latency_mode: str = ""    # off | on | apps ("" = from low_latency, 1.2 settings)
    low_latency_apps: list = field(default_factory=list)   # exe names, mode "apps"


SAVED_FIELDS = ("transport", "address", "codec", "ldac_quality", "sbc_max_bitpool", "aac_bitrate",
                "capture",
                "volume_endpoint", "headsets", "audio_configured", "absolute_volume", "media_keys", "low_latency",
                "ldac_adaptive",
                "hfp_mode", "hfp_msbc", "mic_device", "mic_gain_db", "sco_alt", "sco_alt_msbc",
                "auto_output", "pause_on_disconnect", "fallback_output", "fallback_output_name",
                "last_output", "last_output_name", "wifi_avoid", "wifi_channel",
                "hfp_battery", "mic_denoise", "mic_agc", "mic_gate",
                "codec_switch_live", "bt_conflict_check", "cable_rename_hint",
                "low_latency_mode", "low_latency_apps", "setup_done", "capture_loopback",
                "codec_fallback", "airpods_controls", "airpods_ear_pause", "airpods_duck",
                "airpods_hires_mic", "airpods_spatial", "airpods_spatial_room", "airpods_spatial_invert")


def load_settings(path: str) -> Settings:
    s = Settings()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        for key in SAVED_FIELDS:
            if key in data:
                setattr(s, key, data[key])
    except FileNotFoundError:
        pass
    except Exception as error:
        log.warning("settings %s unreadable (%r): using defaults", path, error)
    return s


def save_settings(s: Settings, path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({key: getattr(s, key) for key in SAVED_FIELDS}, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
