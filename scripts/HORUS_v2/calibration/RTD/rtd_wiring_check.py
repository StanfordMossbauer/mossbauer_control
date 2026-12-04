"""
RTD wiring check, shared supply (HORUS v2).

Wiring: the DC205 (ASRL6) powers both RTD bridges. The 2182A (GPIB 7) reads
ch 1 = rtd_diff (differential bridge) and ch 2 = rtd_abs (absolute RTD), as in
mossbauer_sc_general_v3.py.

Steps the DC205 through

	0 V (45 s) -> +2 V (60 s) -> -2 V (60 s) -> +1 V (45 s) -> -1 V (45 s) -> 0 V (45 s)	(5 min)

and reads both channels every second. The first SETTLE_S (10 s) of each step are left out
of the checks. For each channel:

  - input connected   no overflow readings (9.9e37), no steady ramp within a step (floating
                      input / LO not connected), noise per reading below NOISE_MAX_V
  - offset at 0 V     below OFFSET_MAX_V with no excitation (thermal EMF / pickup)
  - response at 2 V   r = (V(+2 V) - V(-2 V)) / 4 V against the 23 Oct value: the same sign
                      (opposite = output leads reversed) and the right size (~0 = bridge not
                      powered or the input not across it)
  - polarity          V(+2 V) and V(-2 V) equal and opposite about the 0 V offset
                      (one-sided = a non-ohmic contact)
and for rtd_abs only, whose response is linear to ~0.01%:
  - 1 V vs 2 V        r(1 V) = r(2 V); a smaller r at 2 V means the shared supply sags
                      (current limit, e.g. a short in one of the bridges)

Not checked, because with one supply it cannot be: cross-talk between the bridges. Nor
whether the RTDs read the right temperature (no conversion to temperature yet).

Reference values: the 23 Oct run with this wiring
(scripts/rtd_calibration_data/rtd_calibration_v2_20261023_152814.csv).
rtd_diff measures a temperature difference, which changes with conditions (its ratio moved
by about +/-6% within 40 min on 23 Oct), so its size is only checked to a factor DIFF_FACTOR.
rtd_abs also moves with the absolute temperature; it is checked to ABS_TOL.

Outputs (data/): <stamp>_rtdwiringcheck_readings.csv  (every reading)
                 <stamp>_rtdwiringcheck_summary.csv   (one row per check)
                 <stamp>_rtdwiringcheck_plot.png      (DC205 setpoint and both channels against time)

Instruments: DC205 (ASRL6), Keithley 2182A (GPIB 7).
The DC205 is left at --final-voltage (2 V, the experiment's level) with the output on.

Do NOT run while mossbauer_sc_general_v3.py is running.
"""
import time
import csv
import os
import argparse
from datetime import datetime, timezone

import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

SEQUENCE = [(0, 45), (2, 60), (-2, 60), (1, 45), (-1, 45), (0, 45)]	# (V_dc205, hold s) = 300 s
SAMPLE_PERIOD_S = 1.0
SETTLE_S = 10					# s left out of the checks at the start of each step

DC205_ADDRESS = 'ASRL6::INSTR'
NVM_GPIB = 7					# 2182A: ch 1 rtd_diff, ch 2 rtd_abs
CHANNELS = ('rtd_diff', 'rtd_abs')

# 23 Oct run, same wiring (rtd_calibration_v2_20261023_152814.csv)
DIFF_REF = -1.150e-5			# rtd_diff / V_dc205 at +/-2 V (V/V); -1.22e-5 at 0.5-1 V (self-heating)
ABS_REF = -8.908e-3				# rtd_abs / V_dc205 at +/-2 V (V/V)
DIFF_FACTOR = 3					# rtd_diff ratio within DIFF_REF / 3 .. DIFF_REF * 3
ABS_TOL = 0.10					# rtd_abs ratio within 10% of ABS_REF
OFFSET_MAX_V = 1e-6				# |reading| at 0 V; 23 Oct: rtd_diff ~60 nV, rtd_abs ~10 nV
NOISE_MAX_V = 5e-6				# point-to-point noise per reading; 23 Oct: < 0.7 uV at 2 V
RAMP_MAX_V_S = 1e-5				# median drift within a step; 23 Oct: < 0.05 uV/s at 2 V
POLARITY_TOL = {'rtd_diff': 0.10, 'rtd_abs': 0.01}	# asymmetry; 23 Oct: 0.7% and 0.06%
ABS_LINEARITY_TOL = 0.005		# |r(1 V) / r(2 V) - 1| for rtd_abs; 23 Oct: 0.01%

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')


def check(results, channel, name, ok, msg):
	results.append((channel, name, 'PASS' if ok else 'WARN', msg))
	print(f"  [{'PASS' if ok else 'WARN'}] {name}: {msg}")


def analyse(rows):
	# rows: (step, V_set, t_step, t_rel, rtd_diff, rtd_abs)
	a = np.array(rows, dtype=float)
	step, V, ts = a[:, 0], a[:, 1], a[:, 2]
	good = ts >= SETTLE_S
	results, r2s = [], {}

	for k, ch in enumerate(CHANNELS):
		x = a[:, 4 + k]
		valid = np.isfinite(x) & (np.abs(x) < 1e30)
		print(f"\n{ch} (2182A ch {k + 1}):")

		def mean_at(v):
			m = good & valid & (V == v)
			return x[m].mean() if m.any() else np.nan

		v0, vp2, vm2, vp1, vm1 = (mean_at(v) for v in (0, 2, -2, 1, -1))
		print(f"  means: 0 V {v0:+.4e}, +2 V {vp2:+.4e}, -2 V {vm2:+.4e}, +1 V {vp1:+.4e}, -1 V {vm1:+.4e}  (V)")

		n_over = int(np.sum(np.abs(x) >= 1e30))
		ramps, noises = [], []
		for i in np.unique(step):
			m = (step == i) & good & valid
			if m.sum() > 2:
				ramps.append(np.median(np.diff(x[m]) / np.diff(ts[m])))
				noises.append(np.std(np.diff(x[m])) / np.sqrt(2))
		ramp = max(ramps, key=abs) if ramps else np.nan
		noise = max(noises) if noises else np.nan
		check(results, ch, 'input connected', n_over == 0 and abs(ramp) < RAMP_MAX_V_S and noise < NOISE_MAX_V,
			  f"{n_over} overflow readings, max drift within a step {ramp*1e6:+.3f} uV/s (limit {RAMP_MAX_V_S*1e6:g}), "
			  f"max noise {noise*1e6:.2f} uV (limit {NOISE_MAX_V*1e6:g}); a ramp or large noise = floating input")

		check(results, ch, 'offset at 0 V', abs(v0) < OFFSET_MAX_V,
			  f"{v0*1e9:+.0f} nV (limit {OFFSET_MAX_V*1e9:.0f} nV)")

		r2 = (vp2 - vm2) / 4
		ref = DIFF_REF if ch == 'rtd_diff' else ABS_REF
		q = r2 / ref
		if ch == 'rtd_diff':
			ok, lim = 1 / DIFF_FACTOR < q < DIFF_FACTOR, f"same sign, x{1/DIFF_FACTOR:.2f} to x{DIFF_FACTOR:g}"
		else:
			ok, lim = abs(q - 1) < ABS_TOL, f"within {ABS_TOL:.0%}"
		hint = ''
		if abs(q) < 0.05:
			hint = '; ~no response -> bridge not powered or the input not across it'
		elif q < 0:
			hint = '; SIGN REVERSED -> output leads swapped at the bridge or the 2182A'
			if ch == 'rtd_diff':
				hint += ' (or the temperature difference changed sign)'
		check(results, ch, 'response at 2 V', ok, f"{r2:+.4e} V/V vs 23 Oct {ref:+.3e} (x{q:.3f}; {lim}){hint}")
		r2s[ch] = r2

		asym = ((vp2 - v0) + (vm2 - v0)) / ((vp2 - vm2) / 2)
		check(results, ch, 'polarity', abs(asym) < POLARITY_TOL[ch],
			  f"+2 V {vp2 - v0:+.4e} V, -2 V {vm2 - v0:+.4e} V about the offset: asymmetry {asym:+.2%} "
			  f"(limit {POLARITY_TOL[ch]:.0%})")

		if ch == 'rtd_abs':
			r1 = (vp1 - vm1) / 2
			lin = r1 / r2 - 1
			check(results, ch, '1 V vs 2 V', abs(lin) < ABS_LINEARITY_TOL,
				  f"r(1 V) {r1:+.4e} vs r(2 V) {r2:+.4e} V/V: {lin:+.3%} (limit {ABS_LINEARITY_TOL:.1%}; "
				  f"> 0 = supply sags at 2 V)")

	if (abs(r2s['rtd_diff'] / ABS_REF - 1) < ABS_TOL
			and 1 / DIFF_FACTOR < r2s['rtd_abs'] / DIFF_REF < DIFF_FACTOR):
		print("\n[HINT] ch 1 and ch 2 look swapped: rtd_diff must be on 2182A channel 1, rtd_abs on channel 2")
	return results


def save_png(path, rows, stamp):
	a = np.array(rows, dtype=float)
	a[:, 4:][~(np.abs(a[:, 4:]) < 1e30)] = np.nan		# overflow readings would wreck the scale
	t = a[:, 3]
	fig, axs = plt.subplots(3, 1, figsize=(9, 7), sharex=True)
	axs[0].step(t, a[:, 1], where='post', color='k')
	axs[0].set_ylabel('DC205 setpoint (V)')
	axs[0].set_title(f"RTD wiring check {stamp}")
	axs[1].plot(t, a[:, 4] * 1e6, '.-', ms=3, lw=0.8, color='C0')
	axs[1].set_ylabel('rtd_diff, ch 1 (uV)')
	axs[2].plot(t, a[:, 5] * 1e3, '.-', ms=3, lw=0.8, color='C1')
	axs[2].set_ylabel('rtd_abs, ch 2 (mV)')
	axs[2].set_xlabel('time (s)')
	for ax in axs:
		ax.grid(alpha=0.3)
	fig.tight_layout()
	fig.savefig(path, dpi=120)
	plt.close(fig)


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--final-voltage', type=float, default=2.0, help='DC205 voltage to leave set afterwards (V)')
	ap.add_argument('--dc205', default=DC205_ADDRESS,
					help='VISA address of the DC205 (its USB-serial adapter gets a new COM number in another USB port)')
	args = ap.parse_args()

	import pyvisa
	from mossbauer_control.instruments import keithley, dc205

	visible = pyvisa.ResourceManager().list_resources()
	if not any(r.startswith('GPIB') and f"::{NVM_GPIB}::" in r for r in visible):
		raise SystemExit(f"[ERROR] RTD nanovoltmeter GPIB::{NVM_GPIB} not visible to VISA (found {visible}). "
						 "Check the USB-GPIB adapter / GPIB cable chain.")
	if args.dc205 not in visible:
		raise SystemExit(f"[ERROR] DC205 port {args.dc205} not visible to VISA (found {visible}). "
						 "Check that its USB-serial adapter (Prolific) is plugged in, or pass --dc205 with its new address.")
	try:
		supply = dc205(address=args.dc205)
	except pyvisa.errors.VisaIOError as e:
		raise SystemExit(f"[ERROR] cannot open the DC205 on {args.dc205} ({e}). "
						 "Is mossbauer_sc_general_v3.py or another program still using it?")
	try:
		if int(supply.query('RNGE?')) == 0:
			raise SystemExit("[ERROR] DC205 is on the 1 V range; switch it to 10 V first")
	except ValueError:
		print("[WARN] could not read the DC205 range")
	nvm = keithley(gpib_address=NVM_GPIB)

	os.makedirs(DATA_DIR, exist_ok=True)
	stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
	base = os.path.join(DATA_DIR, f"{stamp}_rtdwiringcheck")
	readings_csv = f"{base}_readings.csv"

	print(f"[test] DC205 {' -> '.join(f'{V:+g} V' for V, _ in SEQUENCE)}, "
		  f"{sum(h for _, h in SEQUENCE) / 60:.0f} min")
	supply.experiment_setup(V=0)		# output on, 0 V
	nvm.experiment_thermo_setup()

	rows = []
	try:
		with open(readings_csv, 'w', newline='') as fh:
			w = csv.writer(fh)
			w.writerow(['time_utc', 't_rel_s', 'step_index', 'V_set', 'V_dc205_readback', 't_step_s',
						'rtd_diff', 'rtd_abs'])
			t0 = time.monotonic()
			for i, (V, hold) in enumerate(SEQUENCE):
				supply.set_voltage(V)
				step_start = time.monotonic()
				try:
					V_rb = float(supply.query('VOLT?'))
				except (pyvisa.errors.VisaIOError, ValueError):
					V_rb = float('nan')
				print(f"[step {i}] DC205 {V:+g} V (reports {V_rb:+g}) for {hold} s")
				next_t = step_start
				while next_t < step_start + hold:
					t_dt = datetime.now(timezone.utc)
					t_now = time.monotonic()
					try:
						diff, ab = nvm.measure_both_v2()
					except (pyvisa.errors.VisaIOError, ValueError) as e:
						print(f"  [WARN] 2182A read failed ({e})")
						diff = ab = float('nan')
					w.writerow([t_dt.isoformat(), f"{t_now - t0:.3f}", i, V, V_rb, f"{t_now - step_start:.3f}",
								f"{diff:.9e}", f"{ab:.9e}"])
					fh.flush()
					rows.append((i, V, t_now - step_start, t_now - t0, diff, ab))
					if len(rows) % 10 == 1:
						print(f"  t={t_now - t0:5.0f} s  {V:+g} V  rtd_diff={diff:+.4e}  rtd_abs={ab:+.4e}")
					next_t += SAMPLE_PERIOD_S
					delay = next_t - time.monotonic()
					if delay > 0:
						time.sleep(delay)
					else:
						next_t = time.monotonic()	# fell behind; don't try to catch up
	except KeyboardInterrupt:
		print("[test] interrupted; checking the readings taken so far")
	finally:
		supply.set_voltage(args.final_voltage)
		print(f"[drive] DC205 left at {args.final_voltage:+g} V, output on")
		nvm.experiment_thermo_setup()		# 2182A back to continuous readings on ch 1
		supply.close()
		nvm.close()
		print(f"[saved] {readings_csv}")

	if not rows:
		return
	results = analyse(rows)

	summary_csv = f"{base}_summary.csv"
	with open(summary_csv, 'w', newline='') as fh:
		w = csv.writer(fh)
		w.writerow(['stamp', 'channel', 'check', 'result', 'detail'])
		for res in results:
			w.writerow([stamp, *res])
	print(f"\n[saved] {summary_csv}")
	png = f"{base}_plot.png"
	save_png(png, rows, stamp)
	print(f"[saved] {png}")

	warned = [f"{ch} {name}" for ch, name, result, _ in results if result == 'WARN']
	print(f"\n===== {len(results) - len(warned)}/{len(results)} checks passed =====")
	if warned:
		print("  WARN: " + ", ".join(warned))


if __name__ == '__main__':
	main()
