"""Tidy the audio devices Sonatina uses (1.3.1).

Giovanni, 2026-12-13: "ci sono troppe uscite audio, troppi VB-CABLE: ne dobbiamo avere
uno per l'audio di Sonatina e uno per il microfono, il resto via; lascia il monitor e gli
altoparlanti Realtek". In his Windows: "CABLE In 16 Ch (2- …)", "Altoparlanti (2- …)"
and a second VB-CABLE that came and went between boots ("Sonatina Audio (VB-Audio Virtual
Cable)" one day, "Altoparlanti (2- VB-Audio Virtual Cable)" the next), plus the
microphone cable's own playback end.

What tidying does, touching only VB-Audio devices:
* VB-CABLE: one stereo playback end, named "Sonatina Audio" (where Windows plays);
  "CABLE In 16 Ch" hidden; its recording end "CABLE Output" hidden too once Sonatina
  takes the audio by loopback (1.3.1), so it is not offered as a microphone;
* Hi-Fi Cable: the recording end is the microphone apps use, named "Sonatina Microfono";
  its playback end cannot go (it is how Sonatina feeds the microphone), it is named
  "Sonatina interno" so nobody picks it as speakers;
* copies: other copies of the same cable that are active get hidden; copies Windows
  remembers but are not plugged in ("ghost" devices, the ones that came back on some
  boots) are removed, like Device Manager does with hidden devices - only when one copy
  of that cable is present, never the last one.

"Hidden" is Windows' own "Disable" of the Sound control panel: undone there with
"Show disabled devices" -> Enable. Renaming and removing need administrator rights, so
the work is done by Sonatina.exe --tidy-audio started elevated (installer, or the Home
banner after a UAC prompt). The plan is computed without rights first, so the window can
show exactly what will happen.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from dataclasses import dataclass, field

log = logging.getLogger("sonatina")

CABLE_KEY = "VB-Audio Virtual Cable"
MIC_KEY = "VB-Audio Hi-Fi Cable"
CABLE_NAME = "Sonatina Audio"
MIC_NAME = "Sonatina Microfono"
MIC_FEED_NAME = "Sonatina interno"
ACTIVE, DISABLED, NOTPRESENT, UNPLUGGED = 1, 2, 4, 8
PKEY_DEVICE_DESC = ("{a45c254e-df1c-4efd-8020-67d146a850e0}", 2)


@dataclass
class Ep:
    id: str
    name: str
    flow: str          # "render" | "capture"
    state: int = ACTIVE

    @property
    def desc(self) -> str:
        """The part before the driver's brackets: "Altoparlanti" in "Altoparlanti (2- …)"."""
        i = self.name.rfind(" (")
        return self.name[:i] if i > 0 and self.name.endswith(")") else self.name

    @property
    def copy(self) -> str:
        """The driver part: "2- VB-Audio Virtual Cable" tells one copy from the other."""
        m = re.search(r"\(([^()]*)\)\s*$", self.name)
        return m.group(1) if m else ""


@dataclass
class Action:
    kind: str            # rename | hide | show | remove
    target: str          # endpoint id or device instance id
    name: str            # what the user recognises
    new_name: str = ""
    it: str = ""
    en: str = ""


@dataclass
class Plan:
    actions: list[Action] = field(default_factory=list)

    def labels(self) -> list[dict]:
        return [{"it": a.it, "en": a.en, "kind": a.kind} for a in self.actions]


def is_16ch(name: str) -> bool:
    return re.search(r"16\s*ch\b", name.lower()) is not None


def _cable_plan(eps: list[Ep], key: str, loopback: bool, plan: Plan) -> None:
    render = [e for e in eps if e.flow == "render" and e.state == ACTIVE and key.lower() in e.name.lower()]
    capture = [e for e in eps if e.flow == "capture" and e.state == ACTIVE and key.lower() in e.name.lower()]
    stereo = [e for e in render if not is_16ch(e.name)]
    keeper = stereo[0] if stereo else None
    if keeper is None:          # the copy left was hidden by us as "extra": it is needed now
        for e in eps:
            if e.state == DISABLED and key.lower() in e.name.lower() and not is_16ch(e.name) \
                    and (e.flow == "render" or key == MIC_KEY):
                plan.actions.append(Action("show", e.id, e.name, it=f"Mostro di nuovo «{e.name}» (serve)",
                                           en=f"Show “{e.name}” again (needed)"))
        return
    is_mic = key == MIC_KEY
    for e in render:
        if is_16ch(e.name):
            plan.actions.append(Action("hide", e.id, e.name, it=f"Nascondo «{e.name}» (non serve)",
                                       en=f"Hide “{e.name}” (not needed)"))
        elif e is not keeper:
            plan.actions.append(Action("hide", e.id, e.name, it=f"Nascondo «{e.name}» (copia in più)",
                                       en=f"Hide “{e.name}” (extra copy)"))
    if keeper is not None:
        want = MIC_FEED_NAME if is_mic else CABLE_NAME
        if not keeper.desc.lower().startswith(want.lower()):
            plan.actions.append(Action("rename", keeper.id, keeper.name, want,
                                       it=f"Rinomino «{keeper.name}» in «{want}»",
                                       en=f"Rename “{keeper.name}” to “{want}”"))
    for e in capture:
        same_copy = keeper is not None and e.copy == keeper.copy and not is_16ch(e.name)
        if not same_copy:
            plan.actions.append(Action("hide", e.id, e.name, it=f"Nascondo «{e.name}» (copia in più)",
                                       en=f"Hide “{e.name}” (extra copy)"))
        elif is_mic:
            if not e.desc.lower().startswith(MIC_NAME.lower()):
                plan.actions.append(Action("rename", e.id, e.name, MIC_NAME,
                                           it=f"Rinomino il microfono «{e.name}» in «{MIC_NAME}»",
                                           en=f"Rename the microphone “{e.name}” to “{MIC_NAME}”"))
        elif loopback:          # Sonatina no longer records it: not a microphone to offer
            plan.actions.append(Action("hide", e.id, e.name,
                                       it=f"Nascondo «{e.name}» dagli ingressi (Sonatina non lo usa più)",
                                       en=f"Hide “{e.name}” from the inputs (Sonatina no longer uses it)"))


def _ghost_plan(devnodes: list[dict], plan: Plan) -> None:
    for product in (CABLE_KEY, MIC_KEY):
        nodes = [d for d in devnodes if product.lower() in str(d.get("FriendlyName", "")).lower()]
        present = [d for d in nodes if d.get("Present")]
        if not present:
            continue                         # never remove the last copy
        for d in nodes:
            if not d.get("Present"):
                plan.actions.append(Action("remove", str(d["InstanceId"]), str(d.get("FriendlyName")),
                                           it=f"Rimuovo una copia fantasma di «{product}» (non collegata)",
                                           en=f"Remove a ghost copy of “{product}” (not plugged in)"))
        # the driver installed twice (2026-12-24): Windows starts one copy or the other at
        # each boot. One is enough: keep a working one
        present.sort(key=lambda d: (d.get("Status") != "OK", str(d.get("InstanceId"))))
        for d in present[1:]:
            plan.actions.append(Action("remove", str(d["InstanceId"]), str(d.get("FriendlyName")),
                                       it=f"Rimuovo la seconda installazione di «{product}»",
                                       en=f"Remove the second installation of “{product}”"))


def make_plan(eps: list[Ep], devnodes: list[dict], loopback: bool) -> Plan:
    plan = Plan()
    _cable_plan(eps, CABLE_KEY, loopback, plan)
    _cable_plan(eps, MIC_KEY, loopback, plan)
    _ghost_plan(devnodes, plan)
    return plan


# -------------------------------------------------------------------------- Windows side
def list_endpoints() -> list[Ep]:
    """Every audio endpoint in every state (render and capture)."""
    from pycaw.constants import EDataFlow
    from pycaw.pycaw import AudioUtilities

    from sonatina_common import com_init
    com_init()
    enumerator = AudioUtilities.GetDeviceEnumerator()
    out: list[Ep] = []
    for flow, value in (("render", EDataFlow.eRender.value), ("capture", EDataFlow.eCapture.value)):
        coll = enumerator.EnumAudioEndpoints(value, 0x0F)
        for i in range(coll.GetCount()):
            dev = coll.Item(i)
            try:
                name = AudioUtilities.CreateDevice(dev).FriendlyName or ""
            except Exception:
                name = ""
            out.append(Ep(dev.GetId(), name, flow, dev.GetState()))
    return out


def list_devnodes() -> list[dict]:
    """VB-Audio devices in Device Manager, plugged in or not (PowerShell Get-PnpDevice)."""
    if sys.platform != "win32":
        return []
    script = ("Get-PnpDevice -Class MEDIA | Where-Object { $_.FriendlyName -like '*VB-Audio*' } | "
              "Select-Object InstanceId,FriendlyName,Status,Present | ConvertTo-Json -Compress")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, timeout=30,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    text = result.stdout.strip()
    if not text:
        return []
    data = json.loads(text)
    return data if isinstance(data, list) else [data]


def inventory_line(eps: list[Ep], devnodes: list[dict] | None = None) -> str:
    names = {ACTIVE: "on", DISABLED: "hidden", NOTPRESENT: "absent", UNPLUGGED: "unplugged"}
    vb = [f"{e.flow[0]}:{e.name or '?'}={names.get(e.state, e.state)}" for e in eps if "vb-audio" in e.name.lower()]
    line = "; ".join(vb) or "no VB-Audio endpoints"
    if devnodes is not None:
        line += " | devices: " + "; ".join(
            f"{d.get('InstanceId')}={'present ' + str(d.get('Status')) if d.get('Present') else 'ghost'}"
            for d in devnodes)
    return line


def _policy_config():
    import comtypes
    from pycaw.api.policyconfig import IPolicyConfig
    from pycaw.constants import CLSID_CPolicyConfigClient
    return comtypes.CoCreateInstance(CLSID_CPolicyConfigClient, IPolicyConfig, comtypes.CLSCTX_ALL)


def set_visible(endpoint_id: str, visible: bool) -> None:
    from sonatina_common import com_init
    com_init()
    _policy_config().SetEndpointVisibility(endpoint_id, bool(visible))


def rename_endpoint(endpoint_id: str, new_name: str) -> None:
    from comtypes import GUID
    from comtypes.automation import VT_LPWSTR
    from pycaw.api.mmdeviceapi.depend.structures import PROPERTYKEY, PROPVARIANT
    from pycaw.pycaw import AudioUtilities

    from sonatina_common import com_init
    com_init()
    dev = AudioUtilities.GetDeviceEnumerator().GetDevice(endpoint_id)
    store = dev.OpenPropertyStore(2)            # STGM_READWRITE
    key = PROPERTYKEY()
    key.fmtid = GUID(PKEY_DEVICE_DESC[0])
    key.pid = PKEY_DEVICE_DESC[1]
    value = PROPVARIANT()
    value.vt = VT_LPWSTR
    value.union.pwszVal = new_name
    store.SetValue(key, value)
    store.Commit()


def remove_device(instance_id: str) -> None:
    result = subprocess.run(["pnputil.exe", "/remove-device", instance_id], capture_output=True, text=True,
                            timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode != 0:
        raise RuntimeError((result.stdout + result.stderr).strip()[-300:])


def current_plan(loopback: bool, with_devices: bool = True) -> Plan:
    return make_plan(list_endpoints(), list_devnodes() if with_devices else [], loopback)


def apply(plan: Plan) -> list[tuple[Action, str | None]]:
    """Runs the plan (administrator). [(action, error or None)]."""
    done = []
    for a in plan.actions:
        try:
            if a.kind == "rename":
                rename_endpoint(a.target, a.new_name)
            elif a.kind in ("hide", "show"):
                set_visible(a.target, a.kind == "show")
            elif a.kind == "remove":
                remove_device(a.target)
            log.info("tidy: %s %s%s: ok", a.kind, a.name, f" -> {a.new_name}" if a.new_name else "")
            done.append((a, None))
        except Exception as error:
            log.warning("tidy: %s %s failed: %r", a.kind, a.name, error)
            done.append((a, repr(error)))
    return done


def reveal_cable_capture(key: str = CABLE_KEY) -> bool:
    """Undoes the hiding of "CABLE Output" when Sonatina has to record it again (loopback
    not available). True if something was shown again."""
    shown = False
    for e in list_endpoints():
        if e.flow == "capture" and e.state == DISABLED and key.lower() in e.name.lower() and not is_16ch(e.name):
            try:
                set_visible(e.id, True)
                log.info('"%s" shown again (Sonatina records it)', e.name)
                shown = True
            except Exception as error:
                log.warning('cannot show "%s" again (%r): Sound settings -> enable it', e.name, error)
    return shown


def run_elevated(loopback: bool) -> bool:
    """Starts Sonatina.exe --tidy-audio as administrator and waits for it (UAC prompt).
    False when refused or failed to start."""
    import ctypes
    import os
    from ctypes import wintypes
    if sys.platform != "win32":
        return False
    args = "--tidy-audio" + (" --loopback" if loopback else "")
    if getattr(sys, "frozen", False):
        exe, params = sys.executable, args
    else:
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sonatina_tray.py")
        exe, params = sys.executable, f'"{script}" {args}'

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR),
                    ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR),
                    ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
                    ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY), ("dwHotKey", wintypes.DWORD),
                    ("hIconOrMonitor", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]

    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x00000040              # SEE_MASK_NOCLOSEPROCESS
    info.lpVerb, info.lpFile, info.lpParameters, info.nShow = "runas", exe, params, 0
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
        return False                       # UAC "No", or not started
    if info.hProcess:
        ctypes.windll.kernel32.WaitForSingleObject(info.hProcess, 120_000)
        code = wintypes.DWORD()
        ctypes.windll.kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(info.hProcess)
        return code.value == 0
    return True
