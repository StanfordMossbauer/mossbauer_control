"""
RTD calibration v3 (new wiring): long self-heating + copper-heating run.

Wiring: the DC205 (ASRL6) powers only the rtd_diff bridge; the abs RTD has its own
fixed supply (default 0.5 V) and is never changed here. So:

  - rtd_diff / V_dc205 shift with bridge power  -> self-heating of the bridge RTDs
                                                   (fast, seconds)
  - rtd_abs change with bridge power            -> the copper warming from the bridge
                                                   power (slow, copper thermal times)

Each test level V is one block:

	0 V cool-down (hold_zero)  ->  +Vref, -Vref  ->  level: +V/-V flipped every flip_s for hold
	->  +Vref, -Vref

- 0 V cool-down: no bridge power, the copper relaxes; gives the rtd_abs baseline and the
  rtd_diff offset.
- Vref right before and right after the level: the bridge RTDs lose their self-heating in
  seconds, but the copper is still warm. So s(V) - s(ref_after) is the self-heating alone,
  and s(ref_after) - s(ref_before) is the copper warming seen by the bridge.
- Flipping +/-V inside the level keeps the power constant (P ~ V^2) and cancels offsets.
- Level order is shuffled each cycle (seeded) so heating is not correlated with drift.

A short preflight (0 / +1 / -1 V) checks the wiring first and aborts if rtd_diff does not
follow the DC205 or rtd_abs is far from the expected value (override with --force).

Columns: time_utc, t_rel_s, step_index, cycle, block, phase, V_level, V_set,
         V_dc205_readback, V_abs_supply, t_step_s, t_phase_s, rtd_diff (ch1), rtd_abs (ch2)

Do NOT run while mossbauer_sc_general_v3.py is running.
"""
import time
import csv
import os
import json
import math
import random
import argparse
from datetime import datetime, timezone

import numpy as np

# reference values from before the rewiring (v2 run, low self-heating)
R_DIFF_REF = -1.20e-5		# rtd_diff / V_dc205   (V/V)
R_ABS_REF = -8.90e-3		# rtd_abs / V_abs      (V/V)

PREFLIGHT = [(0, 20), (1, 20), (-1, 20)]	# (V_dc205, hold s)


def build_sequence(args):
	# returns a list of (cycle, block, phase, V_level, V_set, hold_s)
	rng = random.Random(args.seed)
	seq = []
	block = 0
	for cycle in range(args.cycles):
		levels = list(args.levels)
		if not args.no_shuffle:
			rng.shuffle(levels)
		for V in levels:
			seq.append((cycle, block, "zero", 0.0, 0.0, args.hold_zero))
			for sign in (1, -1):
				seq.append((cycle, block, "ref_before", args.vref, sign * args.vref, args.hold_ref))
			n_flip = max(2, 2 * math.ceil(args.hold / args.flip / 2))		# even number of +/- steps
			for k in range(n_flip):
				seq.append((cycle, block, "level", V, (1 if k % 2 == 0 else -1) * V, args.hold / n_flip))
			for sign in (1, -1):
				seq.append((cycle, block, "ref_after", args.vref, sign * args.vref, args.hold_ref))
			block += 1
	seq.append((args.cycles, block, "zero", 0.0, 0.0, args.hold_zero))		# final cool-down
	return seq


def main():
	parser = argparse.ArgumentParser(description="RTD calibration v3: bridge self-heating + copper heating, up to 6 V")
	parser.add_argument("--levels", type=float, nargs="+", default=[1, 2, 3, 4, 5, 6],
						help="DC205 test voltage magnitudes (V)")
	parser.add_argument("--vref", type=float, default=0.5, help="Reference (low-power) DC205 voltage (V)")
	parser.add_argument("--vabs", type=float, default=0.5, help="Fixed supply voltage of the abs RTD (V), logged only")
	parser.add_argument("--cycles", type=int, default=2, help="Number of passes through all levels")
	parser.add_argument("--hold", type=float, default=900, help="Time at each test level (s), copper heating")
	parser.add_argument("--flip", type=float, default=60, help="Polarity flip interval within a level (s)")
	parser.add_argument("--hold-ref", type=float, default=60, help="Hold per polarity at Vref (s)")
	parser.add_argument("--hold-zero", type=float, default=600, help="0 V cool-down before each block (s)")
	parser.add_argument("--period", type=float, default=1.0, help="Sample period (s)")
	parser.add_argument("--seed", type=int, default=0, help="Seed for shuffling level order")
	parser.add_argument("--no-shuffle", action="store_true", help="Keep level order as given in every cycle")
	parser.add_argument("--vmax", type=float, default=6.0, help="Refuse to run any |V| above this")
	parser.add_argument("--final-voltage", type=float, default=0.0, help="DC205 voltage to leave set afterwards")
	parser.add_argument("--force", action="store_true", help="Run even if the preflight wiring check fails")
	parser.add_argument("--skip-preflight", action="store_true")
	parser.add_argument("--dry-run", action="store_true", help="Print the sequence and duration, don't touch hardware")
	parser.add_argument("--outdir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "rtd_calibration_data"))
	args = parser.parse_args()

	vmax_seq = max([abs(v) for v in args.levels] + [abs(args.vref), abs(args.final_voltage)])
	if vmax_seq > args.vmax:
		raise SystemExit(f"[ERROR] sequence reaches {vmax_seq} V > --vmax {args.vmax} V")

	seq = build_sequence(args)
	total = sum(s[-1] for s in seq) + (0 if args.skip_preflight else sum(h for _, h in PREFLIGHT))
	print(f"[INFO] {len(seq)} steps, {args.cycles} cycles, levels {args.levels} V, Vref {args.vref} V, V_abs {args.vabs} V")
	print(f"[INFO] per block: {args.hold_zero:.0f} s cool-down + 2x{args.hold_ref:.0f} s ref + {args.hold:.0f} s level "
		  f"(flip every {args.flip:.0f} s) + 2x{args.hold_ref:.0f} s ref")
	print(f"[INFO] Estimated duration {total/3600:.2f} h ({total/60:.0f} min)")
	if args.dry_run:
		t = 0
		last = None
		for i, (cycle, block, phase, V_level, V_set, hold) in enumerate(seq):
			if (block, phase) != last:
				print(f"  t={t/60:6.1f} min  cycle {cycle}  block {block:2d}  {phase:10s}  |V|={abs(V_level) if phase=='level' else abs(V_set):g} V")
				last = (block, phase)
			t += hold
		return

	# import here so --dry-run works without the instruments / pyvisa
	import pyvisa
	from mossbauer_control.instruments import keithley
	from mossbauer_control.instruments import dc205

	visible = pyvisa.ResourceManager().list_resources()
	if not any(r.startswith("GPIB") and "::7::" in r for r in visible):
		raise SystemExit(f"[ERROR] RTD nanovoltmeter GPIB::7 not visible to VISA (found {visible}). "
						 "Check the USB-GPIB adapter / GPIB cable chain.")

	os.makedirs(args.outdir, exist_ok=True)
	stem = os.path.join(args.outdir, datetime.now().strftime("rtd_calibration_v3_%Y%m%d_%H%M%S"))
	fname = stem + ".csv"
	with open(stem + ".json", "w") as f:
		json.dump({**vars(args), "start_local": datetime.now().isoformat(), "n_steps": len(seq),
				   "R_DIFF_REF": R_DIFF_REF, "R_ABS_REF": R_ABS_REF}, f, indent=2)

	RTD_voltagesupply = dc205(address="ASRL6::INSTR") 			# RTD diff bridge supply
	RTD_nanovoltmeter = keithley(gpib_address = 7) 				# RTD readout

	try:
		rng = int(RTD_voltagesupply.query("RNGE?"))
		if rng == 0 and vmax_seq > 1:
			raise SystemExit("[ERROR] DC205 is on the 1 V range; switch it to 10 V first")
	except (ValueError, IndexError):
		print("[WARN] could not read DC205 range")

	RTD_voltagesupply.experiment_setup(V=0)
	RTD_nanovoltmeter.experiment_thermo_setup()
	print(f"[INFO] Writing {fname}")

	with open(fname, "w", newline="") as f:
		writer = csv.writer(f)
		writer.writerow(["time_utc", "t_rel_s", "step_index", "cycle", "block", "phase", "V_level", "V_set",
						 "V_dc205_readback", "V_abs_supply", "t_step_s", "t_phase_s", "rtd_diff", "rtd_abs"])
		t0 = time.monotonic()

		def run_step(i, cycle, block, phase, V_level, V_set, hold, phase_start, verbose_every=30):
			nonlocal RTD_nanovoltmeter
			RTD_voltagesupply.set_voltage(V_set)
			step_start = time.monotonic()
			try:
				V_rb = float(RTD_voltagesupply.query("VOLT?"))
			except Exception:
				V_rb = float("nan")
			out = []
			next_t = step_start
			n = 0
			while next_t < step_start + hold:
				t_dt = datetime.now(timezone.utc)
				t_now = time.monotonic()
				try:
					rtd_diff, rtd_abs = RTD_nanovoltmeter.measure_both_v2()
				except (pyvisa.errors.VisaIOError, ValueError) as e:
					# dropped GPIB session or garbled reply: log NaN, try to reopen, keep going
					print(f"[WARN] nanovoltmeter read failed ({e}); reconnecting")
					rtd_diff = rtd_abs = float("nan")
					try:
						RTD_nanovoltmeter = keithley(gpib_address = 7)
						RTD_nanovoltmeter.experiment_thermo_setup()
					except Exception as e2:
						print(f"[WARN] reconnect failed ({e2})")
				writer.writerow([t_dt.isoformat(), f"{t_now-t0:.3f}", i, cycle, block, phase, V_level, V_set,
								 V_rb, args.vabs, f"{t_now-step_start:.3f}", f"{t_now-phase_start:.3f}",
								 f"{rtd_diff:.9e}", f"{rtd_abs:.9e}"])
				f.flush()
				out.append((t_now - step_start, rtd_diff, rtd_abs))
				if n % verbose_every == 0:
					print(f"  t={t_now-t0:8.1f}s  {phase:10s} Vin={V_set:+g}  rtd_diff={rtd_diff:.4e}  rtd_abs={rtd_abs:.4e}")
				n += 1
				next_t += args.period
				delay = next_t - time.monotonic()
				if delay > 0:
					time.sleep(delay)
				else:
					next_t = time.monotonic()	# fell behind; don't try to catch up
			return np.array(out)

		try:
			# ---- preflight wiring check -----------------------------------------
			if not args.skip_preflight:
				print("[INFO] Preflight wiring check (0 / +1 / -1 V)")
				res = {}
				ps = time.monotonic()
				for V, hold in PREFLIGHT:
					a = run_step(-1, -1, -1, "preflight", V, V, hold, ps, verbose_every=5)
					a = a[a[:, 0] >= 8]
					res[V] = (np.nanmean(a[:, 1]), np.nanmean(a[:, 2]), np.nanstd(a[:, 2]))
				r_diff = (res[1][0] - res[-1][0]) / 2
				abs0, abs_sd = res[0][1], res[0][2]
				abs_exp = R_ABS_REF * args.vabs
				problems = []
				if not (0.3 < r_diff / R_DIFF_REF < 3):
					problems.append(f"rtd_diff/V = {r_diff:.3e} V/V, expected ~{R_DIFF_REF:.2e} "
									"(bridge not powered or ch1 not across the bridge)")
				if not (0.5 < abs0 / abs_exp < 1.5):
					problems.append(f"rtd_abs = {abs0:.4e} V, expected ~{abs_exp:.3e} V for V_abs = {args.vabs} V")
				if abs_sd > 2e-5:
					problems.append(f"rtd_abs noise {abs_sd:.1e} V (before: ~2e-6 V) -> open/floating input or pickup")
				print(f"[PREFLIGHT] rtd_diff/V = {r_diff:.3e} V/V (expected {R_DIFF_REF:.2e}), "
					  f"rtd_abs = {abs0:.4e} V ± {abs_sd:.1e} (expected {abs_exp:.3e})")
				if problems:
					for p in problems:
						print(f"[PREFLIGHT FAIL] {p}")
					if not args.force:
						raise SystemExit("[ERROR] preflight failed; fix the wiring or rerun with --force")
				else:
					print("[PREFLIGHT] OK")

			# ---- main sequence ---------------------------------------------------
			last = None
			phase_start = time.monotonic()
			for i, (cycle, block, phase, V_level, V_set, hold) in enumerate(seq):
				if (block, phase) != last:
					phase_start = time.monotonic()
					last = (block, phase)
					remaining = sum(s[-1] for s in seq[i:])
					print(f"[STEP {i}/{len(seq)-1}] cycle {cycle} block {block} {phase}: "
						  f"|V|={abs(V_set):g} V, ~{remaining/60:.0f} min left")
				run_step(i, cycle, block, phase, V_level, V_set, hold, phase_start)
		except KeyboardInterrupt:
			print("[INFO] Interrupted")
		finally:
			RTD_voltagesupply.set_voltage(args.final_voltage)
			RTD_nanovoltmeter.experiment_thermo_setup()
			print(f"[INFO] Done. DC205 left at {args.final_voltage} V. Data in {fname}")


if __name__ == "__main__":
	main()
