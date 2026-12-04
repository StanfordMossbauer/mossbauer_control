"""
Large piezo calibration (HORUS v2).

Drives the large piezo with the DS360 (20 Vpp sine, 10 Hz) and reads the strain gauge on
the SR860 lock-in: R (V_rms) at the drive frequency -> Vpp = 2*sqrt(2)*R.

The test is repeated REPEATS (3) separate times -- drive off between runs, lock-in reset,
re-settled and re-ranged each run -- and the Vpp values are reported as mean +/- standard
error of the mean (std in brackets) over the runs.

The drive Vpp is the DS360 setpoint; nothing measures it.

NOTE: the strain gauge is supplied 2 V by default (STRAIN_GAUGE_SUPPLY_V; --supply to change).
Its readout scales with this excitation, so record it with every calibration. The script
does not set the supply -- --supply only records the value set by hand on the supply.

Wiring:
	DS360 output       -> large piezo
	DS360 sync (TTL)   -> SR860 REF IN (external TTL reference)
	strain gauge out   -> SR860 A/B input (A-B differential)

Instruments: DS360 (GPIB 8), SR860 (GPIB 4).
The DS360 output is switched off between runs and at the end.

Outputs (data/): <stamp>_largepiezocalib_summary.csv  (one row per run + mean / std / sem rows)
                 <stamp>_largepiezocalib_summary.png  (summary numbers: mean +/- sem, per-run values)

Do NOT run while mossbauer_sc_general_v3.py is running.
"""
import time
import csv
import os
import math
import argparse
from datetime import datetime

import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

DRIVE_F = 10					# Hz
DRIVE_VPP = 20					# V peak-to-peak (+/-10 V)
STRAIN_GAUGE_SUPPLY_V = 2.0		# V, excitation supplied to the strain gauge
REPEATS = 3						# separate runs of the test
REPEAT_PAUSE_S = 5.0			# s with the drive off between runs

DS360_GPIB = 8
SR860_GPIB = 4					# was 10 in the v3 scripts

LOCKIN_TC_PERIODS = 10			# time constant = this many drive periods (1 s at 10 Hz)
LOCKIN_SETTLE_TC = 10			# wait this many time constants before reading
LOCKIN_N = 20					# readings averaged
LOCKIN_DT = 0.5					# s between readings

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')

STATS_KEYS = ['lockin_Vpp', 'lockin_R_Vrms', 'lockin_theta_deg', 'lockin_f_ref']


def read_lockin(lock_in, args):
	lock_in.experiment_setup()			# ext TTL ref, A-B, DC, float, 100 mV input range
	tc_req = args.tc if args.tc is not None else LOCKIN_TC_PERIODS / args.f
	tc = lock_in.set_time_constant(tc_req)		# snaps to the nearest SR860 setting
	time.sleep(3)
	lock_in.auto_sensitivity()			# ARNG: auto input range
	time.sleep(3)
	lock_in.instrument.write("ASCL")	# auto scale sensitivity
	print(f"[lock-in] time constant {tc} s, settling {LOCKIN_SETTLE_TC * tc:.1f} s ...")
	time.sleep(LOCKIN_SETTLE_TC * tc)

	rows = []
	for i in range(args.n):
		rows.append(lock_in.read_all())
		time.sleep(LOCKIN_DT)
	rows = np.array(rows)
	R, theta, f_ref = rows[:, 0], rows[:, 1], rows[:, 2]

	res = dict(
		tc=tc,
		R_mean=R.mean(), R_std=R.std(ddof=1),
		theta_mean=theta.mean(), theta_std=theta.std(ddof=1),
		f_ref_mean=f_ref.mean(),
	)
	res['Vpp_lockin'] = 2 * math.sqrt(2) * res['R_mean']
	res['Vpp_lockin_std'] = 2 * math.sqrt(2) * res['R_std']
	return res


def save_png(path, rows, st, args, stamp, title_tag):
	# text only: the summary numbers
	def line(label, k, scale=1e3, unit='mV', fmt='.4f'):
		s = st[k]
		return (f"  {label:28s} {s['mean'] * scale:{fmt}} ± {s['sem'] * scale:.2g} {unit}"
				f"  (std {s['std'] * scale:.2g})")

	lines = [
		f"mean ± standard error over {len(rows)} runs (std of runs):",
		line('strain Vpp, lock-in 2√2·R', 'lockin_Vpp'),
		line('lock-in R', 'lockin_R_Vrms', unit='mV rms'),
		line('lock-in phase', 'lockin_theta_deg', 1, 'deg', '.2f'),
		line('lock-in f_ref', 'lockin_f_ref', 1, 'Hz', '.3f'),
		"",
		f"per run (std: of the {args.n} lock-in readings):",
		f"  {'run':>3s}  {'Vpp (mV)':>10s}  {'std (mV)':>9s}  {'phase (deg)':>11s}  {'f_ref (Hz)':>10s}",
	]
	for r in rows:
		lines.append(f"  {r['run']:3d}  {r['lockin_Vpp'] * 1e3:10.4f}  {r['lockin_Vpp_std'] * 1e3:9.2g}"
					 f"  {r['lockin_theta_deg']:11.2f}  {r['lockin_f_ref']:10.3f}")
	lines += [
		"",
		f"DS360: {args.vpp:g} Vpp sine, {args.f:g} Hz (setpoint);  SR860 time constant"
		f" {rows[0]['lockin_tc_s']:g} s, {args.n} readings/run",
		f"strain gauge supplied {args.supply:g} V",
	]

	fig, ax = plt.subplots(figsize=(9, 0.17 * len(lines)))
	ax.axis('off')
	ax.set_title(f"{title_tag}  {stamp}  ({len(rows)} runs, SR860 lock-in)", loc='left')
	ax.text(0.0, 1.0, "\n".join(lines), transform=ax.transAxes, va='top', ha='left', family='monospace',
			fontsize=10, bbox=dict(boxstyle='round', facecolor='white'))
	fig.savefig(path, dpi=150, bbox_inches='tight')
	plt.close(fig)


def run_once(drive, lock_in, args, run):
	print(f"\n===== run {run}/{args.repeats} =====")
	drive.experiment_setup(f=args.f, Vpp=args.vpp)
	print(f"[drive] DS360 on: {args.vpp:g} Vpp sine, {args.f:g} Hz, 0 V offset")
	time.sleep(args.drive_settle)

	lock = read_lockin(lock_in, args)
	drive.output_off()
	print("[drive] DS360 output off")
	print(f"[lock-in] f_ref = {lock['f_ref_mean']:.3f} Hz")
	if abs(lock['f_ref_mean'] - args.f) > 0.05 * args.f:
		print(f"  [WARN] f_ref != {args.f:g} Hz -> check DS360 sync -> SR860 REF IN")
	print(f"[lock-in] R = {lock['R_mean']:.6e} +/- {lock['R_std']:.1e} V_rms,"
		  f" theta = {lock['theta_mean']:.2f} +/- {lock['theta_std']:.2f} deg")
	print(f"[lock-in] Vpp = 2*sqrt(2)*R = {lock['Vpp_lockin']:.6e} +/- {lock['Vpp_lockin_std']:.1e} V"
		  f"   (strain gauge supplied {args.supply:g} V)")

	return dict(
		run=run, drive_vpp_set=args.vpp, drive_f_set=args.f,
		strain_gauge_supply_V=args.supply,
		lockin_tc_s=lock['tc'], lockin_n=args.n,
		lockin_f_ref=lock['f_ref_mean'],
		lockin_R_Vrms=lock['R_mean'], lockin_R_std=lock['R_std'],
		lockin_theta_deg=lock['theta_mean'], lockin_theta_std=lock['theta_std'],
		lockin_Vpp=lock['Vpp_lockin'], lockin_Vpp_std=lock['Vpp_lockin_std'],
	)


def run_stats(rows, keys):
	out = {}
	for k in keys:
		x = np.array([r[k] for r in rows], dtype=float)
		std = x.std(ddof=1) if len(x) > 1 else float('nan')
		out[k] = dict(mean=x.mean(), std=std, sem=std / math.sqrt(len(x)), n=len(x))
	return out


def write_summary(path, rows, stamp):
	# one row per run, then mean / std / sem rows over the runs
	keys = [k for k in rows[0] if k != 'run']
	st = run_stats(rows, keys)
	with open(path, 'w', newline='') as fh:
		w = csv.writer(fh)
		w.writerow(['stamp', 'run'] + keys)
		for r in rows:
			w.writerow([stamp, r['run']] + [r[k] for k in keys])
		for stat in ('mean', 'std', 'sem'):
			w.writerow([stamp, stat] + [f"{st[k][stat]:.9e}" for k in keys])


def main(drive_f=DRIVE_F, tag='largepiezocalib', title_tag='Large piezo calibration', doc=__doc__):
	ap = argparse.ArgumentParser(description=doc, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--vpp', type=float, default=DRIVE_VPP, help='drive Vpp (V)')
	ap.add_argument('--f', type=float, default=drive_f, help='drive frequency (Hz)')
	ap.add_argument('--tc', type=float, default=None,
					help=f'lock-in time constant (s); default {LOCKIN_TC_PERIODS} drive periods')
	ap.add_argument('--n', type=int, default=LOCKIN_N, help='lock-in readings to average')
	ap.add_argument('--drive-settle', type=float, default=5.0, help='s to wait after drive on')
	ap.add_argument('--repeats', type=int, default=REPEATS, help='separate runs of the test')
	ap.add_argument('--pause', type=float, default=REPEAT_PAUSE_S, help='s with the drive off between runs')
	ap.add_argument('--supply', type=float, default=STRAIN_GAUGE_SUPPLY_V,
					help='strain gauge excitation (V) set on the supply; recorded only, not set')
	args = ap.parse_args()

	from mossbauer_control.instruments import DS360, SRS860

	os.makedirs(DATA_DIR, exist_ok=True)
	stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
	base = os.path.join(DATA_DIR, f"{stamp}_{tag}")

	print(f"NOTE: strain gauge is supplied {args.supply:g} V (set by hand on the supply)")
	print(f"[test] {args.repeats} separate runs at {args.vpp:g} Vpp, {args.f:g} Hz")

	drive = lock_in = None
	rows = []
	try:
		drive = DS360(gpib_address=DS360_GPIB)
		lock_in = SRS860(gpib_address=SR860_GPIB)

		for run in range(1, args.repeats + 1):
			if run > 1:
				print(f"[test] drive off for {args.pause:g} s before the next run")
				time.sleep(args.pause)
			rows.append(run_once(drive, lock_in, args, run))

	finally:
		if drive is not None:
			drive.output_off()
			print("[drive] DS360 output off")
			drive.close()
		if lock_in is not None:
			lock_in.close()

		if rows:	# also keeps the completed runs if a later one failed
			summary_csv = f"{base}_summary.csv"
			write_summary(summary_csv, rows, stamp)
			print(f"[saved] {summary_csv}")

	st = run_stats(rows, STATS_KEYS)
	png = f"{base}_summary.png"
	save_png(png, rows, st, args, stamp, title_tag)
	print(f"[saved] {png}")

	def line(label, k, unit='V'):
		s = st[k]
		return (f"  {label:28s} = {s['mean']:.6e} +/- {s['sem']:.1e} {unit}"
				f"   (std {s['std']:.1e}, {s['n']} runs)")

	print(f"\n===== {args.f:g} Hz, {args.vpp:g} Vpp: mean +/- standard error over {len(rows)} runs =====")
	print(line('strain Vpp, lock-in 2*sqrt2*R', 'lockin_Vpp'))
	print(line('lock-in R', 'lockin_R_Vrms', 'V_rms'))
	print(line('lock-in phase', 'lockin_theta_deg', 'deg'))
	print(f"  (strain gauge supplied {args.supply:g} V)")


if __name__ == '__main__':
	main()
