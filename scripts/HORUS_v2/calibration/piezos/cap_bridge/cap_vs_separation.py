"""
Capacitance vs separation curve for the capacitance-bridge check of the small piezo (HORUS v2).

Set the ball-plane separation by hand from --start to --stop in --step steps (default 300 to
400 um by 10 um), read the capacitance off the AH2550A at each, and type it in when prompted:
a number in pF, 's' to skip the point, 'b' to go back one. The points are saved after every
entry, then fitted and plotted.

Fits (C in pF, d = separation in um, d_mid = middle of the measured separations):
  poly2 (default)  C = c0 + c1 (d - d_mid) + c2 (d - d_mid)^2
  log              C = a + b ln(d / d_mid)   sphere-plane in the proximity limit (d << ball
                                             radius), plus a stray capacitance
Both are fitted and plotted; --model sets the one small_piezo_cap_calibration.py uses to turn
capacitance back into separation. The curve is only used within the measured separations
+- EXTRAP_UM, and only if it is monotonic there.

--points FILE refits an existing (e.g. hand-edited) points CSV instead of prompting; the fit
and plot are written next to it, replacing those of the same name.

Outputs (data/): <stamp>_capcurve_points.csv  separation_um, C_pF (rewritten after every entry)
                 <stamp>_capcurve_fit.json    both fits and --model; read by small_piezo_cap_calibration.py
                 <stamp>_capcurve.png         points, fits and residuals
"""
import os
import csv
import json
import glob
import argparse
from datetime import datetime

import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

START_UM, STOP_UM, STEP_UM = 300, 400, 10
MODELS = {'poly2': 2, 'log': 1}		# model: polynomial degree in model_x
MODEL = 'poly2'
MIN_POINTS = 4						# poly2 needs > 3 points to have any residual
EXTRAP_UM = 10						# um beyond the measured separations the curve is still used
GRID_UM = 0.01						# um, grid step for inverting the curve

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')


def model_x(model, d, d_mid):
	# each model is a polynomial in this
	d = np.asarray(d, dtype=float)
	return d - d_mid if model == 'poly2' else np.log(d / d_mid)


def capacitance(curve, d):
	# C (pF) at separation d (um)
	return np.polyval(curve['coef'], model_x(curve['model'], d, curve['d_mid_um']))


def slope(curve, d):
	# dC/dd (pF/um) at separation d (um)
	dCdx = np.polyval(np.polyder(curve['coef']), model_x(curve['model'], d, curve['d_mid_um']))
	return dCdx if curve['model'] == 'poly2' else dCdx / np.asarray(d, dtype=float)


def inverse(curve):
	"""Separation (um) as a function of C (pF), over the measured separations +- EXTRAP_UM
	(NaN outside). Raises if the curve is not monotonic there."""
	lo, hi = curve['range_um']
	d = np.arange(lo - EXTRAP_UM, hi + EXTRAP_UM + GRID_UM / 2, GRID_UM)
	c = capacitance(curve, d)
	if not (np.all(np.diff(c) < 0) or np.all(np.diff(c) > 0)):
		raise ValueError(f"{curve['model']} curve is not monotonic over {d[0]:g}-{d[-1]:g} um: it cannot be inverted")
	if c[0] > c[-1]:
		d, c = d[::-1], c[::-1]
	return lambda C: np.interp(C, c, d, left=np.nan, right=np.nan)


def fit(d, C, model):
	d, C = np.asarray(d, dtype=float), np.asarray(C, dtype=float)
	d_mid = 0.5 * (d.min() + d.max())
	coef = np.polyfit(model_x(model, d, d_mid), C, MODELS[model])
	curve = dict(model=model, coef=coef.tolist(), d_mid_um=d_mid, range_um=[d.min(), d.max()])
	resid = C - capacitance(curve, d)
	curve.update(rms_resid_pF=float(np.sqrt(np.mean(resid ** 2))),
				 slope_mid_pF_per_um=float(slope(curve, d_mid)))
	return curve


def load_curve(path, model=None):
	# the fit saved by this script; model None = the one chosen there
	with open(path) as fh:
		saved = json.load(fh)
	model = model or saved['model']
	return dict(saved['fits'][model], file=path)


def latest_curve_file(data_dir=DATA_DIR):
	files = sorted(glob.glob(os.path.join(data_dir, '*_capcurve_fit.json')))		# stamps sort by time
	if not files:
		raise FileNotFoundError(f"no *_capcurve_fit.json in {data_dir}: run cap_vs_separation.py first")
	return files[-1]


def write_points(path, d, C):
	with open(path, 'w', newline='') as fh:
		w = csv.writer(fh)
		w.writerow(['separation_um', 'C_pF'])
		for di, ci in zip(d, C):
			if ci is not None:
				w.writerow([f"{di:g}", repr(ci)])


def read_points(path):
	with open(path, newline='') as fh:
		rows = list(csv.DictReader(fh))
	return (np.array([float(r['separation_um']) for r in rows]),
			np.array([float(r['C_pF']) for r in rows]))


def prompt_points(seps, path):
	print("type the capacitance (pF) at each separation; 's' skips the point, 'b' goes back one")
	C = [None] * len(seps)
	i = 0
	while i < len(seps):
		was = f"  (was {C[i]!r})" if C[i] is not None else ""
		s = input(f"  d = {seps[i]:g} um{was}:  C (pF) = ").strip().lower()
		if s == 'b':
			i = max(0, i - 1)
			continue
		if s == 's':
			C[i] = None
		else:
			try:
				C[i] = float(s)
			except ValueError:
				print("    not a number -- type C in pF, 's' or 'b'")
				continue
		write_points(path, seps, C)
		i += 1
	d = np.array([di for di, ci in zip(seps, C) if ci is not None], dtype=float)
	return d, np.array([ci for ci in C if ci is not None], dtype=float)


def save_png(path, d, C, fits, model, name):
	fig, (ax, axr) = plt.subplots(2, 1, figsize=(8.5, 7.5), sharex=True, gridspec_kw=dict(height_ratios=[3, 1.2]))
	dd = np.linspace(d.min() - EXTRAP_UM, d.max() + EXTRAP_UM, 400)
	ax.plot(d, C, 'o', color='k', ms=6, label='measured', zorder=3)
	for (m, curve), color in zip(fits.items(), ('tab:blue', 'tab:orange')):
		used = m == model
		ls = '-' if used else '--'
		ax.plot(dd, capacitance(curve, dd), ls, color=color, lw=1.8 if used else 1.1,
				label=f"{m}{' (used)' if used else ''}: rms residual {curve['rms_resid_pF'] * 1e3:.4f} fF,"
					  f" dC/dd at {curve['d_mid_um']:g} um = {curve['slope_mid_pF_per_um'] * 1e3:.4f} fF/um")
		axr.plot(d, (C - capacitance(curve, d)) * 1e3, 'o' + ls, color=color, lw=0.8, ms=4)
	for a in (ax, axr):
		a.axvspan(d.min(), d.max(), color='0.95', zorder=0)
		a.grid(alpha=0.3)
	axr.axhline(0, color='0.4', lw=0.8)
	ax.ticklabel_format(axis='y', useOffset=False)
	ax.set_ylabel('capacitance (pF)')
	axr.set_ylabel('residual (fF)')
	axr.set_xlabel('ball-plane separation (um)')
	ax.legend(fontsize=8, loc='upper right')
	ax.set_title(f"Capacitance vs separation  {name}")
	fig.savefig(path, dpi=150, bbox_inches='tight')
	plt.close(fig)


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--start', type=float, default=START_UM, help='first separation (um)')
	ap.add_argument('--stop', type=float, default=STOP_UM, help='last separation (um)')
	ap.add_argument('--step', type=float, default=STEP_UM, help='separation step (um)')
	ap.add_argument('--model', choices=list(MODELS), default=MODEL, help='fit used to convert C to separation')
	ap.add_argument('--points', help='refit this points CSV instead of prompting')
	args = ap.parse_args()

	if args.points:
		base = args.points[:-len('_points.csv')] if args.points.endswith('_points.csv') else os.path.splitext(args.points)[0]
		d, C = read_points(args.points)
	else:
		os.makedirs(DATA_DIR, exist_ok=True)
		stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
		base = os.path.join(DATA_DIR, f"{stamp}_capcurve")
		seps = np.arange(args.start, args.stop + args.step / 2, args.step)
		d, C = prompt_points(seps, f"{base}_points.csv")
		print(f"[saved] {base}_points.csv")
	if len(d) < MIN_POINTS:
		raise ValueError(f"{len(d)} points; at least {MIN_POINTS} are needed for the fits")
	order = np.argsort(d)
	d, C = d[order], C[order]
	if not (np.all(np.diff(C) < 0) or np.all(np.diff(C) > 0)):
		print("  [WARN] C is not monotonic in the separation -- check the entries for a typo")

	fits = {m: fit(d, C, m) for m in MODELS}
	for m, curve in fits.items():
		try:
			inverse(curve)
			mono = ""
		except ValueError as e:
			mono = f"  [WARN] {e}"
		print(f"[fit] {m}{' (used)' if m == args.model else ''}: rms residual {curve['rms_resid_pF'] * 1e3:.4f} fF,"
			  f" dC/dd at {curve['d_mid_um']:g} um = {curve['slope_mid_pF_per_um'] * 1e3:.4f} fF/um{mono}")
	used = fits[args.model]
	print("[fit] residuals of " + args.model + " (fF): "
		  + ", ".join(f"{di:g} um {(ci - capacitance(used, di)) * 1e3:+.4f}" for di, ci in zip(d, C)))

	name = os.path.basename(base)
	saved = dict(name=name, points=dict(separation_um=d.tolist(), C_pF=C.tolist()), range_um=[d.min(), d.max()],
				 model=args.model, extrap_um=EXTRAP_UM, fits=fits)
	with open(f"{base}_fit.json", 'w') as fh:
		json.dump(saved, fh, indent=1)
	save_png(f"{base}.png", d, C, fits, args.model, name)
	print(f"[saved] {base}_fit.json")
	print(f"[saved] {base}.png")


if __name__ == '__main__':
	main()
