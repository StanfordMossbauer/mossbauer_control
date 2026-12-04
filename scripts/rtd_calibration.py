"""
RTD calibration: step the DC205 RTD supply through a voltage sequence, hold each
level, and log both 2182A nanovoltmeter channels at ~1 Hz together with Vin.

Columns: time_utc, t_rel_s, step_index, V_set, V_dc205_readback, rtd_diff (ch1), rtd_abs (ch2)

Do NOT run while mossbauer_sc_general_v3.py is running -- both talk to the same
DC205 (ASRL6) and 2182A (GPIB 7).
"""
import time
import csv
import os
import argparse
from datetime import datetime, timezone

from mossbauer_control.instruments import keithley
from mossbauer_control.instruments import dc205


def main():
	parser = argparse.ArgumentParser(description="RTD calibration voltage sweep")
	parser.add_argument("--levels", type=float, nargs="+", default=[2, 0.5, 1, 0.5, 2],
						help="Supply voltages in order (V)")
	parser.add_argument("--hold", type=float, default=180,
						help="Hold time per level (s)")
	parser.add_argument("--period", type=float, default=1.0,
						help="Sample period (s)")
	parser.add_argument("--outdir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "rtd_calibration_data"))
	args = parser.parse_args()

	os.makedirs(args.outdir, exist_ok=True)
	fname = os.path.join(args.outdir, datetime.now().strftime("rtd_calibration_%Y%m%d_%H%M%S.csv"))

	RTD_voltagesupply = dc205(address="ASRL6::INSTR") 			# RTD voltage supply
	RTD_nanovoltmeter = keithley(gpib_address = 7) 				# RTD readout

	print("[INFO] Setting up RTD voltage supply...")
	RTD_voltagesupply.experiment_setup(V=args.levels[0])
	print("[INFO] Setting up RTD nanovoltmeter...")
	RTD_nanovoltmeter.experiment_thermo_setup()

	total = len(args.levels) * args.hold
	print(f"[INFO] Levels {args.levels} V, {args.hold:.0f} s each (~{total/60:.1f} min total)")
	print(f"[INFO] Writing {fname}")

	with open(fname, "w", newline="") as f:
		writer = csv.writer(f)
		writer.writerow(["time_utc", "t_rel_s", "step_index", "V_set", "V_dc205_readback", "rtd_diff", "rtd_abs"])

		t0 = time.monotonic()
		try:
			for i, V in enumerate(args.levels):
				RTD_voltagesupply.set_voltage(V)
				try:
					V_rb = float(RTD_voltagesupply.query("VOLT?"))
				except Exception:
					V_rb = float("nan")
				print(f"[STEP {i}] V_set={V} V  (DC205 reports {V_rb})")

				step_end = time.monotonic() + args.hold
				next_t = time.monotonic()
				while next_t < step_end:
					t_dt = datetime.now(timezone.utc)
					rtd_diff, rtd_abs = RTD_nanovoltmeter.measure_both_v2()
					writer.writerow([t_dt.isoformat(), f"{time.monotonic()-t0:.3f}", i, V, V_rb,
									 f"{rtd_diff:.9e}", f"{rtd_abs:.9e}"])
					f.flush()
					print(f"  t={time.monotonic()-t0:7.1f}s  Vin={V}  rtd_diff={rtd_diff:.4e}  rtd_abs={rtd_abs:.4e}")

					next_t += args.period
					delay = next_t - time.monotonic()
					if delay > 0:
						time.sleep(delay)
					else:
						next_t = time.monotonic()	# fell behind; don't try to catch up
		except KeyboardInterrupt:
			print("[INFO] Interrupted")
		finally:
			# leave the supply at the normal operating level
			RTD_voltagesupply.set_voltage(2)
			RTD_nanovoltmeter.experiment_thermo_setup()
			print(f"[INFO] Done. Data in {fname}")


if __name__ == "__main__":
	main()
