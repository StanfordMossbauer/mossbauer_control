"""
RTD calibration v2: long self-heating run with polarity reversal, reference
brackets and 0 V resets. Logs both 2182A channels at ~1 Hz together with Vin.

Each level V is measured as one block:

	0 V reset  ->  +Vref, -Vref  ->  +V, -V  ->  +Vref, -Vref

- 0 V reset: the RTD cools back to ambient and the nanovoltmeter offset is measured directly.
- +/- pairs: the difference cancels thermal-EMF offsets.
- Vref before and after each level: the drift of the zero-power ratio is bracketed locally,
  so shift(V) = r(V) - r(Vref) is insensitive to slow ambient drift.
- Level order is shuffled each cycle (seeded) so heating is not correlated with drift.

Columns: time_utc, t_rel_s, step_index, cycle, block, phase, V_level, V_set,
         V_dc205_readback, t_step_s, rtd_diff (ch1), rtd_abs (ch2)

Do NOT run while mossbauer_sc_general_v3.py is running -- both talk to the same
DC205 (ASRL6) and 2182A (GPIB 7).
"""
import time
import csv
import os
import json
import random
import argparse
from datetime import datetime, timezone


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
			for sign in (1, -1):
				seq.append((cycle, block, "level", V, sign * V, args.hold))
			for sign in (1, -1):
				seq.append((cycle, block, "ref_after", args.vref, sign * args.vref, args.hold_ref))
			block += 1
	seq.append((args.cycles, block, "zero", 0.0, 0.0, args.hold_zero))		# final reset
	return seq


def main():
	parser = argparse.ArgumentParser(description="RTD calibration v2: self-heating run up to 8 V")
	parser.add_argument("--levels", type=float, nargs="+", default=[1, 2, 3, 4, 6, 8],
						help="Test voltage magnitudes (V); each is run at +V and -V")
	parser.add_argument("--vref", type=float, default=0.5, help="Reference (low-power) voltage magnitude (V)")
	parser.add_argument("--cycles", type=int, default=3, help="Number of passes through all levels")
	parser.add_argument("--hold", type=float, default=120, help="Hold per polarity at each test level (s)")
	parser.add_argument("--hold-ref", type=float, default=60, help="Hold per polarity at Vref (s)")
	parser.add_argument("--hold-zero", type=float, default=90, help="Hold at 0 V reset (s)")
	parser.add_argument("--period", type=float, default=1.0, help="Sample period (s)")
	parser.add_argument("--seed", type=int, default=0, help="Seed for shuffling level order")
	parser.add_argument("--no-shuffle", action="store_true", help="Keep level order as given in every cycle")
	parser.add_argument("--vmax", type=float, default=8.0, help="Refuse to run any |V| above this")
	parser.add_argument("--final-voltage", type=float, default=2.0, help="Voltage to leave the supply at afterwards")
	parser.add_argument("--dry-run", action="store_true", help="Print the sequence and duration, don't touch hardware")
	parser.add_argument("--outdir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "rtd_calibration_data"))
	args = parser.parse_args()

	vmax_seq = max([abs(v) for v in args.levels] + [abs(args.vref), abs(args.final_voltage)])
	if vmax_seq > args.vmax:
		raise SystemExit(f"[ERROR] sequence reaches {vmax_seq} V > --vmax {args.vmax} V")
	if vmax_seq > 10:
		raise SystemExit("[ERROR] DC205 10 V range exceeded; not supported by this script")

	seq = build_sequence(args)
	total = sum(s[-1] for s in seq)
	print(f"[INFO] {len(seq)} steps, {args.cycles} cycles, levels {args.levels} V, Vref {args.vref} V")
	print(f"[INFO] Estimated duration {total/3600:.2f} h ({total/60:.0f} min)")
	if args.dry_run:
		t = 0
		for i, (cycle, block, phase, V_level, V_set, hold) in enumerate(seq):
			print(f"  step {i:3d}  t={t/60:6.1f} min  cycle {cycle}  block {block:2d}  {phase:10s}  V_set={V_set:+5.2f} V  hold {hold:.0f} s")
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
	stem = os.path.join(args.outdir, datetime.now().strftime("rtd_calibration_v2_%Y%m%d_%H%M%S"))
	fname = stem + ".csv"
	with open(stem + ".json", "w") as f:
		json.dump({**vars(args), "start_local": datetime.now().isoformat(), "n_steps": len(seq)}, f, indent=2)

	RTD_voltagesupply = dc205(address="ASRL6::INSTR") 			# RTD voltage supply
	RTD_nanovoltmeter = keithley(gpib_address = 7) 				# RTD readout

	# DC205 range: 0 = +-1 V, 1 = +-10 V, 2 = +-100 V. Range can only be changed with the output off,
	# so just check it here rather than switching it under a live RTD.
	try:
		rng = int(RTD_voltagesupply.query("RNGE?"))
		print(f"[INFO] DC205 range setting {rng} ({['1 V', '10 V', '100 V'][rng]})")
		if rng == 0 and vmax_seq > 1:
			raise SystemExit("[ERROR] DC205 is on the 1 V range; switch it to 10 V first")
	except (ValueError, IndexError):
		print("[WARN] could not read DC205 range")

	print("[INFO] Setting up RTD voltage supply...")
	RTD_voltagesupply.experiment_setup(V=0)
	print("[INFO] Setting up RTD nanovoltmeter...")
	RTD_nanovoltmeter.experiment_thermo_setup()
	print(f"[INFO] Writing {fname}")

	with open(fname, "w", newline="") as f:
		writer = csv.writer(f)
		writer.writerow(["time_utc", "t_rel_s", "step_index", "cycle", "block", "phase", "V_level", "V_set",
						 "V_dc205_readback", "t_step_s", "rtd_diff", "rtd_abs"])

		t0 = time.monotonic()
		try:
			for i, (cycle, block, phase, V_level, V_set, hold) in enumerate(seq):
				RTD_voltagesupply.set_voltage(V_set)
				step_start = time.monotonic()
				try:
					V_rb = float(RTD_voltagesupply.query("VOLT?"))
				except Exception:
					V_rb = float("nan")
				remaining = total - sum(s[-1] for s in seq[:i])
				print(f"[STEP {i}/{len(seq)-1}] cycle {cycle} block {block} {phase}: V_set={V_set:+g} V "
					  f"(DC205 reports {V_rb}), ~{remaining/60:.0f} min left")

				step_end = step_start + hold
				next_t = step_start
				n = 0
				while next_t < step_end:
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
									 V_rb, f"{t_now-step_start:.3f}", f"{rtd_diff:.9e}", f"{rtd_abs:.9e}"])
					f.flush()
					if n % 10 == 0:
						print(f"  t={t_now-t0:8.1f}s  Vin={V_set:+g}  rtd_diff={rtd_diff:.4e}  rtd_abs={rtd_abs:.4e}")
					n += 1

					next_t += args.period
					delay = next_t - time.monotonic()
					if delay > 0:
						time.sleep(delay)
					else:
						next_t = time.monotonic()	# fell behind; don't try to catch up
		except KeyboardInterrupt:
			print("[INFO] Interrupted")
		finally:
			RTD_voltagesupply.set_voltage(args.final_voltage)
			RTD_nanovoltmeter.experiment_thermo_setup()
			print(f"[INFO] Done. Supply left at {args.final_voltage} V. Data in {fname}")


if __name__ == "__main__":
	main()
