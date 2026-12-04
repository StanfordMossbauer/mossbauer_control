# Andeen-Hagerling AH2550A 1 kHz Ultra-Precision Capacitance Bridge
# The O&M manual is not posted online; the commands and behaviour used here were checked against
# the bridge on GPIB0::28 (firmware AH2X0211).
# Quirks that shape this class:
#  - a command sent while the bridge is still busy aborts the one in progress (it is not applied).
#  - any unread reply is discarded, or garbled into the next reply, when a new command arrives.
#  - a rejected command queues a text reply (e.g. "ILLEGAL WORD: FOO") instead of raising a flag.
#  - UNITS and ZERO reply with the last reading, re-expressed in the new units.
# So write() waits for the bridge to be idle before and after each command, and every method reads
# any reply before sending the next command.
import re
import time
import pyvisa

# status byte; SHOW ALL lists its bits 7..0 as MAV MSS EXE RDY PON URQ CME NVL
MAV = 0x80  # reply waiting
RDY = 0x10  # idle, ready for a command

READING = re.compile(r"\b([A-Z]+)([=<>])\s*(\S+)\s+(\S+)")  # "C= 12.3 PF", "L> 0.0 DS"
ERROR = re.compile(r"^[A-Z][A-Z ]*:")                       # "ILLEGAL WORD: FOO", "SYNTAX ERROR: *OPC?"

# loss units (meanings inferred from the labels and checked for consistency on an open input)
LOSS_UNITS = {
    "NS": "conductance G, nS",
    "DS": "dissipation factor D = G/wC",
    "KO": "series resistance, kOhm",
    "GO": "parallel resistance, GOhm",
    "JP": "G/w, pF",
}


def parse_reading(line):
    """'C= 1.23 PF L> 0.0 DS V= 15.0 V OVEN' ->
    {'C': 1.23, 'C_units': 'PF', 'C_rel': '=', 'L': 0.0, ..., 'message': 'OVEN'}
    rel is '<' or '>' when the bridge can only give a bound."""
    out = {}
    for label, rel, value, unit in READING.findall(line):
        try:
            out[label] = float(value)
        except ValueError:
            out[label] = float("nan")
        out[f"{label}_units"] = unit
        out[f"{label}_rel"] = rel
    out["message"] = READING.sub("", line).strip()
    return out


class AH2550A:
    def __init__(self, gpib_address=28):
        self.gpib_address = gpib_address
        self.rm = pyvisa.ResourceManager()
        self.instrument = self.rm.open_resource(f"GPIB::{gpib_address}", )
        self.instrument.timeout = 60000  # also bounds the wait for a command to finish (high AVERAGE is slow)
        self.instrument.clear()  # flush anything left in the output buffer
        # a continuous measurement (e.g. started on the front panel) never reports ready: stop it,
        # then drop the readings it queued
        self.instrument.write("CONTINUOUS OFF")
        time.sleep(0.02)
        self._wait_ready()
        while self.instrument.read_stb() & MAV:
            self.instrument.read()
        # parse_reading relies on this layout: labelled floating-point fields, no IEEE 488.2 format
        # (multi-argument commands take commas; spaces are a syntax error)
        self._set("FORMAT FLOATING,ON,OFF,FIXED", "FORMAT")
        # no sample/frequency fields; C and L to 9 digits; voltage and message fields on
        self._set("FIELD OFF,OFF,9,9,ON,ON", "FIELD")

    def close(self):
        self.instrument.close()

    def _wait_ready(self):
        deadline = time.time() + self.instrument.timeout / 1000
        while not (stb := self.instrument.read_stb()) & RDY:
            if time.time() > deadline:
                raise TimeoutError(f"AH2550A still busy after {self.instrument.timeout / 1000:g} s (status byte {stb})"
                                   " -- measuring continuously? (e.g. started on the front panel)")
            time.sleep(0.005)

    def _send(self, string):
        self._wait_ready()
        self.instrument.write(string)
        time.sleep(0.02)  # RDY takes a few ms to drop after a command arrives

    def write(self, string):
        """Send a command and wait until it has been processed. Any reply it leaves is lost
        when the next command is sent, so read it first (query() does)."""
        self._send(string)
        self._wait_ready()

    def _reply(self):
        """The reply left by the last command, or None; error replies raise."""
        if not self.instrument.read_stb() & MAV:
            return None
        msg = self.instrument.read().strip()
        if ERROR.match(msg):
            raise RuntimeError(f"AH2550A: {msg}")
        return msg

    def query(self, string):
        self.write(string)
        msg = self._reply()
        if msg is None:
            raise RuntimeError(f"AH2550A: no reply to {string!r}")
        return msg

    def get_idn(self):
        return self.query("*IDN?")

    def show(self, what):  # e.g. show("CABLE"), show("ALL")
        return self.query(f"SHOW {what}")

    def _set(self, cmd, what):
        self.write(cmd)
        self._reply()  # raises if rejected; UNITS and ZERO reply with a reading, which is dropped
        return self.show(what)

    def trigger(self):
        """Start one measurement and return at once; collect it with fetch(). Other GPIB
        instruments can be read meanwhile, but send the bridge nothing else until then."""
        self._send("SINGLE")

    def fetch(self):
        """The reading started by trigger() -> parse_reading dict."""
        self._wait_ready()
        msg = self._reply()
        if msg is None or not READING.match(msg):
            raise RuntimeError(f"AH2550A: expected a reading, got {msg!r}")
        return parse_reading(msg)

    def single(self):
        """One measurement -> parse_reading dict (C in pF, L in the current UNITS, V in V rms)."""
        self.trigger()
        return self.fetch()

    def measure(self):
        """(C [pF], L [current UNITS], V [V rms]) from one measurement"""
        r = self.single()
        return r["C"], r["L"], r["V"]

    def set_average(self, n):  # AVEREXP: larger -> slower, quieter readings (on ~1.2 pF: 4 takes 1.8 s, 7 takes 5 s)
        self._set(f"AVERAGE {int(n)}", "AVERAGE")
        return self.get_average()

    def get_average(self):
        return int(self.show("AVERAGE").split("=")[1])

    def set_voltage(self, V):  # highest test voltage the bridge may use, V rms
        self._set(f"VOLTAGE {V}", "VOLTAGE")
        return self.get_voltage()

    def get_voltage(self):
        return float(self.show("VOLTAGE").split()[2])

    def set_units(self, units):  # loss units, a key of LOSS_UNITS
        units = units.upper()
        if units not in LOSS_UNITS:
            raise ValueError(f"loss units must be one of {list(LOSS_UNITS)}, got {units!r}")
        self._set(f"UNITS {units}", "UNITS")
        return self.get_units()

    def get_units(self):
        return self.show("UNITS").split()[1]

    def get_frequency(self):  # fixed at 1 kHz on the 2550A
        return float(self.show("FREQUENCY").split()[1])


if __name__ == "__main__":
    bridge = AH2550A(gpib_address=28)
    print(bridge.get_idn())
    print(f"AVERAGE {bridge.get_average()}, VOLTAGE {bridge.get_voltage()} V, UNITS {bridge.get_units()}")
    for _ in range(3):
        print(bridge.single())
    bridge.close()
