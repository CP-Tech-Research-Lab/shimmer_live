"""Shimmer Base (Base6U / Base15U "SmartDock") and single Shimmer Dock over USB.

A base is a USB hub with an FTDI FT4232H (4 serial ports). One port is the base's control
channel, which speaks short ASCII commands; another carries the UART of whichever slot the base
currently routes to it, and on that port the docked Shimmer speaks the normal dock protocol
(pyshimmer ShimmerDock: Bluetooth address, firmware, clock).

Base control commands (from Shimmer's SmartDock driver, verified on a Base6U):
    SDV$      -> V,<hw>,<fw id>,<major>,<minor>,<internal>     hw 1 = Base15U, 2 = Base6U
    SDQ$      -> Q,<one 0/1 per slot>                          which slots hold a Shimmer
    SDP$      -> P,NN | C                                       active slot (C = none)
    SDP,NN$   -> P,NN                                           route slot NN, without SD access
    SDC,NN$   -> C,NN                                           route slot NN WITH its SD card (USB drive)
    SDD$      -> D                                              disconnect all slots
The base also sends S,<map> on its own when a Shimmer is inserted or removed. After routing a
slot, the Shimmer's UART needs ~1.5 s to settle and the first read may fail (retried).

A single Shimmer Dock (FTDI FT2232H) has no control channel: the Shimmer UART is one of its
two ports directly.

Everything here is read-only for the Shimmer except set_clock().
"""
import logging
import re
import sys
import threading
import time
from dataclasses import dataclass, field

import serial
from serial.tools import list_ports

log = logging.getLogger("shimmerlive.base")

FTDI_VID = 0x0403
FT4232H_PID = 0x6011        # Base6U / Base15U
FT2232H_PID = 0x6010        # single Shimmer Dock
BAUD = 115200
SETTLE_S = 1.5
SLOT_CHANGE_TIMEOUT_S = 10.0
DOCK_MISSES_EMPTY = 2          # a single dock counts as empty after this many unanswered checks in a row
DOCK_SILENT = ("no Shimmer answers in the dock: it is empty, switched off, or its battery is flat "
               "(leave it in the dock to charge for a while)")
BASE_MODELS = {1: ("Base15U", 15), 2: ("Base6U", 6)}


@dataclass
class SlotInfo:
    slot: int                       # 1-based (single dock: 1)
    occupied: bool
    mac: str = ""
    firmware: str = ""              # e.g. "LogAndStream 1.0.5"
    can_stream: bool = False        # LogAndStream firmware streams over Bluetooth; SDLog does not
    error: str = ""

    @property
    def name(self) -> str:
        """Bluetooth name the Shimmer advertises: Shimmer3-<last 4 hex digits of the address>."""
        return f"Shimmer3-{self.mac.replace(':', '')[-4:]}" if self.mac else ""


@dataclass
class BaseDevice:
    kind: str                       # "Base6U", "Base15U", "Dock"
    serial: str                     # USB serial number of the base
    ports: list = field(default_factory=list)
    control_port: str = ""          # base command channel ("" for a single dock)
    shimmer_port: str = ""          # routed Shimmer UART
    slots: int = 1
    firmware: str = ""

    @property
    def label(self) -> str:
        return f"Shimmer {self.kind}" + (f" ({self.slots} slots)" if self.slots > 1 else "")


# ---------------------------------------------------------------------------- discovery

def base_serial(serial_number: str, all_serials) -> str:
    """USB serial of the base itself. Windows' FTDI driver gives each of the chip's ports the base
    serial plus a channel letter (SR3VRR8AA, SR3VRR8AB, ...); Linux reports the same serial for all."""
    sn = serial_number or ""
    if len(sn) > 1 and sn[-1] in "ABCD":
        siblings = {s[-1] for s in all_serials if s and len(s) == len(sn) and s[:-1] == sn[:-1]}
        if len(siblings) > 1:
            return sn[:-1]
    return sn


def _maybe_shimmer(p) -> bool:
    """Never probe unrelated FTDI equipment: on Linux/macOS the base names itself "Shimmer" over USB.
    Windows' FTDI driver hides that name, so there every matching chip is a candidate (probed once)."""
    text = " ".join(filter(None, (getattr(p, "manufacturer", None), getattr(p, "product", None),
                                  getattr(p, "description", None)))).lower()
    return "shimmer" in text or sys.platform == "win32"


def _group_ftdi_ports(ports=None):
    """{(pid, base serial): [port names in interface order]} for Shimmer-type FTDI chips."""
    ports = [p for p in (ports if ports is not None else list_ports.comports())
             if p.vid == FTDI_VID and p.pid in (FT4232H_PID, FT2232H_PID) and _maybe_shimmer(p)]
    serials = [p.serial_number for p in ports]
    groups = {}
    for p in ports:
        sn = base_serial(p.serial_number, serials) or p.location or p.device
        groups.setdefault((p.pid, sn), []).append(p)
    return {key: [q.device for q in sorted(ps, key=lambda q: (q.serial_number or "", q.location or "", q.device))]
            for key, ps in groups.items()}


def open_dock(port, timeout=1.0):
    """(serial, pyshimmer ShimmerDock) on a dock UART. pyshimmer prints a warning for every port opened with a
    read timeout, but without one a silent Shimmer would block the read forever: so the timeout is set only
    after pyshimmer has wrapped the port (pyserial applies it to the open port)."""
    from pyshimmer.uart.dock_api import ShimmerDock
    ser = serial.Serial(port, BAUD, timeout=None)
    try:
        dock = ShimmerDock(ser)
        ser.timeout = timeout
    except Exception:
        ser.close()
        raise
    return ser, dock


class BaseLink:
    """Serialised access to one base: control commands and the routed Shimmer UART."""

    def __init__(self, dev: BaseDevice):
        self.dev = dev
        self.lock = threading.RLock()
        self._ctl = None
        self._dock_present, self._dock_misses = False, 0

    # ---- control channel ----
    def _control(self):
        if self._ctl is None:
            self._ctl = serial.Serial(self.dev.control_port, BAUD, timeout=0.2)
        return self._ctl

    def command(self, cmd: str, timeout: float = 2.0) -> str:
        """Send an SDx$ command; return the first reply line that answers it."""
        with self.lock:
            s = self._control()
            s.reset_input_buffer()
            s.write(cmd.encode("ascii"))
            buf, end = b"", time.monotonic() + timeout
            want = {"SDV$": "V", "SDQ$": "Q"}.get(cmd, "P" if cmd.startswith("SDP") else
                                                  "C" if cmd.startswith("SDC") else "D")
            while time.monotonic() < end:
                buf += s.read(256)
                while b"\r\n" in buf:
                    line, buf = buf.split(b"\r\n", 1)
                    text = line.decode("ascii", "replace").strip()
                    if text == "E":
                        raise IOError(f"base rejected {cmd}")
                    if text[:1] == want or (want == "P" and text == "C"):
                        return text
            raise TimeoutError(f"base did not answer {cmd}")

    def occupancy(self) -> list:
        if not self.dev.control_port:
            return [self._dock_occupied()]
        line = self.command("SDQ$")
        return [c == "1" for c in line[2:]]

    def _dock_occupied(self) -> bool:
        """A single dock cannot tell whether a Shimmer is in it: ask on the Shimmer UART (harmless, ~30 ms when a
        Shimmer answers, 1 s when none does). Taken out = no answer twice in a row, so one missed reply of a busy
        Shimmer does not make it jump out of the base and back."""
        with self.lock:
            try:
                self._with_shimmer(lambda d: d.get_mac_address(), tries=1)
                self._dock_present, self._dock_misses = True, 0
            except IOError:
                self._dock_misses += 1
                if self._dock_misses >= DOCK_MISSES_EMPTY:
                    self._dock_present = False
            return self._dock_present

    def select_sd(self, slot: int) -> None:
        """Route the slot WITH its SD card: the card appears on this PC as a USB drive (~4 s).
        The base answers C,NN (verified on a Base6U)."""
        if not self.dev.control_port:
            return
        reply = self.command(f"SDC,{slot:02d}$", timeout=SLOT_CHANGE_TIMEOUT_S)
        if reply != f"C,{slot:02d}":
            raise IOError(f"base routed {reply!r} instead of slot {slot} with SD")

    def select(self, slot: int) -> None:
        if not self.dev.control_port:
            return
        reply = self.command(f"SDP,{slot:02d}$", timeout=SLOT_CHANGE_TIMEOUT_S)
        if reply != f"P,{slot:02d}":
            raise IOError(f"base routed {reply!r} instead of slot {slot}")
        time.sleep(SETTLE_S)

    def disconnect(self) -> None:
        if self.dev.control_port:
            try:
                self.command("SDD$")
            except (IOError, TimeoutError):
                pass

    def close(self):
        with self.lock:
            if self._ctl is not None:
                self._ctl.close()
                self._ctl = None

    # ---- the routed Shimmer ----
    def _with_shimmer(self, fn, tries=3):
        last = None
        # Shimmer port not known yet: try the candidates and remember the one that answers. Never a single dock's
        # channel A (its reset lines: see _identify).
        candidates = self.dev.ports if self.dev.control_port else self.dev.ports[1:2] or self.dev.ports
        ports = [self.dev.shimmer_port] if self.dev.shimmer_port else list(candidates)
        for port in ports:
            for _ in range(tries):                           # first read after routing often fails
                try:
                    ser, dock = open_dock(port)
                except (OSError, serial.SerialException) as e:
                    last = e
                    break
                try:
                    out = fn(dock)
                    if not self.dev.shimmer_port:
                        self.dev.shimmer_port = port
                        log.info("%s: the Shimmer answers on %s", self.dev.label, port)
                    return out
                except Exception as e:                       # noqa: BLE001 - reported to the caller
                    last = e
                finally:
                    ser.close()
                time.sleep(0.4)
        if not self.dev.control_port:
            raise IOError(DOCK_SILENT)
        raise IOError(f"docked Shimmer did not answer ({type(last).__name__})")

    def read_slot(self, slot: int, occupied: bool = True) -> SlotInfo:
        info = SlotInfo(slot, occupied)
        if not occupied:
            return info
        with self.lock:
            try:
                self.select(slot)
                mac, fw = self._with_shimmer(lambda d: (d.get_mac_address(), d.get_firmware_version()))
                info.mac = ":".join(f"{b:02X}" for b in mac)
                _hw, fw_type, major, minor, rel = fw
                info.firmware = f"{fw_type.name} {major}.{minor}.{rel}"
                info.can_stream = fw_type.name == "LogAndStream"
            except Exception as e:                           # noqa: BLE001
                info.error = str(e)
        return info

    def read_all(self, progress=None) -> list:
        with self.lock:
            occ = self.occupancy()
            out = []
            for i, o in enumerate(occ, start=1):
                if progress and o:
                    progress(f"reading slot {i}…")
                out.append(self.read_slot(i, o))
            self.disconnect()
            return out

    def set_clock(self, slot: int) -> None:
        """Set the docked Shimmer's real-time clock to this PC's time."""
        with self.lock:
            self.select(slot)
            self._with_shimmer(lambda d: d.set_rtc(time.time()))


def _probe_control(port: str) -> str:
    """'V,…' if this port is a base control channel, else ''."""
    try:
        with serial.Serial(port, BAUD, timeout=0.2) as s:
            s.reset_input_buffer()
            s.write(b"SDV$")
            buf, end = b"", time.monotonic() + 1.0
            while time.monotonic() < end and b"\r\n" not in buf:
                buf += s.read(64)
            line = buf.split(b"\r\n")[0].decode("ascii", "replace").strip()
            return line if line.startswith("V,") else ""
    except (OSError, serial.SerialException):
        return ""


def _answers_dock_protocol(port: str) -> bool:
    for _ in range(2):
        try:
            s, dock = open_dock(port)
            with s:
                dock.get_mac_address()
                return True
        except Exception:                                    # noqa: BLE001
            time.sleep(0.3)
    return False


def detect(cfg=None, known_devices=None) -> list:
    """Find connected bases/docks and work out their port roles (cached in the config).
    known_devices {serial: BaseDevice}: bases already found (and maybe in use): returned as they are, without
    probing their ports again."""
    found = []
    cache = cfg.data.setdefault("bases", {}) if cfg is not None else {}
    for (pid, sn), ports in _group_ftdi_ports().items():
        prev = (known_devices or {}).get(sn)
        if prev is not None and prev.ports == ports:
            found.append(prev)
            continue
        known = cache.get(sn, {})
        if known.get("ports") == ports and known.get("shimmer_port") in ports:
            dev = BaseDevice(known["kind"], sn, ports, known.get("control_port", ""), known["shimmer_port"],
                             known.get("slots", 1), known.get("firmware", ""))
            found.append(dev)
            continue
        dev = _identify(pid, sn, ports)
        if dev is not None:
            found.append(dev)
            if not dev.shimmer_port:                          # a silent single dock: learn its port later
                continue
            cache[sn] = {"kind": dev.kind, "ports": ports, "control_port": dev.control_port,
                         "shimmer_port": dev.shimmer_port, "slots": dev.slots, "firmware": dev.firmware}
            if cfg is not None:
                cfg.save()
    return found


def _identify(pid, sn, ports):
    if pid == FT4232H_PID:
        # Shimmer bases put the control channel on the 2nd FTDI port and the Shimmer UART on the 4th:
        # try those first (any order still works, it is just slower).
        control_first = ports[1:2] + ports[:1] + ports[2:]
        for p in control_first:
            ver = _probe_control(p)
            if not ver:
                continue
            hw, fw_id, major, minor, internal = (int(x) for x in ver[2:].split(","))
            kind, slots = BASE_MODELS.get(hw, (f"Base (hw {hw})", 0))
            dev = BaseDevice(kind, sn, ports, p, "", slots, f"{major}.{minor}.{internal}")
            link = BaseLink(dev)
            try:
                occ = link.occupancy()
                dev.slots = len(occ) or slots
                occupied = [i for i, o in enumerate(occ, start=1) if o]
                if not occupied:
                    log.info("%s found but no Shimmer docked: cannot tell the Shimmer port yet", kind)
                    return dev
                # A docked Shimmer that is off (or not seated) does not answer: try the next slot.
                for slot in occupied[:3]:
                    link.select(slot)
                    dev.shimmer_port = next((q for q in reversed(ports) if q != p and _answers_dock_protocol(q)), "")
                    if dev.shimmer_port:
                        break
                if not dev.shimmer_port and len(ports) == 4:
                    # No Shimmer answered (all off?): use the 4th port, where every Shimmer base seen so far
                    # routes the Shimmer UART. A wrong guess only means slots read as "did not answer".
                    dev.shimmer_port = ports[3]
                    log.info("%s: no docked Shimmer answered; assuming the Shimmer UART is %s", kind, ports[3])
            finally:
                link.disconnect()
                link.close()
            log.info("found %s (%s): control %s, Shimmer UART %s", kind, sn, p, dev.shimmer_port or "?")
            return dev
        return None
    # Single dock (FT2232H): channel B, the 2nd port, is the docked Shimmer's UART. Channel A carries the Shimmer's
    # reset/bootloader lines: merely opening it (the OS raises DTR/RTS) holds the Shimmer in reset, so it is NEVER
    # opened. Seen on a real dock: a Shimmer probed there froze (solid blue LED) and its SD card vanished from the
    # PC; a quick Shimmer rebooted in time to answer on channel B, a slower one was frozen again at every probe.
    uart = ports[1] if len(ports) > 1 else ports[0]
    # Linux/macOS name the dock "Shimmer" over USB (checked by _maybe_shimmer). Windows hides the name: there
    # Shimmer's own serial numbers (SR + 6 characters, e.g. SR90L11R) count, other FTDI equipment only if a
    # Shimmer answers on channel B.
    if sys.platform != "win32" or re.fullmatch(r"SR[0-9A-Z]{6}", sn or "") or _answers_dock_protocol(uart):
        return BaseDevice("Dock", sn, ports, "", uart, 1, "")
    return None
