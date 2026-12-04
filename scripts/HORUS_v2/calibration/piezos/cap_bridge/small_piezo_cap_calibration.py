"""
Small piezo strain gauge calibration against the capacitance bridge (HORUS v2).

Drives the small piezo with +-DRIVE_I (100 nA) ramps and reads, every INTERVAL_S, the
ball-plane capacitance on the AH2550A and the strain gauge on the 2182A. The capacitance is
turned into the ball-plane separation with the curve from cap_vs_separation.py, so each ramp
gives the strain gauge readout against the piezo displacement; that slope over the strain
gauge excitation is the calibration factor (mV/um/V).

Drive (6220 charging the piezo as a capacitor, C = PIEZO_CAPACITANCE_F), as in
small_piezo_long_calibration.py: REST_S at 0 A, then N_CYCLES cycles of +I for PHASE_S and -I
for the measured up time, back to back, then 0 A and REST_S at 0 A. With 100 nA and 300 s the
piezo goes 0 -> ~50 V -> 0 each cycle (~0.17 V/s). The 6220 compliance is COMPLIANCE_MARGIN x
the peak, rounded up (a safety cap that is never reached); the range is fixed (200 nA).

--quick (QUICK_SETTINGS): a ~3 min check of the whole chain before a full run -- 30 s at 0 A,
one cycle of 60 s ramps (0 -> ~10 V -> 0), 30 s at 0 A; files are tagged _quick. Options given
explicitly still override it.

Readout per tick: the bridge measurement is started, the 2182A is read while it runs, then the
bridge reading is collected, so both cover the same ~5 s (bridge AVERAGE 7). Each keeps its own
time stamp; for the fits the strain is interpolated to the capacitance times. Before the drive,
a test reading checks that the separation is inside the calibrated range.
The bridge prints only the digits it finds significant: on the ~1.2 pF ball-plane gap, AVERAGE
4-6 (1.8-3.3 s) gave 0.1 fF - 10 aF steps (~0.25 um - 25 nm), AVERAGE 7 (5 s) 0.1 aF with
~1.6 aF between readings (~4 nm), hence BRIDGE_AVERAGE = 7.

Analysis:
  separation    curve^-1(C); NaN outside the calibrated separations +- cvs.EXTRAP_UM (those
                readings are left out of the fits)
  displacement  separation - its mean over the rest before the cycles (> 0: the gap opens)
  per ramp      strain (mV) against displacement (um), straight-line fit: slope k (mV/um)
  factor        k / supply (mV/um/V): the mean of the up-ramp and the down-ramp means. A linear
                drift of the gap (e.g. thermal) adds to the up and down slopes with opposite
                signs and cancels in it; the rests give the drift rates of gap and strain.

Caveats:
  - Open loop: the piezo must start discharged (~0 V). It ends near 0 V (the 6220 +I/-I
    mismatch, see small_piezo_long_calibration.py), or charged if the run stops early --
    discharge it before the next run.
  - V_piezo_est is the delivered charge / C (setpoint), not a measurement.
  - The bridge sees the ball relative to the plane, so any motion of the plane or the mount
    counts as displacement.

NOTE: the strain gauge readout scales with its excitation; --supply (default SUPPLY_V = 4 V) is
recorded and used for the factor, not set -- pass the value set by hand on the supply.

Instruments: Keithley 6220 (GPIB 12) -> piezo, Keithley 2182A (GPIB 6, ch 1) <- strain gauge,
AH2550A (GPIB 28) <- ball-plane capacitance. The 6220 is set to 0 A and switched off at the end.

Outputs (data/): <stamp>_capcalib_readings.csv  one row per reading, written as it goes
                                                (cycle 0 = rest before, N_CYCLES + 1 = rest after)
                 <stamp>_capcalib_ramps.csv     one row per ramp: slopes and factor
                 <stamp>_capcalib_summary.csv   settings + results
                 <stamp>_capcalib_plot.png      displacement and strain against time; strain against displacement

Do NOT run while mossbauer_sc_general_v3.py is running (same 2182A).
"""
import os
import sys
import csv
import math
import time
import argparse
from datetime import datetime, timezone

import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))		# piezos/: the small piezo scripts
import small_piezo_calibration as spc
import small_piezo_long_calibration as splc
import cap_vs_separation as cvs

DRIVE_I = 100e-9				# A, ramp current
PHASE_S = 300					# s per ramp direction
N_CYCLES = 3					# up + down cycles, back to back
REST_S = 300					# s of readings at 0 A before and after the cycles
INTERVAL_S = 5.5				# s between readings (a bridge reading at AVERAGE 7 takes ~5 s)
SUPPLY_V = 4					# V, strain gauge excitation (set by hand on the supply)
PIEZO_CAPACITANCE_F = spc.PIEZO_CAPACITANCE_F
COMPLIANCE_MARGIN = splc.COMPLIANCE_MARGIN
COMPLIANCE_MAX_V = splc.COMPLIANCE_MAX_V

K6220_GPIB = spc.K6220_GPIB
NVM_GPIB = spc.NVM_GPIB
NVM_NPLC = splc.NVM_NPLC
BRIDGE_GPIB = 28
BRIDGE_AVERAGE = 7				# bridge AVERAGE exponent (see the docstring)
STEP_GUARD_S = 0.2				# s: a drive step due within 1.5 x the longest reading + this goes first
MAX_READ_ERRORS = 5				# failed readings in a row that stop the run (see make_reader)
PRINT_EVERY = 30				# readings between progress lines

# --quick: a short check run (~3 min) of the whole chain before a full run
QUICK_SETTINGS = dict(cycles=1, phase=60, rest=30)

DATA_DIR = cvs.DATA_DIR

COLUMNS = ['t_cap_s', 't_strain_s', 'cycle', 'I_set_A', 'V_piezo_est_V', 'C_pF', 'loss', 'V_test_V',
		   'separation_um', 'V_strain_V', 'bridge_msg']
TEXT_COLUMNS = ('cycle', 'bridge_msg')


class ReadFailed(Exception):
	pass


def read_tick(nvm, bridge, to_sep, t0, during=None):
	# start the bridge measurement, read the 2182A (and during(), a dict of extra columns, if given)
	# while it runs, then collect the bridge reading
	a = time.perf_counter()
	bridge.trigger()
	b = time.perf_counter()
	v = nvm.read()
	c = time.perf_counter()
	extra = during() if during is not None else {}
	r = bridge.fetch()
	e = time.perf_counter()
	row = dict(t_cap_s=0.5 * (a + e) - t0, t_strain_s=0.5 * (b + c) - t0, C_pF=r['C'], loss=r['L'], V_test_V=r['V'],
			   separation_um=float(to_sep(r['C'])), V_strain_V=v, bridge_msg=r['message'], **extra)
	return row, e - a, r


def make_reader(nvm, bridge, to_sep, during=None):
	# read(t0) -> (row, s taken) of one tick, or None if it failed: the failure is reported and both
	# instruments are cleared; MAX_READ_ERRORS in a row raise ReadFailed, which stops the run like Ctrl-C
	fails = 0

	def read(t0):
		nonlocal fails
		try:
			row, dt, _ = read_tick(nvm, bridge, to_sep, t0, during)
		except Exception as e:
			fails += 1
			print(f"  [WARN] t = {time.perf_counter() - t0:.1f} s: reading failed ({e!r}) -- {fails} in a row")
			if fails >= MAX_READ_ERRORS:
				raise ReadFailed(f"{fails} readings in a row failed, the last with {e!r}") from e
			for inst in (bridge, nvm):
				try:
					inst.instrument.clear()
				except Exception:
					pass
			return None
		fails = 0
		return row, dt
	return read


def run_cycles(src, read, args, guard, writer, fh, columns=COLUMNS, on_step=None):
	# args.rest at 0 A, args.cycles cycles back to back, args.rest at 0 A; read(t0) (see make_reader) every
	# args.interval s throughout, one CSV row of columns each. Ctrl-C or ReadFailed ends it early;
	# on_step(cycles, rows), if given, is called after every drive step
	rows, events = [], []
	cycles = []			# per cycle: measured up / flip / end (of the down ramp) times (s since t0)
	n_skipped = n_failed = 0
	interrupted = False
	warned_out = False
	k = 0
	start_utc = None

	def next_event():
		# (time, current) of the next drive step: the down ramp lasts as long as the measured up
		# ramp, then the next cycle (0 A after the last)
		if not cycles:
			return args.rest, args.current
		c = cycles[-1]
		last = len(cycles) >= args.cycles
		if c['flip'] is None:
			return c['up'] + args.phase, -args.current
		if c['end'] is None:
			return c['flip'] + (c['flip'] - c['up']), 0.0 if last else args.current
		return math.inf, None

	try:
		t0 = time.perf_counter()			# the 6220 is already at 0 A
		start_utc = datetime.now(timezone.utc)
		events.append((0.0, 0.0))
		total = 2 * args.rest + args.cycles * 2 * args.phase
		print(f"[drive] 0 A from t = 0 s  ({start_utc.isoformat()}); cycles from t = {args.rest:g} s,"
			  f" end at t ~ {total:g} s")
		while True:
			t_event, I = next_event()
			t_tick = k * args.interval
			if t_event == math.inf and t_tick >= cycles[-1]['end'] + args.rest:
				break

			if t_event <= t_tick + guard:
				# drive step first, so a reading never delays it
				splc.wait_until(t0 + t_event, None)
				src.set_current(I)
				t = time.perf_counter() - t0
				events.append((t, I))
				if cycles and cycles[-1]['flip'] is not None and cycles[-1]['end'] is None:
					cycles[-1]['end'] = t			# 0 A after the last, or +I of the next cycle
				if I > 0:
					cycles.append(dict(up=t, flip=None, end=None))
				elif I < 0:
					cycles[-1]['flip'] = t
				print(f"[drive] {splc.segment_name(len(cycles), args.cycles)}: {I * 1e9:+g} nA at t = {t:.2f} s,"
					  f" piezo ~{float(splc.piezo_voltage(t, events, args.cap)):.2f} V")
				if on_step is not None:
					on_step(cycles, rows)
				continue

			splc.wait_until(t0 + t_tick, None)
			got = read(t0)
			if got is None:
				n_failed += 1
			else:
				row, dt = got
				guard = max(guard, 1.5 * dt + STEP_GUARD_S)
				done = len(cycles) == args.cycles and cycles[-1]['end'] is not None
				row.update(cycle=len(cycles) + done, I_set_A=events[-1][1],
						   V_piezo_est_V=float(splc.piezo_voltage(row['t_cap_s'], events, args.cap)))
				rows.append(row)
				writer.writerow([str(row[c]) if c in TEXT_COLUMNS else f"{row[c]:.9e}" for c in columns])
				fh.flush()
				if not math.isfinite(row['separation_um']) and not warned_out:
					warned_out = True
					print(f"  [WARN] t = {row['t_cap_s']:.1f} s: C = {row['C_pF']:.7f} pF is outside the curve --"
						  f" such readings are left out of the fits")
				if len(rows) % PRINT_EVERY == 1:
					print(f"[{row['t_cap_s']:7.1f} s, {splc.segment_name(row['cycle'], args.cycles)}]"
						  f" I {row['I_set_A'] * 1e9:+.0f} nA, piezo ~{row['V_piezo_est_V']:5.2f} V,"
						  f" C {row['C_pF']:.7f} pF, gap {row['separation_um']:.3f} um, strain {row['V_strain_V'] * 1e3:.5f} mV"
						  + (f"  ({row['bridge_msg']})" if row['bridge_msg'] else ""))

			k_next = max(k + 1, math.ceil((time.perf_counter() - t0) / args.interval))
			n_skipped += k_next - k - 1
			k = k_next
	except (KeyboardInterrupt, ReadFailed) as e:
		interrupted = True
		if isinstance(e, ReadFailed):
			print(f"\n[ERROR] {e} -- stopping the run")
		if cycles:
			print("\n[WARN] stopped early -- the piezo is left charged; discharge it before the next run")
		else:
			print("\n[WARN] stopped during the rest before the cycles -- the piezo was not driven")
	return dict(rows=rows, events=events, cycles=cycles, n_skipped=n_skipped, n_failed=n_failed,
				interrupted=interrupted, start_utc=start_utc)


def fit_line(x, y):
	# slope and rms residual of a straight-line fit
	p = np.polyfit(x, y, 1)
	return p[0], float(np.sqrt(np.mean((y - np.polyval(p, x)) ** 2)))


def analyse(run, curve, args):
	col = {c: np.array([r[c] for r in run['rows']], dtype=float) for c in COLUMNS if c != 'bridge_msg'}
	t, sep, Vp = col['t_cap_s'], col['separation_um'], col['V_piezo_est_V']
	strain = np.interp(t, col['t_strain_s'], col['V_strain_V'])		# strain at the capacitance times
	ok = np.isfinite(sep)
	nan = float('nan')
	before = ok & (col['cycle'] == 0)
	ref = sep[before].mean() if before.any() else sep[ok][0] if ok.any() else nan
	disp = sep - ref

	def drift(m):
		# straight-line fits against time at 0 A: gap (um/s) and strain (V/s)
		m = m & ok
		if m.sum() < 3:
			return dict(sep_rate=nan, strain_rate=nan, n=int(m.sum()))
		return dict(sep_rate=np.polyfit(t[m], sep[m], 1)[0], strain_rate=np.polyfit(t[m], strain[m], 1)[0],
					n=int(m.sum()))

	ramps, masks = [], []
	for i, c in enumerate(run['cycles'], start=1):
		for direction, ta, tb in (('up', c['up'], c['flip']), ('down', c['flip'], c['end'])):
			if ta is None:
				continue
			m = ok & (t >= ta) & (t < (tb if tb is not None else math.inf))
			if m.sum() < 3:
				continue
			k, resid = fit_line(disp[m], strain[m] * 1e3)
			ramps.append(dict(
				cycle=i, direction=direction, t_start_s=ta, t_end_s=tb if tb is not None else t[m][-1],
				n=int(m.sum()), n_outside_curve=int(((t >= ta) & (t < (tb if tb is not None else math.inf)) & ~ok).sum()),
				V_piezo_start_V=Vp[m][0], V_piezo_end_V=Vp[m][-1],
				disp_start_um=disp[m][0], disp_end_um=disp[m][-1],
				disp_vs_piezo_um_per_V=np.polyfit(Vp[m], disp[m], 1)[0],
				strain_vs_piezo_V_per_V=np.polyfit(Vp[m], strain[m], 1)[0],
				strain_vs_disp_mV_per_um=k, strain_resid_uV=resid * 1e3,
				factor_mV_per_um_per_V=k / args.supply,
			))
			masks.append(m)

	def by_dir(key, direction):
		return splc.stats([r[key] for r in ramps if r['direction'] == direction])

	up, down = by_dir('factor_mV_per_um_per_V', 'up'), by_dir('factor_mV_per_um_per_V', 'down')
	means = [s['mean'] for s in (up, down) if np.isfinite(s['mean'])]
	in_ramps = np.any(masks, axis=0) if masks else np.zeros_like(ok)
	return dict(
		col=col, t=t, disp=disp, strain=strain, ok=ok, ref=ref, ramps=ramps, masks=masks,
		slope_ref=float(cvs.slope(curve, ref)) if np.isfinite(ref) else nan,
		factor=float(np.mean(means)) if means else nan, up=up, down=down,
		factor_all=splc.stats([r['factor_mV_per_um_per_V'] for r in ramps]),
		disp_vs_piezo_up=by_dir('disp_vs_piezo_um_per_V', 'up'), disp_vs_piezo_down=by_dir('disp_vs_piezo_um_per_V', 'down'),
		strain_vs_piezo_up=by_dir('strain_vs_piezo_V_per_V', 'up'), strain_vs_piezo_down=by_dir('strain_vs_piezo_V_per_V', 'down'),
		stroke=float(disp[in_ramps].max() - disp[in_ramps].min()) if in_ramps.any() else nan,
		rest_before=drift(col['cycle'] == 0), rest_after=drift(col['cycle'] > args.cycles),
		n_outside=int((~ok).sum()), n_msg=sum(1 for r in run['rows'] if r['bridge_msg']),
		V_max_est=float(Vp.max()),
		V_end_est=float(splc.piezo_voltage(max(t[-1], run['events'][-1][0]), run['events'], args.cap)),
	)


def save_png(path, run, res, info, name):
	fig, (axD, axX) = plt.subplots(2, 1, figsize=(12, 11.5), gridspec_kw=dict(height_ratios=[1, 1.15]))
	axS = axD.twinx()
	col, t = res['col'], res['t']
	for n, c in enumerate(run['cycles']):
		up_end = c['flip'] if c['flip'] is not None else t[-1]		# stopped during the up ramp
		axD.axvspan(c['up'] / 60, up_end / 60, color='0.92', zorder=0, label=f"+{info['I'] * 1e9:g} nA" if n == 0 else None)
	axD.plot(t / 60, res['disp'], '.', color='tab:green', ms=2.5, label='displacement (bridge; > 0: gap opens)')
	axS.plot(col['t_strain_s'] / 60, col['V_strain_V'] * 1e3, '.', color='tab:purple', ms=2.5, label='strain gauge (2182A)')
	axD.set_xlabel('time since start (min)')
	axD.set_ylabel('displacement (um)', color='tab:green')
	axS.set_ylabel('strain gauge readout (mV)', color='tab:purple')
	axD.tick_params(axis='y', colors='tab:green')
	axS.tick_params(axis='y', colors='tab:purple')
	for ax in (axD, axS):
		ax.ticklabel_format(axis='y', useOffset=False)
	axD.grid(alpha=0.3)
	h1, l1 = axD.get_legend_handles_labels()
	h2, l2 = axS.get_legend_handles_labels()
	axD.legend(h1 + h2, l1 + l2, loc='lower center', bbox_to_anchor=(0.5, 1.0), ncol=3, fontsize=8.5, frameon=False)

	seen = set()
	for r, m in zip(res['ramps'], res['masks']):
		color = 'tab:red' if r['direction'] == 'up' else 'tab:blue'
		x, y = res['disp'][m], res['strain'][m] * 1e3
		label = None
		if r['direction'] not in seen:
			seen.add(r['direction'])
			label = f"{r['direction']} ramps (+ line fit each)"
		axX.plot(x, y, '.', color=color, ms=2.5, alpha=0.6, label=label)
		xx = np.array([x.min(), x.max()])
		axX.plot(xx, np.polyval(np.polyfit(x, y, 1), xx), '-', color=color, lw=0.9)
	axX.set_xlabel('displacement from the capacitance (um)')
	axX.set_ylabel('strain gauge readout (mV)')
	axX.ticklabel_format(axis='y', useOffset=False)
	axX.grid(alpha=0.3)
	axX.legend(fontsize=8.5)

	up, dn = res['up'], res['down']
	rb, ra = res['rest_before'], res['rest_after']
	dvu, dvd = res['disp_vs_piezo_up'], res['disp_vs_piezo_down']
	text = (
		f"calibration factor = {res['factor']:.5f} mV/um/V  (mean of up {up['mean']:.5f} ± {up['std']:.5f}"
		f" and down {dn['mean']:.5f} ± {dn['std']:.5f};  mean ± std over {up['n']} + {dn['n']} ramps)\n"
		f"  = strain gauge readout vs displacement / {info['supply']:g} V strain gauge supply\n"
		f"stroke {res['stroke']:.3f} um about a gap of {res['ref']:.3f} um;"
		f"  displacement vs piezo voltage: up {dvu['mean'] * 1e3:.3f}, down {dvd['mean'] * 1e3:.3f} nm/V\n"
		f"curve {info['curve']} ({info['model']}): dC/dd = {res['slope_ref'] * 1e3:.4f} fF/um at {res['ref']:.2f} um\n"
		f"rests at 0 A ({info['rest']:g} s): gap drift before {rb['sep_rate'] * 6e4:+.2f}, after {ra['sep_rate'] * 6e4:+.2f} nm/min;"
		f"  strain drift before {rb['strain_rate'] * 6e7:+.3f}, after {ra['strain_rate'] * 6e7:+.3f} uV/min\n"
		f"drive: {len(run['cycles'])} cycle{'s' if len(run['cycles']) != 1 else ''} of ±{info['I'] * 1e9:g} nA, {info['phase']:g} s per ramp;"
		f" piezo setpoint (C = {info['cap'] * 1e6:g} uF) max {res['V_max_est']:.1f} V, end {res['V_end_est']:+.2f} V;"
		f" compliance {info['compliance']:g} V\n"
		f"readings every {info['interval']:g} s: {len(run['rows'])} ({run['n_skipped']} ticks skipped, {run['n_failed']} failed,"
		f" {res['n_outside']} outside the curve, {res['n_msg']} with a bridge message);"
		f"  bridge AVERAGE {info['average']}, {info['bridge_V']:g} V;  2182A {info['nplc']:g} PLC"
	)
	axX.text(0.0, -0.12, text, transform=axX.transAxes, va='top', ha='left', family='monospace',
			 fontsize=8.5, bbox=dict(boxstyle='round', facecolor='white'))
	title = f"Small piezo strain gauge vs capacitance bridge  {name}"
	if run['interrupted']:
		title += "  (INTERRUPTED)"
	axD.set_title(title, pad=24)
	fig.savefig(path, dpi=150, bbox_inches='tight')
	plt.close(fig)


def drive_compliance(args):
	# 6220 compliance for the drive in args (COMPLIANCE_MARGIN x the peak, rounded up, unless --compliance);
	# raises on settings that cannot be run
	v_peak = args.current * args.phase / args.cap
	compliance = args.compliance if args.compliance is not None else math.ceil(round(COMPLIANCE_MARGIN * v_peak, 6))
	if args.cycles < 1:
		raise ValueError(f"--cycles {args.cycles} must be >= 1")
	if args.rest < 0:
		raise ValueError(f"--rest {args.rest:g} must be >= 0")
	if compliance < v_peak:
		raise ValueError(f"compliance {compliance:g} V is below the peak {v_peak:.1f} V: the top would"
						 f" clip and the down ramp would drive the piezo negative")
	if compliance > COMPLIANCE_MAX_V:
		raise ValueError(f"compliance {compliance:g} V exceeds the 6220 limit {COMPLIANCE_MAX_V} V")
	return compliance


def open_curve(args):
	# the capacitance curve (--curve, or the newest) and its inverse; raises if it cannot be inverted
	curve_file = args.curve or cvs.latest_curve_file()
	curve = cvs.load_curve(curve_file, args.model)
	to_sep = cvs.inverse(curve)
	lo, hi = curve['range_um']
	print(f"[curve] {os.path.basename(curve_file)}: {curve['model']}, measured {lo:g}-{hi:g} um (used"
		  f" {lo - cvs.EXTRAP_UM:g}-{hi + cvs.EXTRAP_UM:g} um), dC/dd at {curve['d_mid_um']:g} um ="
		  f" {curve['slope_mid_pF_per_um'] * 1e3:.4f} fF/um")
	return curve_file, curve, to_sep


def setup_nvm(nvm, nplc):
	nvm.set_voltage_mode()
	nvm.set_channel(1)
	nvm.read_rate(nplc)
	nvm.cont_operation(status='OFF')


def setup_bridge(bridge, args):
	# AVERAGE and test voltage from args -> (test voltage, loss units)
	bridge.set_average(args.average)
	if args.bridge_voltage is not None:
		bridge.set_voltage(args.bridge_voltage)
	return bridge.get_voltage(), bridge.get_units()


def test_reading(nvm, bridge, to_sep, curve, args, bridge_V, during=None):
	# one tick before the drive: the separation must be inside the curve -> (s per reading, row)
	test, dt, r = read_tick(nvm, bridge, to_sep, time.perf_counter(), during)
	print(f"[test] C = {test['C_pF']:.7f} pF -> gap {test['separation_um']:.3f} um,"
		  f" strain {test['V_strain_V'] * 1e3:.5f} mV  ({dt:.2f} s per reading; bridge AVERAGE {args.average},"
		  f" {bridge_V:g} V)")
	if r['message']:
		print(f"  [WARN] bridge message {r['message']!r} (OVEN was shown while the bridge warmed up)")
	if not math.isfinite(test['separation_um']):
		lo, hi = curve['range_um']
		raise RuntimeError(f"C = {test['C_pF']:.7f} pF is outside the curve ({lo - cvs.EXTRAP_UM:g}-"
						   f"{hi + cvs.EXTRAP_UM:g} um): set the gap inside it (or redo the curve) first")
	if dt > args.interval:
		print(f"  [WARN] a reading takes {dt:.2f} s > --interval {args.interval:g} s: ticks will be skipped")
	return dt, test


def setup_source(src, args, compliance):
	# 6220 at 0 A with the output on, compliance and a fixed range for args.current -> the range (A)
	src.reset()
	src.set_compliance(compliance)
	src.write("SOUR:CURR:RANG:AUTO OFF")
	src.write(f"SOUR:CURR:RANG {args.current:.6e}")
	src.set_current(0)
	src.output_on()
	spc.raise_on_errors(src, 'setup')
	src_range = float(src.query("SOUR:CURR:RANG?"))
	if args.current > src_range:
		raise RuntimeError(f"current {args.current:.3e} A exceeds the 6220 range {src_range:.3e} A")
	print(f"[drive] 6220 range {src_range * 1e9:g} nA")
	return src_range


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--current', type=float, default=DRIVE_I, help='ramp current (A)')
	ap.add_argument('--phase', type=float, default=PHASE_S, help='s per ramp direction')
	ap.add_argument('--cycles', type=int, default=N_CYCLES, help='up + down cycles, back to back')
	ap.add_argument('--rest', type=float, default=REST_S, help='s of readings at 0 A before and after the cycles')
	ap.add_argument('--interval', type=float, default=INTERVAL_S, help='s between readings')
	ap.add_argument('--cap', type=float, default=PIEZO_CAPACITANCE_F, help='piezo capacitance (F)')
	ap.add_argument('--compliance', type=float, default=None,
					help=f'6220 voltage compliance (V); default {COMPLIANCE_MARGIN:g} x the peak, rounded up')
	ap.add_argument('--nplc', type=float, default=NVM_NPLC, help='2182A integration time (PLC)')
	ap.add_argument('--average', type=int, default=BRIDGE_AVERAGE, help='bridge AVERAGE exponent (larger: slower, quieter)')
	ap.add_argument('--bridge-voltage', type=float, default=None,
					help='bridge highest test voltage (V rms); default: as set on the bridge')
	ap.add_argument('--supply', type=float, default=SUPPLY_V,
					help='strain gauge excitation (V) set on the supply; recorded and used for the factor, not set')
	ap.add_argument('--curve', default=None, help='capacitance curve (*_capcurve_fit.json); default: the newest in data/')
	ap.add_argument('--model', choices=list(cvs.MODELS), default=None,
					help='curve model; default: the one chosen in cap_vs_separation.py')
	ap.add_argument('--quick', action='store_true',
					help='short check run: ' + ', '.join(f'--{k} {v:g}' for k, v in QUICK_SETTINGS.items())
						 + ' (options given explicitly win)')
	args = ap.parse_args()
	if args.quick:
		ap.set_defaults(**QUICK_SETTINGS)		# re-parse, so options given explicitly still win
		args = ap.parse_args()

	compliance = drive_compliance(args)
	v_peak = args.current * args.phase / args.cap
	curve_file, curve, to_sep = open_curve(args)

	from mossbauer_control.instruments import K6220, keithley, AH2550A

	total = 2 * args.rest + args.cycles * 2 * args.phase
	print("NOTE: open-loop capacitor drive -- piezo must start discharged (~0 V)")
	print(f"NOTE: strain gauge is supplied {args.supply:g} V (set by hand on the supply)")
	if args.quick:
		print("[quick] short check run -- files tagged _quick")
	print(f"[drive] {args.rest:g} s at 0 A, then {args.cycles} cycle{'s' if args.cycles != 1 else ''} of"
		  f" +{args.current * 1e9:g} nA for {args.phase:g} s,"
		  f" -{args.current * 1e9:g} nA for {args.phase:g} s back to back, then {args.rest:g} s at 0 A"
		  f" ({total / 60:g} min in all)")
	print(f"[drive] C = {args.cap * 1e6:g} uF: 0 -> ~{v_peak:.1f} V and back each cycle, {v_peak / args.phase:.3f} V/s;"
		  f" compliance {compliance:g} V")

	os.makedirs(DATA_DIR, exist_ok=True)
	stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
	base = os.path.join(DATA_DIR, f"{stamp}_capcalib{'_quick' if args.quick else ''}")
	readings_csv = f"{base}_readings.csv"

	src = nvm = bridge = None
	run = None
	driving = False
	try:
		src = K6220(gpib_address=K6220_GPIB)
		nvm = keithley(gpib_address=NVM_GPIB)
		bridge = AH2550A(gpib_address=BRIDGE_GPIB)

		setup_nvm(nvm, args.nplc)
		bridge_V, loss_units = setup_bridge(bridge, args)
		dt, _ = test_reading(nvm, bridge, to_sep, curve, args, bridge_V)
		guard = 1.5 * dt + STEP_GUARD_S
		src_range = setup_source(src, args, compliance)

		with open(readings_csv, 'w', newline='') as fh:
			w = csv.writer(fh)
			w.writerow(COLUMNS)
			driving = True
			run = run_cycles(src, make_reader(nvm, bridge, to_sep), args, guard, w, fh)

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

	res = analyse(run, curve, args)
	print(f"[readout] {len(run['rows'])} readings, {run['n_skipped']} ticks skipped, {run['n_failed']} failed,"
		  f" {res['n_outside']} outside the curve, {res['n_msg']} with a bridge message")
	print(f"[result] reference gap (rest before) {res['ref']:.3f} um, dC/dd there {res['slope_ref'] * 1e3:.4f} fF/um,"
		  f" stroke {res['stroke']:.3f} um")
	for p in res['ramps']:
		print(f"[result] cycle {p['cycle']} {p['direction']:4s}: piezo {p['V_piezo_start_V']:5.1f} -> {p['V_piezo_end_V']:5.1f} V,"
			  f" displacement {p['disp_start_um']:+.3f} -> {p['disp_end_um']:+.3f} um,"
			  f" strain vs displacement {p['strain_vs_disp_mV_per_um']:.5f} mV/um (rms {p['strain_resid_uV']:.2f} uV)"
			  f" -> {p['factor_mV_per_um_per_V']:.5f} mV/um/V")
	up, dn = res['up'], res['down']
	print(f"[result] factor up {up['mean']:.5f} +/- {up['std']:.1e}, down {dn['mean']:.5f} +/- {dn['std']:.1e}"
		  f" mV/um/V (mean +/- std over {up['n']} + {dn['n']} ramps)")
	print(f"[result] CALIBRATION FACTOR = {res['factor']:.5f} mV/um/V  (strain gauge supplied {args.supply:g} V;"
		  f" displacement > 0 = gap opens)")
	for name in ('rest_before', 'rest_after'):
		s = res[name]
		print(f"[result] {name} (0 A): gap drift {s['sep_rate'] * 6e4:+.3f} nm/min,"
			  f" strain drift {s['strain_rate'] * 6e7:+.4f} uV/min ({s['n']} readings)")
	print(f"[result] piezo setpoint max {res['V_max_est']:.2f} V, end {res['V_end_est']:+.3f} V"
		  f" -- discharge the piezo before the next run")

	info = dict(I=args.current, phase=args.phase, cap=args.cap, compliance=compliance, interval=args.interval,
				nplc=args.nplc, supply=args.supply, rest=args.rest, average=args.average, bridge_V=bridge_V,
				curve=os.path.basename(curve_file), model=curve['model'])
	png = f"{base}_plot.png"
	save_png(png, run, res, info, os.path.basename(base))

	ramps_csv = f"{base}_ramps.csv"
	if res['ramps']:			# none if stopped during the rest before the cycles
		with open(ramps_csv, 'w', newline='') as fh:
			w = csv.DictWriter(fh, fieldnames=['stamp'] + list(res['ramps'][0]))
			w.writeheader()
			for p in res['ramps']:
				w.writerow(dict(stamp=stamp, **p))
		print(f"[saved] {ramps_csv}")

	summary = dict(
		stamp=stamp, start_utc=run['start_utc'].isoformat(), interrupted=int(run['interrupted']), quick=int(args.quick),
		curve=os.path.basename(curve_file), curve_model=curve['model'],
		ref_separation_um=res['ref'], dCdd_ref_pF_per_um=res['slope_ref'], stroke_um=res['stroke'],
		strain_gauge_supply_V=args.supply, factor_mV_per_um_per_V=res['factor'],
	)
	for key in ('up', 'down', 'factor_all'):
		for stat in ('mean', 'std', 'n'):
			summary[f"{key}_{stat}" if key == 'factor_all' else f"factor_{key}_{stat}"] = res[key][stat]
	for key in ('disp_vs_piezo_up', 'disp_vs_piezo_down', 'strain_vs_piezo_up', 'strain_vs_piezo_down'):
		summary[f"{key}_mean" + ('_um_per_V' if key.startswith('disp') else '_V_per_V')] = res[key]['mean']
	for name in ('rest_before', 'rest_after'):
		summary[f"{name}_sep_drift_um_per_s"] = res[name]['sep_rate']
		summary[f"{name}_strain_drift_V_per_s"] = res[name]['strain_rate']
		summary[f"{name}_n"] = res[name]['n']
	summary.update(
		drive_I_A=args.current, phase_s=args.phase, cycles_set=args.cycles, cycles_done=len(run['cycles']),
		rest_s=args.rest, cap_F=args.cap, V_max_est_V=res['V_max_est'], V_end_est_V=res['V_end_est'],
		compliance_V=compliance, source_range_A=src_range, interval_s=args.interval, nplc=args.nplc,
		bridge_average=args.average, bridge_voltage_V=bridge_V, bridge_loss_units=loss_units,
		n_readings=len(run['rows']), n_skipped_ticks=run['n_skipped'], n_failed_readings=run['n_failed'],
		n_outside_curve=res['n_outside'],
		n_bridge_msg=res['n_msg'],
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
