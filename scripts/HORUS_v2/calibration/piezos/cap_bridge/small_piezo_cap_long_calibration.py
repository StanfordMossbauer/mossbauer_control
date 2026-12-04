"""
Long-time stability of the small piezo strain gauge calibration against the capacitance bridge (HORUS v2).

small_piezo_cap_calibration.py run for --hours (HOURS = 12 h) to see how stable the calibration
factor (mV/um/V) is: REST_S at 0 A, as many +-100 nA cycles (300 s per ramp, 0 -> ~50 V -> 0) as
fit, REST_S at 0 A -- 70 cycles for 12 h. Drive, readout and the per-ramp fits are those of
small_piezo_cap_calibration.py (see there). In addition:
  - before the drive, check_bridge() confirms the bridge works: it names itself an AH2550A, and
    BRIDGE_CHECK_N readings at the run's AVERAGE each have C to >= BRIDGE_CHECK_DECIMALS decimals
    (pF), no bridge message, a gap inside the curve, and spread by < BRIDGE_CHECK_SPREAD_PF. Then one
    test reading checks the strain gauge (and the Yoctopuces). --check-only stops there: nothing is
    driven and no files are written.
  - both Yoctopuces (T, H, P) are read during each bridge measurement, so the factor can be set
    against the temperature; one that cannot be opened (or --no-yocto) gives NaN, and the run goes on.
  - a failed reading is reported and skipped; scc.MAX_READ_ERRORS in a row stop the run, which is
    then analysed like one stopped with Ctrl-C. The bridge timeout is cut to BRIDGE_TIMEOUT_S, so a
    hung reading delays a drive step by at most that (~2.5 V of ramp, inside the compliance margin).
  - each cycle's factor is printed as the cycle ends; everything printed also goes to <name>_log.txt.
  - the plot adds the factor against time -- each ramp, each cycle (mean of its up and down ramp,
    which cancels a linear gap drift) and the temperatures -- and the summary its mean, spread,
    trend (%/h of its magnitude) and dependence on T setup (%/K).

Caveats as in small_piezo_cap_calibration.py. Over many cycles the 6220 +I/-I mismatch adds up
(~-0.08 V per cycle in small_piezo_long_calibration.py runs, i.e. a few V after 12 h): discharge
the piezo after the run.

Instruments: as small_piezo_cap_calibration.py (6220 GPIB 12, 2182A GPIB 6, AH2550A GPIB 28),
plus Yoctopuce METEOMK2-2F75D7 (setup) and METEOMK2-2F75B1 (room), USB.

Outputs (data/): <name>_readings.csv  one row per reading, written as it goes (+ T, H, P of both Yoctopuces)
                 <name>_ramps.csv     one row per ramp (+ mean T setup)
                 <name>_cycles.csv    one row per complete cycle: up, down and mean factor, T, gap
                 <name>_summary.csv   settings + results
                 <name>_plot.png      displacement and strain; factor and temperature; strain vs displacement
                 <name>_log.txt       everything printed
  <name> = <stamp>_capcalib_<hours>h (planned)

Do NOT run while mossbauer_sc_general_v3.py is running (same 2182A and Yoctopuces; with --no-yocto, same 2182A).
"""
import os
import re
import sys
import csv
import math
import time
import argparse
from datetime import datetime

import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

import small_piezo_cap_calibration as scc			# also puts piezos/ on sys.path
import small_piezo_long_calibration as splc
import cap_vs_separation as cvs

HOURS = 12						# planned run time: the rests + as many whole cycles as fit
REST_S = 600					# s at 0 A before and after the cycles
BRIDGE_CHECK_N = 4				# readings in the bridge check
BRIDGE_CHECK_DECIMALS = 6		# decimals of C (pF) each check reading needs (1 aF; AVERAGE 7 gave 7)
BRIDGE_CHECK_SPREAD_PF = 5e-5	# pF, max - min of the check readings (50 aF ~ 120 nm; 7-17 aF seen)
BRIDGE_TIMEOUT_S = 15			# s, bridge timeout during the run (at least 3 x a reading)
YOCTO_SETUP = 'METEOMK2-2F75D7'	# replaces METEOMK2-2377A2 (broken, Dec 2026; as RTD/rtd_logger.py)
YOCTO_ROOM = splc.YOCTO_ROOM
YOCTO_COLUMNS = ['T_setup_C', 'H_setup', 'P_setup', 'T_room_C', 'H_room', 'P_room']
COLUMNS = scc.COLUMNS + YOCTO_COLUMNS
DATA_DIR = scc.DATA_DIR

C_FIELD = re.compile(r"\bC[=<>]\s*(\S+)")


class Tee:
	# writes to the console and to the run's log file
	def __init__(self, stream, fh):
		self.stream, self.fh = stream, fh

	def write(self, s):
		self.stream.write(s)
		self.fh.write(s)
		self.fh.flush()

	def flush(self):
		self.stream.flush()
		self.fh.flush()


def check_bridge(bridge, to_sep, average):
	"""Confirm the bridge works before the drive (see the docstring) -> s per reading.
	Raises RuntimeError listing everything that failed."""
	from mossbauer_control.instruments.AH2550A import parse_reading
	problems = []
	idn = bridge.get_idn()
	if 'AH2550A' not in idn:
		problems.append(f"*IDN? does not name an AH2550A: {idn!r}")
	if bridge.get_average() != average:
		problems.append(f"AVERAGE is {bridge.get_average()}, not {average}")
	C, seps, times = [], [], []
	for i in range(1, BRIDGE_CHECK_N + 1):
		t = time.perf_counter()
		msg = bridge.query("SINGLE")
		times.append(time.perf_counter() - t)
		r = parse_reading(msg)
		m = C_FIELD.search(msg)
		if 'C' not in r or m is None:
			problems.append(f"reading {i} is not a reading: {msg!r}")
			continue
		decimals = len(m.group(1).partition('.')[2])
		sep = float(to_sep(r['C']))
		C.append(r['C'])
		seps.append(sep)
		print(f"[check] reading {i}/{BRIDGE_CHECK_N}: {msg}  ({times[-1]:.2f} s) -> gap {sep:.3f} um")
		if r['C_rel'] != '=':
			problems.append(f"reading {i}: C is only a bound")
		if decimals < BRIDGE_CHECK_DECIMALS:
			problems.append(f"reading {i}: C to {decimals} decimals (< {BRIDGE_CHECK_DECIMALS}): too coarse")
		if r['message']:
			problems.append(f"reading {i}: bridge message {r['message']!r}")
		if not math.isfinite(sep):
			problems.append(f"reading {i}: C = {r['C']} pF is outside the curve")
	spread = max(C) - min(C) if C else math.nan
	if C and not spread < BRIDGE_CHECK_SPREAD_PF:
		problems.append(f"readings spread by {spread * 1e6:.1f} aF (> {BRIDGE_CHECK_SPREAD_PF * 1e6:g} aF)")
	if problems:
		raise RuntimeError("bridge check failed: " + "; ".join(problems))
	print(f"[check] bridge OK: C = {np.mean(C):.7f} pF (spread {spread * 1e6:.1f} aF), gap {np.mean(seps):.3f} um,"
		  f" {max(times):.2f} s per reading at AVERAGE {average}")
	return max(times)


def open_yoctos(Yoctopuce):
	# {serial: Yoctopuce} of those that answer; the others give NaN (with a warning)
	yoctos = {}
	for serial in (YOCTO_SETUP, YOCTO_ROOM):
		try:
			y = Yoctopuce(serial)
			if y.measure()[0] < splc.YOCTO_INVALID:
				raise RuntimeError("not responding (offline?)")
			yoctos[serial] = y
		except (Exception, SystemExit) as e:		# Yoctopuce() calls sys.exit if the USB hub cannot be registered
			print(f"  [WARN] Yoctopuce {serial}: {e!r} -- its T, H, P are NaN")
	return yoctos


def env_reader(yoctos):
	# during() for scc.read_tick: T, H, P of both Yoctopuces; NaN for one not open or whose read fails
	def during():
		env = []
		for serial in (YOCTO_SETUP, YOCTO_ROOM):
			try:
				T, H, P = yoctos[serial].measure()
				if T < splc.YOCTO_INVALID:
					raise ValueError("invalid")
			except Exception:
				T = H = P = math.nan
			env += [T, H, P]
		return dict(zip(YOCTO_COLUMNS, env))
	return during


def cycle_factors(rows, c, supply):
	# complete cycle c: factor (mV/um/V) of its up and down ramp and their mean; mean T and gap over it
	t = np.array([r['t_cap_s'] for r in rows])
	sep = np.array([r['separation_um'] for r in rows])
	strain = np.interp(t, [r['t_strain_s'] for r in rows], [r['V_strain_V'] for r in rows])
	out = {}
	for direction, ta, tb in (('up', c['up'], c['flip']), ('down', c['flip'], c['end'])):
		m = np.isfinite(sep) & (t >= ta) & (t < tb)
		out[direction] = scc.fit_line(sep[m], strain[m] * 1e3)[0] / supply if m.sum() >= 3 else math.nan
	out['mean'] = 0.5 * (out['up'] + out['down'])
	m = (t >= c['up']) & (t < c['end'])
	for key, column in (('T_setup_C', 'T_setup_C'), ('T_room_C', 'T_room_C'), ('gap_um', 'separation_um')):
		out[key] = splc.stats([r[column] for r, k in zip(rows, m) if k])['mean']
	return out


def cycle_reporter(args):
	# on_step for scc.run_cycles: prints each cycle's factor as the cycle ends
	n_done = 0

	def on_step(cycles, rows):
		nonlocal n_done
		ended = [c for c in cycles if c['end'] is not None]
		for i in range(n_done, len(ended)):
			f = cycle_factors(rows, ended[i], args.supply)
			print(f"[cycle {i + 1}/{args.cycles}] factor up {f['up']:.5f}, down {f['down']:.5f}, mean {f['mean']:.5f}"
				  f" mV/um/V;  T setup {f['T_setup_C']:.3f} C, gap {f['gap_um']:.3f} um")
		n_done = len(ended)
	return on_step


def line_fit(x, y):
	# slope of a straight line and its standard error (NaN with < 4 points)
	x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
	if len(x) < 4:
		return (np.polyfit(x, y, 1)[0] if len(x) >= 2 else math.nan), math.nan
	p, cov = np.polyfit(x, y, 1, cov=True)
	return p[0], math.sqrt(cov[0, 0])


def stability(run, args):
	# per complete cycle: time, factors, T, gap; and the mean, spread, trend and T dependence of the cycle factors
	per = []
	for i, c in enumerate(run['cycles'], start=1):
		if c['end'] is None:
			continue
		f = cycle_factors(run['rows'], c, args.supply)
		per.append(dict(cycle=i, t_mid_h=0.5 * (c['up'] + c['end']) / 3600, factor_up=f['up'], factor_down=f['down'],
						factor_mean=f['mean'], T_setup_mean_C=f['T_setup_C'], T_room_mean_C=f['T_room_C'],
						gap_mean_um=f['gap_um']))
	nan = float('nan')
	f = np.array([p['factor_mean'] for p in per])
	th = np.array([p['t_mid_h'] for p in per])
	T = np.array([p['T_setup_mean_C'] for p in per])
	ok = np.isfinite(f)
	s = splc.stats(f)
	st = dict(per=per, factor=s, sem=s['std'] / math.sqrt(s['n']) if s['n'] > 1 else nan,
			  span_h=float(th[ok].max() - th[ok].min()) if ok.sum() > 1 else nan,
			  trend=nan, trend_err=nan, T_coef=nan, T_coef_err=nan, T_min=nan, T_max=nan)
	if ok.sum() >= 2:
		mag = f[ok] * np.sign(s['mean'])				# magnitude of the factor
		slope, err = line_fit(th[ok], mag)
		st.update(trend=100 * slope / abs(s['mean']), trend_err=100 * err / abs(s['mean']))
	okT = ok & np.isfinite(T)
	if okT.sum() >= 2:
		st.update(T_min=float(T[okT].min()), T_max=float(T[okT].max()))
		if np.ptp(T[okT]) > 0.01:
			slope, err = line_fit(T[okT], f[okT] * np.sign(s['mean']))
			st.update(T_coef=100 * slope / abs(s['mean']), T_coef_err=100 * err / abs(s['mean']))
	return st


def save_png(path, run, res, st, info, name):
	fig, (axD, axF, axX) = plt.subplots(3, 1, figsize=(13, 18), gridspec_kw=dict(height_ratios=[1, 1.1, 1.1], hspace=0.38))
	col, t = res['col'], res['t']
	th = t / 3600
	T_setup = np.array([r['T_setup_C'] for r in run['rows']])
	T_room = np.array([r['T_room_C'] for r in run['rows']])

	# displacement and strain against time
	axS = axD.twinx()
	axD.plot(th, res['disp'], '.', color='tab:green', ms=1.5, label='displacement (bridge; > 0: gap opens)')
	axS.plot(col['t_strain_s'] / 3600, col['V_strain_V'] * 1e3, '.', color='tab:purple', ms=1.5, label='strain gauge (2182A)')
	axD.set_xlabel('time since start (h)')
	axD.set_ylabel('displacement (um)', color='tab:green')
	axS.set_ylabel('strain gauge readout (mV)', color='tab:purple')
	axD.tick_params(axis='y', colors='tab:green')
	axS.tick_params(axis='y', colors='tab:purple')
	for ax in (axD, axS):
		ax.ticklabel_format(axis='y', useOffset=False)
	axD.grid(alpha=0.3)
	h1, l1 = axD.get_legend_handles_labels()
	h2, l2 = axS.get_legend_handles_labels()
	axD.legend(h1 + h2, l1 + l2, loc='lower center', bbox_to_anchor=(0.5, 1.0), ncol=2, fontsize=8.5, frameon=False,
			   markerscale=4)

	# calibration factor against time, with the temperatures
	s = st['factor']
	if np.isfinite(s['std']):
		axF.axhspan(s['mean'] - s['std'], s['mean'] + s['std'], color='0.9', zorder=0, label='± std of the cycles')
	for direction, color in (('up', 'tab:red'), ('down', 'tab:blue')):
		rr = [r for r in res['ramps'] if r['direction'] == direction]
		axF.plot([0.5 * (r['t_start_s'] + r['t_end_s']) / 3600 for r in rr], [r['factor_mV_per_um_per_V'] for r in rr],
				 '.', color=color, ms=5, alpha=0.5, label=f'{direction} ramps')
	axF.plot([p['t_mid_h'] for p in st['per']], [p['factor_mean'] for p in st['per']], 'o-', color='k', ms=3.5, lw=1,
			 label='cycle (mean of up and down)')
	if np.isfinite(s['mean']):
		axF.axhline(s['mean'], color='0.3', lw=0.8, ls='--', label=f"mean of the cycles {s['mean']:.5f}")
	axT = axF.twinx()
	axT.plot(th, T_setup, color='tab:orange', lw=1, label=f'T setup ({YOCTO_SETUP})')
	axT.plot(th, T_room, color='tab:brown', lw=1, alpha=0.7, label=f'T room ({YOCTO_ROOM})')
	axF.set_xlim(axD.get_xlim())
	axF.set_xlabel('time since start (h)')
	axF.set_ylabel('calibration factor (mV/um/V)')
	axT.set_ylabel('temperature (°C)', color='tab:orange')
	axT.tick_params(axis='y', colors='tab:orange')
	axT.ticklabel_format(axis='y', useOffset=False)
	axF.grid(alpha=0.3)
	h1, l1 = axF.get_legend_handles_labels()
	h2, l2 = axT.get_legend_handles_labels()
	axF.legend(h1 + h2, l1 + l2, loc='lower center', bbox_to_anchor=(0.5, 1.0), ncol=4, fontsize=8.5, frameon=False)

	# strain against displacement, coloured by time
	m = res['ok']
	sc = axX.scatter(res['disp'][m], res['strain'][m] * 1e3, c=th[m], s=2, cmap='viridis')
	fig.colorbar(sc, ax=axX, pad=0.01, label='time since start (h)')
	axX.set_xlabel('displacement from the capacitance (um)')
	axX.set_ylabel('strain gauge readout (mV)')
	axX.ticklabel_format(axis='y', useOffset=False)
	axX.grid(alpha=0.3)

	up, dn = res['up'], res['down']
	rb, ra = res['rest_before'], res['rest_after']
	gaps = [p['gap_mean_um'] for p in st['per']]
	gap_text = f",  gap {gaps[0]:.2f} -> {gaps[-1]:.2f} um over the cycles" if gaps else ""
	T_text = (f"  vs T setup {st['T_coef']:+.2f} ± {st['T_coef_err']:.2f} %/K (T setup {st['T_min']:.2f} .. {st['T_max']:.2f} °C)"
			  if np.isfinite(st['T_min']) else "  (no temperatures)")
	text = (
		f"calibration factor = {res['factor']:.5f} mV/um/V  (mean of the up and down ramp means;"
		f" strain gauge supplied {info['supply']:g} V)\n"
		f"over {s['n']} complete cycles: {s['mean']:.5f} ± {s['std']:.5f} (std) ± {st['sem']:.5f} (sem),"
		f" {s['min']:.5f} .. {s['max']:.5f}\n"
		f"stability: magnitude trend {st['trend']:+.3f} ± {st['trend_err']:.3f} %/h over {st['span_h']:.1f} h;{T_text}\n"
		f"up ramps {up['mean']:.5f} ± {up['std']:.5f}, down {dn['mean']:.5f} ± {dn['std']:.5f};"
		f"  stroke {res['stroke']:.3f} um about a gap of {res['ref']:.3f} um{gap_text}\n"
		f"curve {info['curve']} ({info['model']}): dC/dd = {res['slope_ref'] * 1e3:.4f} fF/um at {res['ref']:.2f} um;"
		f"  rests ({info['rest']:g} s): gap drift {rb['sep_rate'] * 6e4:+.2f} / {ra['sep_rate'] * 6e4:+.2f} nm/min\n"
		f"drive: {len(run['cycles'])} of {info['cycles']} cycles of ±{info['I'] * 1e9:g} nA, {info['phase']:g} s per ramp;"
		f" piezo setpoint (C = {info['cap'] * 1e6:g} uF) max {res['V_max_est']:.1f} V, end {res['V_end_est']:+.2f} V;"
		f" compliance {info['compliance']:g} V\n"
		f"readings every {info['interval']:g} s: {len(run['rows'])} ({run['n_skipped']} ticks skipped, {run['n_failed']} failed,"
		f" {res['n_outside']} outside the curve, {res['n_msg']} with a bridge message);"
		f"  bridge AVERAGE {info['average']}, {info['bridge_V']:g} V;  2182A {info['nplc']:g} PLC"
	)
	axX.text(0.0, -0.12, text, transform=axX.transAxes, va='top', ha='left', family='monospace',
			 fontsize=8.5, bbox=dict(boxstyle='round', facecolor='white'))
	title = f"Small piezo strain gauge vs capacitance bridge, stability  {name}"
	if run['interrupted']:
		title += "  (STOPPED EARLY)"
	axD.set_title(title, pad=24)
	fig.savefig(path, dpi=150, bbox_inches='tight')
	plt.close(fig)


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--hours', type=float, default=HOURS, help='planned run time (h): the rests + as many whole cycles as fit')
	ap.add_argument('--current', type=float, default=scc.DRIVE_I, help='ramp current (A)')
	ap.add_argument('--phase', type=float, default=scc.PHASE_S, help='s per ramp direction')
	ap.add_argument('--rest', type=float, default=REST_S, help='s of readings at 0 A before and after the cycles')
	ap.add_argument('--interval', type=float, default=scc.INTERVAL_S, help='s between readings')
	ap.add_argument('--cap', type=float, default=scc.PIEZO_CAPACITANCE_F, help='piezo capacitance (F)')
	ap.add_argument('--compliance', type=float, default=None,
					help=f'6220 voltage compliance (V); default {scc.COMPLIANCE_MARGIN:g} x the peak, rounded up')
	ap.add_argument('--nplc', type=float, default=scc.NVM_NPLC, help='2182A integration time (PLC)')
	ap.add_argument('--average', type=int, default=scc.BRIDGE_AVERAGE, help='bridge AVERAGE exponent')
	ap.add_argument('--bridge-voltage', type=float, default=None,
					help='bridge highest test voltage (V rms); default: as set on the bridge')
	ap.add_argument('--supply', type=float, default=scc.SUPPLY_V,
					help='strain gauge excitation (V) set on the supply; recorded and used for the factor, not set')
	ap.add_argument('--curve', default=None, help='capacitance curve (*_capcurve_fit.json); default: the newest in data/')
	ap.add_argument('--model', choices=list(cvs.MODELS), default=None,
					help='curve model; default: the one chosen in cap_vs_separation.py')
	ap.add_argument('--no-yocto', action='store_true', help='do not open the Yoctopuces (T, H, P are NaN)')
	ap.add_argument('--check-only', action='store_true',
					help='only check the bridge and take one test reading: nothing driven, no files')
	args = ap.parse_args()
	args.cycles = int((args.hours * 3600 - 2 * args.rest) // (2 * args.phase))
	compliance = scc.drive_compliance(args)
	v_peak = args.current * args.phase / args.cap
	total = 2 * args.rest + args.cycles * 2 * args.phase

	os.makedirs(DATA_DIR, exist_ok=True)
	stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
	name = f"{stamp}_capcalib_{args.hours:g}h"
	base = os.path.join(DATA_DIR, name)
	readings_csv = f"{base}_readings.csv"
	if not args.check_only:
		log = open(f"{base}_log.txt", 'w', encoding='utf-8')
		sys.stdout, sys.stderr = Tee(sys.stdout, log), Tee(sys.stderr, log)
		print(f"[run] {name}  (log: {base}_log.txt)")

	curve_file, curve, to_sep = scc.open_curve(args)

	from mossbauer_control.instruments import K6220, keithley, AH2550A, Yoctopuce

	if not args.check_only:
		print("NOTE: open-loop capacitor drive -- piezo must start discharged (~0 V)")
		print(f"NOTE: strain gauge is supplied {args.supply:g} V (set by hand on the supply)")
		print(f"[drive] {args.rest:g} s at 0 A, then {args.cycles} cycles of +{args.current * 1e9:g} nA for {args.phase:g} s,"
			  f" -{args.current * 1e9:g} nA for {args.phase:g} s back to back, then {args.rest:g} s at 0 A"
			  f" ({total / 3600:.2f} h in all)")
		print(f"[drive] C = {args.cap * 1e6:g} uF: 0 -> ~{v_peak:.1f} V and back each cycle; compliance {compliance:g} V")

	src = nvm = bridge = None
	run = None
	driving = False
	try:
		nvm = keithley(gpib_address=scc.NVM_GPIB)
		bridge = AH2550A(gpib_address=scc.BRIDGE_GPIB)
		scc.setup_nvm(nvm, args.nplc)
		bridge_V, loss_units = scc.setup_bridge(bridge, args)
		check_bridge(bridge, to_sep, args.average)
		yoctos = {} if args.no_yocto else open_yoctos(Yoctopuce)
		during = env_reader(yoctos)
		dt, test = scc.test_reading(nvm, bridge, to_sep, curve, args, bridge_V, during)
		print(f"[test] T setup {test['T_setup_C']:.3f} C, T room {test['T_room_C']:.3f} C"
			  + ("" if yoctos else "  (Yoctopuces not read)"))
		if args.check_only:
			print("[check] done -- nothing was driven, no files written")
			return

		bridge.instrument.timeout = int(1000 * max(BRIDGE_TIMEOUT_S, 3 * dt))
		guard = 1.5 * dt + scc.STEP_GUARD_S
		src = K6220(gpib_address=scc.K6220_GPIB)
		src_range = scc.setup_source(src, args, compliance)

		with open(readings_csv, 'w', newline='') as fh:
			w = csv.writer(fh)
			w.writerow(COLUMNS)
			driving = True
			run = scc.run_cycles(src, scc.make_reader(nvm, bridge, to_sep, during), args, guard, w, fh, COLUMNS,
								 on_step=cycle_reporter(args))

		src.set_current(0)
		errs = src.get_errors()
		if errs:
			print(f"  [WARN] 6220 errors during the run: {errs}")

	finally:
		if src is not None:
			src.set_current(0)
			src.output_off()
			print("[drive] 6220 at 0 A, output off")
			src.close()
		if driving and run is None:
			print("[WARN] the run stopped on an error -- the piezo may be left charged; discharge it before the next run")
		for inst in (nvm, bridge):
			if inst is not None:
				inst.close()

	print(f"[saved] {readings_csv}")
	if not run['rows']:
		return

	res = scc.analyse(run, curve, args)
	st = stability(run, args)
	T_setup = np.array([r['T_setup_C'] for r in run['rows']])
	for r, m in zip(res['ramps'], res['masks']):
		r['T_setup_mean_C'] = splc.stats(T_setup[m])['mean']

	s = st['factor']
	print(f"[readout] {len(run['rows'])} readings, {run['n_skipped']} ticks skipped, {run['n_failed']} failed,"
		  f" {res['n_outside']} outside the curve, {res['n_msg']} with a bridge message")
	print(f"[result] CALIBRATION FACTOR = {res['factor']:.5f} mV/um/V  (strain gauge supplied {args.supply:g} V;"
		  f" displacement > 0 = gap opens)")
	print(f"[result] over {s['n']} complete cycles: {s['mean']:.5f} +/- {s['std']:.5f} (std) +/- {st['sem']:.5f} (sem),"
		  f" range {s['min']:.5f} .. {s['max']:.5f} mV/um/V")
	print(f"[result] magnitude trend {st['trend']:+.3f} +/- {st['trend_err']:.3f} %/h over {st['span_h']:.2f} h;"
		  f" vs T setup {st['T_coef']:+.2f} +/- {st['T_coef_err']:.2f} %/K (T setup {st['T_min']:.2f} .. {st['T_max']:.2f} C)")
	print(f"[result] piezo setpoint max {res['V_max_est']:.2f} V, end {res['V_end_est']:+.3f} V"
		  f" -- discharge the piezo before the next run")

	info = dict(I=args.current, phase=args.phase, cap=args.cap, compliance=compliance, interval=args.interval,
				nplc=args.nplc, supply=args.supply, rest=args.rest, average=args.average, bridge_V=bridge_V,
				curve=os.path.basename(curve_file), model=curve['model'], cycles=args.cycles)
	png = f"{base}_plot.png"
	save_png(png, run, res, st, info, name)

	for path, table in ((f"{base}_ramps.csv", res['ramps']), (f"{base}_cycles.csv", st['per'])):
		if table:
			with open(path, 'w', newline='') as fh:
				w = csv.DictWriter(fh, fieldnames=['stamp'] + list(table[0]))
				w.writeheader()
				for p in table:
					w.writerow(dict(stamp=stamp, **p))
			print(f"[saved] {path}")

	summary = dict(
		stamp=stamp, name=name, start_utc=run['start_utc'].isoformat(), interrupted=int(run['interrupted']),
		hours_set=args.hours, cycles_set=args.cycles, cycles_complete=s['n'],
		curve=os.path.basename(curve_file), curve_model=curve['model'],
		ref_separation_um=res['ref'], dCdd_ref_pF_per_um=res['slope_ref'], stroke_um=res['stroke'],
		strain_gauge_supply_V=args.supply, factor_mV_per_um_per_V=res['factor'],
		cycle_factor_mean=s['mean'], cycle_factor_std=s['std'], cycle_factor_sem=st['sem'],
		cycle_factor_min=s['min'], cycle_factor_max=s['max'], span_h=st['span_h'],
		trend_pct_per_h=st['trend'], trend_err_pct_per_h=st['trend_err'],
		T_coef_pct_per_K=st['T_coef'], T_coef_err_pct_per_K=st['T_coef_err'],
		T_setup_min_C=st['T_min'], T_setup_max_C=st['T_max'],
	)
	for key in ('up', 'down'):
		for stat in ('mean', 'std', 'n'):
			summary[f"factor_{key}_{stat}"] = res[key][stat]
	for key in ('rest_before', 'rest_after'):
		summary[f"{key}_sep_drift_um_per_s"] = res[key]['sep_rate']
		summary[f"{key}_strain_drift_V_per_s"] = res[key]['strain_rate']
	summary.update(
		drive_I_A=args.current, phase_s=args.phase, rest_s=args.rest, cap_F=args.cap, V_max_est_V=res['V_max_est'],
		V_end_est_V=res['V_end_est'], compliance_V=compliance, source_range_A=src_range, interval_s=args.interval,
		nplc=args.nplc, bridge_average=args.average, bridge_voltage_V=bridge_V, bridge_loss_units=loss_units,
		yoctos_read=' '.join(yoctos), n_readings=len(run['rows']), n_skipped_ticks=run['n_skipped'],
		n_failed_readings=run['n_failed'], n_outside_curve=res['n_outside'], n_bridge_msg=res['n_msg'],
	)
	summary_csv = f"{base}_summary.csv"
	with open(summary_csv, 'w', newline='') as fh:
		w = csv.DictWriter(fh, fieldnames=list(summary))
		w.writeheader()
		w.writerow(summary)
	print(f"[saved] {png}")
	print(f"[saved] {summary_csv}")


if __name__ == '__main__':
	main()
