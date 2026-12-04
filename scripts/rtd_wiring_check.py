"""
Quick (~5 min) RTD wiring check.

Steps the DC205 (ASRL6) through 0 / +2 / -2 / +1 / 0 / +2 V while logging both 2182A channels
at 1 Hz, then checks against the values measured with the shared supply on 23 Oct
(rtd_calibration_v2_20261023_152814.csv).

--wiring shared (default; since 2 Dec): the DC205 powers both bridges.
  - rtd_diff and rtd_abs offsets at 0 V are small
  - rtd_diff / V_dc205 and rtd_abs / V_dc205 match the old values, flip sign with polarity,
    and are linear (1 V vs 2 V)

--wiring separate (29 Oct - 2 Dec): rtd_abs has its own fixed supply (--vabs, not controlled
here); the DC205 only powers the rtd_diff bridge.
  - rtd_diff checks as above
  - rtd_abs / V_abs matches the old value
  - rtd_abs does NOT move when the DC205 changes (no cross-talk / shared wires)

Columns: time_utc, t_rel_s, step_index, V_set, V_dc205_readback, t_step_s, rtd_diff (ch1), rtd_abs (ch2)

Do NOT run while mossbauer_sc_general_v3.py is running.
"""
import time
import csv
import os
import argparse
from datetime import datetime, timezone

import numpy as np

# reference values from the 23 Oct v2 run (shared supply, 0.5-2 V, low self-heating)
R_DIFF_REF = -1.20e-5		# rtd_diff / V_dc205   (V/V)
R_ABS_REF = -8.90e-3		# rtd_abs / V_supply   (V/V)

SEQUENCE = [(0, 45), (2, 60), (-2, 60), (1, 45), (0, 45), (2, 45)]	# (V_dc205, hold s) = 300 s
SETTLE_S = 10				# ignore the first seconds of each step in the checks


def check(name, ok, msg):
	print(f"  [{'PASS' if ok else 'WARN'}] {name}: {msg}")
	return ok


def main():
	parser = argparse.ArgumentParser(description="Quick RTD wiring check (~5 min)")
	parser.add_argument("--wiring", choices=["shared", "separate"], default="shared",
						help="shared: DC205 powers both bridges; separate: rtd_abs has its own fixed supply")
	parser.add_argument("--vabs", type=float, default=1.7, help="Voltage of the separate rtd_abs supply (V), --wiring separate only")
	parser.add_argument("--tol", type=float, default=0.10, help="Allowed fractional deviation from old values")
	parser.add_argument("--final-voltage", type=float, default=2.0, help="DC205 voltage to leave set afterwards")
	parser.add_argument("--outdir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "rtd_calibration_data"))
	args = parser.parse_args()

	import pyvisa
	from mossbauer_control.instruments import keithley
	from mossbauer_control.instruments import dc205

	visible = pyvisa.ResourceManager().list_resources()
	if not any(r.startswith("GPIB") and "::7::" in r for r in visible):
		raise SystemExit(f"[ERROR] RTD nanovoltmeter GPIB::7 not visible to VISA (found {visible}). "
						 "Check the USB-GPIB adapter / GPIB cable chain.")

	os.makedirs(args.outdir, exist_ok=True)
	fname = os.path.join(args.outdir, datetime.now().strftime("rtd_wiring_check_%Y%m%d_%H%M%S.csv"))

	RTD_voltagesupply = dc205(address="ASRL6::INSTR") 			# RTD diff bridge supply
	RTD_nanovoltmeter = keithley(gpib_address = 7) 				# RTD readout

	try:
		rng = int(RTD_voltagesupply.query("RNGE?"))
		if rng == 0:
			raise SystemExit("[ERROR] DC205 is on the 1 V range; switch it to 10 V first")
	except (ValueError, IndexError):
		print("[WARN] could not read DC205 range")

	RTD_voltagesupply.experiment_setup(V=0)
	RTD_nanovoltmeter.experiment_thermo_setup()
	print(f"[INFO] {sum(h for _, h in SEQUENCE)/60:.1f} min, writing {fname}")

	rows = []
	with open(fname, "w", newline="") as f:
		writer = csv.writer(f)
		writer.writerow(["time_utc", "t_rel_s", "step_index", "V_set", "V_dc205_readback", "t_step_s", "rtd_diff", "rtd_abs"])
		t0 = time.monotonic()
		try:
			for i, (V, hold) in enumerate(SEQUENCE):
				RTD_voltagesupply.set_voltage(V)
				step_start = time.monotonic()
				try:
					V_rb = float(RTD_voltagesupply.query("VOLT?"))
				except Exception:
					V_rb = float("nan")
				print(f"[STEP {i}] DC205 = {V:+g} V (reports {V_rb})")
				next_t = step_start
				while next_t < step_start + hold:
					t_dt = datetime.now(timezone.utc)
					t_now = time.monotonic()
					rtd_diff, rtd_abs = RTD_nanovoltmeter.measure_both_v2()
					writer.writerow([t_dt.isoformat(), f"{t_now-t0:.3f}", i, V, V_rb, f"{t_now-step_start:.3f}",
									 f"{rtd_diff:.9e}", f"{rtd_abs:.9e}"])
					f.flush()
					rows.append((i, V, t_now - step_start, rtd_diff, rtd_abs))
					print(f"  t={t_now-t0:6.1f}s  V={V:+g}  rtd_diff={rtd_diff:.4e}  rtd_abs={rtd_abs:.4e}")
					next_t += 1.0
					delay = next_t - time.monotonic()
					if delay > 0:
						time.sleep(delay)
					else:
						next_t = time.monotonic()
		except KeyboardInterrupt:
			print("[INFO] Interrupted")
		finally:
			RTD_voltagesupply.set_voltage(args.final_voltage)
			RTD_nanovoltmeter.experiment_thermo_setup()
			print(f"[INFO] DC205 left at {args.final_voltage} V. Data in {fname}")

	# ---- checks -----------------------------------------------------------
	a = np.array(rows)
	if len(a) == 0:
		return
	step, Vs, ts, dif, ab = a.T
	good = ts >= SETTLE_S

	def mean_at(V, x):
		m = good & (Vs == V)
		return x[m].mean() if m.any() else np.nan

	print("\n===== wiring check =====")
	if np.any(np.abs(a[:, 3:]) > 1e30):
		print("  [WARN] 2182A overflow readings (9.9e37) present -> open circuit or wrong range")
	# floating inputs: readings ramp steadily within a step (input bias current charging the leads)
	for name, x in (("rtd_diff", dif), ("rtd_abs", ab)):
		slope = np.median(np.diff(x)[np.diff(step) == 0])
		check(f"{name} not floating", abs(slope) < 1e-5,
			  f"median drift {slope*1e3:+.3f} mV/s (should be ~0; a steady ramp = floating input / LO not connected)")

	d0, d2, dm2, d1 = (mean_at(v, dif) for v in (0, 2, -2, 1))
	print(f"  rtd_diff mean: 0 V {d0:.3e}, +2 V {d2:.3e}, -2 V {dm2:.3e}, +1 V {d1:.3e}  (V)")
	check("rtd_diff offset at 0 V", abs(d0) < 1e-6, f"{d0*1e9:.0f} nV (before: ~70 nV)")
	r2 = (d2 - d0) / 2
	check("rtd_diff/V at +2 V", abs(r2 / R_DIFF_REF - 1) < args.tol,
		  f"{r2:.3e} V/V vs before {R_DIFF_REF:.2e} ({(r2/R_DIFF_REF-1)*100:+.1f}%)")
	check("rtd_diff polarity", abs((d2 - d0) + (dm2 - d0)) < 0.05 * abs(d2 - d0),
		  f"+2 V and -2 V readings {(d2-d0):.3e} / {(dm2-d0):.3e} (should be equal and opposite)")
	r1 = (d1 - d0) / 1
	check("rtd_diff linearity 1 V vs 2 V", abs(r1 / r2 - 1) < 0.1,
		  f"{r1:.3e} vs {r2:.3e} V/V ({(r1/r2-1)*100:+.1f}%; ~2% expected from self-heating)")

	ab0, ab2, abm2, ab1 = (mean_at(v, ab) for v in (0, 2, -2, 1))
	print(f"  rtd_abs mean: DC205 0 V {ab0:.5e}, +2 V {ab2:.5e}, -2 V {abm2:.5e}, +1 V {ab1:.5e}  (V)")
	if args.wiring == "shared":
		check("rtd_abs offset at 0 V", abs(ab0) < 1e-6, f"{ab0*1e9:.0f} nV (before: ~20 nV)")
		ra2 = (ab2 - ab0) / 2
		check("rtd_abs/V at +2 V", abs(ra2 / R_ABS_REF - 1) < args.tol,
			  f"{ra2:.4e} V/V vs before {R_ABS_REF:.2e} ({(ra2/R_ABS_REF-1)*100:+.2f}%)")
		check("rtd_abs polarity", abs((ab2 - ab0) + (abm2 - ab0)) < 0.05 * abs(ab2 - ab0),
			  f"+2 V and -2 V readings {(ab2-ab0):.4e} / {(abm2-ab0):.4e} (should be equal and opposite)")
		ra1 = (ab1 - ab0) / 1
		check("rtd_abs linearity 1 V vs 2 V", abs(ra1 / ra2 - 1) < 0.02,
			  f"{ra1:.4e} vs {ra2:.4e} V/V ({(ra1/ra2-1)*100:+.2f}%; ~0.03% expected from self-heating)")
		i2 = [i for i, (V, _) in enumerate(SEQUENCE) if V == 2]		# first and last +2 V step
		ab_first, ab_last = ab[good & (step == i2[0])].mean(), ab[good & (step == i2[-1])].mean()
		print(f"  rtd_abs drift over run: {(ab_last/ab_first-1)*1e6:+.0f} ppm (first vs last +2 V step)")
		return

	rabs = ab0 / args.vabs
	check("rtd_abs/V_abs", abs(rabs / R_ABS_REF - 1) < args.tol,
		  f"{rabs:.4e} V/V vs before {R_ABS_REF:.2e} ({(rabs/R_ABS_REF-1)*100:+.2f}%; 1 K ~ 0.4% for Pt)")
	xt = max(abs(ab2 - ab0), abs(abm2 - ab0)) / abs(ab0) * 1e6
	check("rtd_abs independent of DC205", xt < 100,
		  f"max change {xt:.0f} ppm when DC205 switches (should be ~0; noise ~50 ppm)")
	ab_first, ab_last = ab[good & (step == 0)].mean(), ab[good & (step == len(SEQUENCE) - 1)].mean()
	print(f"  rtd_abs drift over run: {(ab_last/ab_first-1)*1e6:+.0f} ppm "
		  f"(includes ~{(ab2-ab0)/ab0*1e6:+.0f} ppm cross-talk, if any)")


if __name__ == "__main__":
	main()
