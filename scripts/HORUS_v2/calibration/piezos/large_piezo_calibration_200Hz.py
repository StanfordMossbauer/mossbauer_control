"""
Large piezo calibration at 200 Hz (HORUS v2).

The same test as large_piezo_calibration.py (DS360 20 Vpp sine -> large piezo; strain gauge
read by the SR860 lock-in; repeated REPEATS (3) separate times and reported as mean +/-
standard error), at 200 Hz instead of 10 Hz. 200 Hz is the fast stage's operating frequency
in mossbauer_sc_general_v3.py.

What changes with the frequency:
  - lock-in time constant: 10 drive periods = 50 ms -> SR860 setting 30 ms (settle 0.3 s)

NOTE: the strain gauge is supplied 2 V by default (--supply to record a different value).

Wiring, instruments and caveats: see large_piezo_calibration.py.

Outputs (data/): <stamp>_largepiezocalib200Hz_summary.csv  (one row per run + mean / std / sem rows)
                 <stamp>_largepiezocalib200Hz_summary.png  (summary numbers: mean +/- sem, per-run values)

Do NOT run while mossbauer_sc_general_v3.py is running.
"""
import large_piezo_calibration as lpc

DRIVE_F = 200					# Hz


if __name__ == '__main__':
	lpc.main(drive_f=DRIVE_F, tag=f"largepiezocalib{DRIVE_F}Hz",
			 title_tag=f"Large piezo calibration {DRIVE_F} Hz", doc=__doc__)
