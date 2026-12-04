# Keithley 6220 Precision Current Source
# Reference Manual: https://www.tek.com/en/manual/622x-reference-manual
# The 6220 sources current only (no voltage mode, no built-in waveforms -- that is the 6221).
import pyvisa
import numpy as np


class K6220:
    MAX_LIST_POINTS = 100   # list sweep limit
    CHUNK = 25              # values per SCPI line when loading lists

    def __init__(self, gpib_address=12):
        self.gpib_address = gpib_address
        self.rm = pyvisa.ResourceManager()
        self.instrument = self.rm.open_resource(f"GPIB::{gpib_address}", )

    def close(self):
        self.instrument.close()

    def write(self, string):
        self.instrument.write(string)

    def query(self, string):
        return self.instrument.query(string)

    def reset(self):
        self.write("*RST")
        self.write("*CLS")

    def set_compliance(self, V):  # voltage compliance, 0.1 to 105 V
        self.write(f"SOUR:CURR:COMP {V}")

    def set_current(self, I):  # in A
        self.write(f"SOUR:CURR {I:.6e}")

    def output_on(self):
        self.write("OUTP ON")

    def output_off(self):
        self.write("OUTP OFF")

    def _load_list(self, cmd, values):
        values = list(values)
        for i in range(0, len(values), self.CHUNK):
            chunk = ",".join(f"{v:.6e}" for v in values[i:i + self.CHUNK])
            self.write(f"{cmd} {chunk}" if i == 0 else f"{cmd}:APP {chunk}")

    def setup_list_sweep(self, currents, delays, count=1, compliance=None, current_range=None):
        """Custom sweep: currents[k] is held for delays[k] s (+ instrument overhead); `delays`
        may be a single value. `count` repeats the whole list.
        current_range: fixed source range for the sweep (A); None -> best range for the list.
        NOTE: after the sweep the output stays at the LAST point, and the sweep stays armed
        (sweep settings are then rejected with error 401), so any armed sweep is aborted first."""
        n = len(currents)
        if n > self.MAX_LIST_POINTS:
            raise ValueError(f"6220 list sweep holds at most {self.MAX_LIST_POINTS} points, got {n}")
        if np.isscalar(delays):
            delays = [delays] * n
        self.abort_sweep()
        self.write("SOUR:SWE:SPAC LIST")
        if current_range is None:
            self.write("SOUR:SWE:RANG BEST")
        else:
            self.write(f"SOUR:CURR:RANG {current_range:.6e}")
            self.write("SOUR:SWE:RANG FIX")
        self._load_list("SOUR:LIST:CURR", currents)
        self._load_list("SOUR:LIST:DEL", delays)
        if compliance is not None:
            self._load_list("SOUR:LIST:COMP", [compliance] * n)
        self.write(f"SOUR:SWE:COUN {count}")
        self.write("SOUR:SWE:CAB OFF")  # don't abort on compliance

        n_read = int(float(self.query("SOUR:LIST:CURR:POIN?")))
        count_read = int(float(self.query("SOUR:SWE:COUN?")))
        if n_read != n or count_read != count:
            raise RuntimeError(f"6220 sweep setup not applied: {n_read}/{n} points, count {count_read}/{count};"
                               f" errors: {self.get_errors()}")

    def arm_sweep(self):
        self.write("SOUR:SWE:ARM")

    def start(self):
        self.write("INIT:IMM")

    def abort_sweep(self):
        self.write("SOUR:SWE:ABOR")

    def wait_complete(self, timeout_s=60):
        old = self.instrument.timeout
        self.instrument.timeout = int(timeout_s * 1000)
        try:
            return self.query("*OPC?")
        finally:
            self.instrument.timeout = old

    def get_error(self):
        return self.query("SYST:ERR?").strip()

    def get_errors(self, max_n=30):  # drains the error queue
        errs = []
        for _ in range(max_n):
            e = self.get_error()
            if e.startswith('0'):
                break
            errs.append(e)
        return errs


if __name__ == "__main__":
    source = K6220(gpib_address=12)
    print(source.query("*IDN?").strip())
    source.close()
