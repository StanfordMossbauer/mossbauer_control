"""
Small piezo test calibrations (HORUS v2) -- a scratch ground for trying calibration variants.

Current test: 2 Hz, 20 Vpp (-10 V .. +10 V) SQUARE wave on the small piezo; reports the
strain gauge step dV between the high and low halves of the wave.

Drive (6220 charging the piezo as a capacitor, C = 0.65 uF): one period of the list sweep is

	point  current  delay    piezo voltage
	1      +I       t_ramp   0 -> +V0      rising edge, 2nd half
	2      0        t_hold   +V0           high plateau
	3      -I       t_ramp   +V0 -> 0      falling edge
	4      -I       t_ramp   0 -> -V0
	5      0        t_hold   -V0           low plateau
	6      +I       t_ramp   -V0 -> 0      rising edge, 1st half
	7      0        1 ms     0             (the 6220 holds the last point after the sweep)

with I = C * V0 / ramp_dwell. The four ramp points have the same dwell, so the charge per
period is exactly zero even if the overhead estimate is off (that only scales the amplitude).
The overhead is measured by timing 0 A sweeps, as in small_piezo_calibration.py.

Edges are linear ramps of 2*t_ramp (-10 -> +10 V). The 6220 range sets the fastest edge:
I <= 200 uA needs t_ramp >= C*V0/200 uA = 32.5 ms (34.1 ms with RANGE_MARGIN). A higher range
allows faster edges, but its offset (spec 0.05% of range: 100 nA on 200 uA, 1 uA on 2 mA)
integrates into piezo drift, ~ offset * T / C per period (0.08 V vs 0.8 V worst case at 2 Hz).

Readout: 2182A readings (~65 ms each at 1 PLC with autozero) lying fully inside a plateau,
at least SETTLE_S after it starts, are classified high / low; readings touching an edge are
dropped. The drive model is shifted by the measured sweep start latency. dV comes from
  - a fit  v = c + d t + (dV/2) s,  s = +1 high / -1 low  (linear drift removed), and
  - per period: the average of the two neighbouring high plateaus minus the low plateau
    (also cancels linear drift), reported as mean +/- standard error.

Caveats (see small_piezo_calibration.py): open loop, the piezo must start discharged
(~0 V); compliance clips the drive if C is off; the drive trace is the commanded setpoint.
The 6220 offset also acts during the baseline and timing sweeps (output on at 0 A).

NOTE: the strain gauge readout scales with its excitation, so --supply (V) is required and
recorded with every run. The script does not set the supply -- pass the value set by hand.

Instruments: Keithley 6220 (GPIB 12) -> piezo, Keithley 2182A (GPIB 6, ch 1) <- strain gauge.
The 6220 output is set to 0 A and switched off at the end.

Outputs (data/): <stamp>_smallpiezotest_square2Hz_drive.png, ..._readings.csv, ..._summary.csv

Do NOT run while mossbauer_sc_general_v3.py is running (same 2182A).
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

import small_piezo_calibration as spc

DRIVE_F = 2						# Hz
DRIVE_VPP = 20					# V peak-to-peak (-10 .. +10 V)
PIEZO_CAPACITANCE_F = spc.PIEZO_CAPACITANCE_F
RAMP_S = 35e-3					# s per 10 V half-edge -> 70 ms edges; I = 186 uA (200 uA range)
N_PERIODS = 10					# drive periods
SETTLE_S = 20e-3				# s after a plateau starts before readings count
COMPLIANCE_V = spc.COMPLIANCE_V
RANGE_MARGIN = 1.05				# fixed 6220 range just above the ramp current
ZERO_HOLD_S = spc.ZERO_HOLD_S

K6220_GPIB = spc.K6220_GPIB
NVM_GPIB = spc.NVM_GPIB
NVM_NPLC = 1
BASELINE_S = 1.0

DATA_DIR = spc.DATA_DIR

RAMP_POINTS = [0, 2, 3, 5]		# list points that ramp the voltage
LEVELS = [0, 1, 1, 0, -1, -1, 0, 0]	# piezo voltage / V0 at the knots between list points
HIGH, LOW = (1, 2), (4, 5)		# knot indices bounding the plateaus


def square_lists(I, t_ramp, t_hold):
	currents = [I, 0.0, -I, -I, 0.0, I, 0.0]
	delays = [t_ramp, t_hold, t_ramp, t_ramp, t_hold, t_ramp, ZERO_HOLD_S]
	return np.array(currents), delays


def time_list(src, delays, compliance, rng, counts=(1, 5)):
	# duration of one period of the list (0 A) from sweeps of 1 and 5 periods, and the start latency.
	# With only 7 points/period, ~1 ms of timing jitter is ~0.1 ms/point of overhead error, which
	# scales the amplitude (ramp dwell ~30 ms) -- differencing over 4 periods divides it by 4.
	T = {}
	for count in counts:
		src.setup_list_sweep(np.zeros(len(delays)), delays, count=count, compliance=compliance, current_range=rng)
		src.arm_sweep()
		spc.raise_on_errors(src, 'timing sweep setup')
		t = time.perf_counter()
		src.start()
		src.wait_complete()
		T[count] = time.perf_counter() - t
	P = (T[counts[1]] - T[counts[0]]) / (counts[1] - counts[0])
	return P, T[counts[0]] - counts[0] * P


def calibrate_timing(src, f, t_ramp, compliance, rng):
	n = len(LEVELS) - 1
	t_hold0 = (1 / f - 4 * t_ramp - ZERO_HOLD_S) / 2
	if t_hold0 < 10e-3:
		raise ValueError(f"no plateau left: 4 x ramp {4 * t_ramp * 1e3:.0f} ms vs period {1e3 / f:.0f} ms")
	_, d0 = square_lists(0, t_ramp, t_hold0)
	P0, _ = time_list(src, d0, compliance, rng)
	if P0 < 0.5 / f:
		raise RuntimeError(f"timing sweep period {P0:.4f} s (< half of nominal): *OPC? did not wait"
						   f" for the sweep -> cannot calibrate the drive")
	oh = (P0 - sum(d0)) / n
	t_hold = (1 / f - 4 * t_ramp - ZERO_HOLD_S - n * oh) / 2
	_, d1 = square_lists(0, t_ramp, t_hold)
	P, latency = time_list(src, d1, compliance, rng)
	oh2 = (P - sum(d1)) / n
	print(f"[timing] hold {t_hold0 * 1e3:.2f} ms: period {P0:.4f} s, overhead {oh * 1e3:.3f} ms/point")
	print(f"[timing] hold {t_hold * 1e3:.2f} ms: period {P:.4f} s, overhead {oh2 * 1e3:.3f} ms/point,"
		  f" start latency {latency * 1e3:.1f} ms")
	return t_hold, oh2, P, latency


def knot_times(t_ramp, t_hold, oh):
	_, delays = square_lists(0, t_ramp, t_hold)
	return np.concatenate([[0], np.cumsum(np.array(delays) + oh)])


def commanded_voltage(t_model, v0, kt, P, periods):
	v = np.interp(np.mod(t_model, P), kt, v0 * np.array(LEVELS))
	v[(t_model < 0) | (t_model >= periods * P)] = 0.0
	return v


def acquire(nvm, duration):
	ta, tb, v = [], [], []
	t_end = time.perf_counter() + duration
	while time.perf_counter() < t_end:
		a = time.perf_counter()
		r = nvm.read()
		ta.append(a)
		tb.append(time.perf_counter())
		v.append(r)
	return np.array(ta), np.array(tb), np.array(v)


def classify(ta, tb, kt, P, periods, settle):
	# +1 / -1 for readings fully inside a high / low plateau (after settling), else 0; and the period
	p = np.floor(ta / P).astype(int)
	pa, pb = ta - p * P, tb - p * P
	level = np.zeros(len(ta), dtype=int)
	ok = (p >= 0) & (p < periods)
	for sign, (k0, k1) in ((1, HIGH), (-1, LOW)):
		level[ok & (pa >= kt[k0] + settle) & (pb <= kt[k1])] = sign
	return level, p


def analyse(t_mid, v, level, period, periods):
	m = level != 0
	X = np.column_stack([np.ones(m.sum()), t_mid[m], 0.5 * level[m]])
	coef, *_ = np.linalg.lstsq(X, v[m], rcond=None)
	resid = v[m] - X @ coef
	dof = max(m.sum() - 3, 1)
	cov = resid @ resid / dof * np.linalg.inv(X.T @ X)
	c0, drift, dV = coef

	H = {q: v[(level == 1) & (period == q)].mean() for q in range(periods) if np.any((level == 1) & (period == q))}
	L = {q: v[(level == -1) & (period == q)].mean() for q in range(periods) if np.any((level == -1) & (period == q))}
	per = []
	for q in sorted(L):
		if q in H and q + 1 in H:
			per.append(0.5 * (H[q] + H[q + 1]) - L[q])
		elif q in H:
			per.append(H[q] - L[q])
	per = np.array(per)
	std = per.std(ddof=1) if len(per) > 1 else float('nan')

	return dict(
		dV=dV, dV_err=math.sqrt(cov[2, 2]), offset=c0, drift_V_per_s=drift,
		resid_rms=math.sqrt(resid @ resid / dof),
		n_high=int((level == 1).sum()), n_low=int((level == -1).sum()),
		per=per, per_mean=per.mean() if len(per) else float('nan'),
		per_std=std, per_sem=std / math.sqrt(len(per)) if len(per) > 1 else float('nan'),
	)


def save_png(path, t_mid, v, level, res, info, stamp):
	P, kt, L = info['P'], info['kt'], info['latency']
	fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 8.5), gridspec_kw=dict(hspace=0.35))

	# time series
	ax1b = ax1.twinx()
	t_fine = np.linspace(t_mid.min(), t_mid.max(), 20000)
	ax1.plot(t_fine, commanded_voltage(t_fine - L, info['vpp'] / 2, kt, P, info['periods']),
			 color='tab:blue', lw=0.8, label='drive (commanded, 6220)')
	detr = v - res['offset']
	for lv, col, lab in ((1, 'tab:red', 'strain: high plateau'), (-1, 'tab:purple', 'strain: low plateau'),
						 (0, '0.6', 'strain: excluded')):
		m = level == lv
		ax1b.plot(t_mid[m], detr[m] * 1e3, '.', color=col, ms=4, label=lab)
	tf = np.linspace(0, info['periods'] * P, 2000)
	for sgn in (1, -1):
		ax1b.plot(tf, (res['drift_V_per_s'] * tf + sgn * res['dV'] / 2) * 1e3, color='k', lw=0.6, ls='--')
	ax1.set_xlabel('time since sweep start (s)')
	ax1.set_ylabel('drive voltage, commanded (V)', color='tab:blue')
	ax1b.set_ylabel('strain gauge − fit offset (mV)', color='tab:red')
	h1, l1 = ax1.get_legend_handles_labels()
	h2, l2 = ax1b.get_legend_handles_labels()
	ax1.legend(h1 + h2, l1 + l2, loc='lower center', bbox_to_anchor=(0.5, 1.0), ncol=4, fontsize=9, frameon=False)

	# folded onto one drive period (fit offset and drift removed)
	ax2b = ax2.twinx()
	m = (t_mid >= L) & (t_mid < L + info['periods'] * P)
	ph = np.mod(t_mid[m] - L, P) / P * 360
	dd = (v[m] - res['offset'] - res['drift_V_per_s'] * t_mid[m]) * 1e3
	for lv, col in ((1, 'tab:red'), (-1, 'tab:purple'), (0, '0.6')):
		k = level[m] == lv
		ax2b.plot(ph[k], dd[k], '.', color=col, ms=4)
	ax2b.hlines([res['dV'] / 2 * 1e3, -res['dV'] / 2 * 1e3], [kt[HIGH[0]] / P * 360, kt[LOW[0]] / P * 360],
				[kt[HIGH[1]] / P * 360, kt[LOW[1]] / P * 360], color='k', lw=1)
	phf = np.linspace(0, 360, 2001)
	ax2.plot(phf, commanded_voltage(phf / 360 * P, info['vpp'] / 2, kt, P, 1), color='tab:blue', lw=0.8)
	ax2.set_xlim(0, 360)
	ax2.set_xticks(range(0, 361, 45))
	ax2.set_xlabel('drive phase (deg)')
	ax2.set_ylabel('drive voltage, commanded (V)', color='tab:blue')
	ax2b.set_ylabel('strain gauge, detrended (mV)', color='tab:red')
	ax2.set_title('readings folded onto one drive period (black: fitted plateau levels)', fontsize=10)
	for ax, axb in ((ax1, ax1b), (ax2, ax2b)):
		ax.grid(alpha=0.3)
		ax.tick_params(axis='y', colors='tab:blue')
		axb.tick_params(axis='y', colors='tab:red')

	text = (
		f"strain gauge dV over the square wave (fit) = {res['dV'] * 1e3:.4f} ± {res['dV_err'] * 1e3:.4f} mV\n"
		f"per period: {res['per_mean'] * 1e3:.4f} ± {res['per_sem'] * 1e3:.4f} mV (sem, {len(res['per'])} periods),"
		f"  drift {res['drift_V_per_s'] * 1e6:.3f} uV/s\n"
		f"readings: {res['n_high']} high, {res['n_low']} low plateau, residual rms {res['resid_rms'] * 1e6:.3f} uV\n"
		f"\n"
		f"drive: {info['vpp']:g} Vpp square, {info['f']:g} Hz set ({1 / P:.4f} Hz actual), {info['periods']} periods;"
		f" edges {2 * info['ramp_dwell'] * 1e3:.1f} ms, plateaus {(kt[HIGH[1]] - kt[HIGH[0]]) * 1e3:.1f} ms\n"
		f"6220: C = {info['cap'] * 1e6:g} uF, I_ramp = {info['I'] * 1e6:.1f} uA ({info['range'] * 1e6:g} uA range),"
		f" compliance {info['compliance']:g} V, start latency {L * 1e3:.1f} ms\n"
		f"2182A: {info['nplc']:g} PLC, {info['rate']:.1f} readings/s, settle {info['settle'] * 1e3:.0f} ms;"
		f"  strain gauge supplied {info['supply']:g} V"
	)
	ax2.text(0.0, -0.2, text, transform=ax2.transAxes, va='top', ha='left', family='monospace',
			 fontsize=9, bbox=dict(boxstyle='round', facecolor='white'))
	fig.suptitle(f"Small piezo test: {info['f']:g} Hz square wave  {stamp}", y=0.97)
	fig.savefig(path, dpi=150, bbox_inches='tight')
	plt.close(fig)


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--vpp', type=float, default=DRIVE_VPP, help='drive Vpp (V)')
	ap.add_argument('--f', type=float, default=DRIVE_F, help='drive frequency (Hz)')
	ap.add_argument('--cap', type=float, default=PIEZO_CAPACITANCE_F, help='piezo capacitance (F)')
	ap.add_argument('--ramp', type=float, default=RAMP_S, help='s per half edge (0 -> V0)')
	ap.add_argument('--periods', type=int, default=N_PERIODS, help='drive periods')
	ap.add_argument('--settle', type=float, default=SETTLE_S, help='s after a plateau starts before readings count')
	ap.add_argument('--compliance', type=float, default=COMPLIANCE_V, help='6220 voltage compliance (V)')
	ap.add_argument('--nplc', type=float, default=NVM_NPLC, help='2182A integration time (PLC)')
	ap.add_argument('--baseline', type=float, default=BASELINE_S, help='s of 0 A readings before drive')
	ap.add_argument('--supply', type=float, required=True,
					help='strain gauge excitation (V) set on the supply; recorded only, not set')
	args = ap.parse_args()

	from mossbauer_control.instruments import K6220, keithley

	v0 = args.vpp / 2
	rng = RANGE_MARGIN * args.cap * v0 / args.ramp

	print("NOTE: open-loop capacitor drive -- piezo must start discharged (~0 V)")
	print(f"NOTE: strain gauge is supplied {args.supply:g} V (set by hand on the supply)")
	print(f"[drive] {args.vpp:g} Vpp square, {args.f:g} Hz, C = {args.cap * 1e6:g} uF,"
		  f" edges {2 * args.ramp * 1e3:.0f} ms, {args.periods} periods")

	os.makedirs(DATA_DIR, exist_ok=True)
	stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
	base = os.path.join(DATA_DIR, f"{stamp}_smallpiezotest_square{args.f:g}Hz")

	src = nvm = None
	try:
		src = K6220(gpib_address=K6220_GPIB)
		nvm = keithley(gpib_address=NVM_GPIB)

		nvm.set_voltage_mode()
		nvm.set_channel(1)
		nvm.read_rate(args.nplc)
		nvm.cont_operation(status='OFF')

		src.reset()
		src.set_compliance(args.compliance)
		src.set_current(0)
		src.output_on()
		spc.raise_on_errors(src, 'setup')

		t_hold, oh, P, latency = calibrate_timing(src, args.f, args.ramp, args.compliance, rng)
		ramp_dwell = args.ramp + oh
		I = args.cap * v0 / ramp_dwell
		kt = knot_times(args.ramp, t_hold, oh)
		print(f"[drive] actual {1 / P:.4f} Hz, edges {2 * ramp_dwell * 1e3:.2f} ms,"
			  f" plateaus {(kt[HIGH[1]] - kt[HIGH[0]]) * 1e3:.1f} ms, I_ramp = {I * 1e6:.2f} uA")

		ta_b, tb_b, vb = acquire(nvm, args.baseline)
		print(f"[nvm] baseline {vb.mean():.6e} V ({len(vb)} readings)")

		currents, delays = square_lists(I, args.ramp, t_hold)
		src.setup_list_sweep(currents, delays, count=args.periods, compliance=args.compliance, current_range=rng)
		src_range = float(src.query("SOUR:CURR:RANG?"))
		if I > src_range:
			raise RuntimeError(f"I_ramp {I:.3e} A exceeds the 6220 range {src_range:.3e} A")
		print(f"[drive] 6220 range {src_range * 1e6:g} uA")
		src.arm_sweep()
		spc.raise_on_errors(src, 'square sweep setup')

		duration = args.periods * P
		t0 = time.perf_counter()
		src.start()
		ta_d, tb_d, vd = acquire(nvm, duration + latency + 0.5)
		src.wait_complete(timeout_s=duration + 30)
		src.abort_sweep()
		src.set_current(0)
		spc.raise_on_errors(src, 'square sweep')

		ta = np.concatenate([ta_b, ta_d]) - t0
		tb = np.concatenate([tb_b, tb_d]) - t0
		v = np.concatenate([vb, vd])
		t_mid = 0.5 * (ta + tb)
		level, period = classify(ta - latency, tb - latency, kt, P, args.periods, args.settle)
		res = analyse(t_mid, v, level, period, args.periods)
		rate = len(vd) / (tb_d[-1] - ta_d[0])

		print(f"[nvm] {rate:.1f} readings/s, plateau readings: {res['n_high']} high, {res['n_low']} low")
		if min(res['n_high'], res['n_low']) < 5:
			print("  [WARN] few plateau readings -> use more --periods, a shorter --ramp, or lower --nplc")
		print("[nvm] dV per period (V): " + ", ".join(f"{x:.4e}" for x in res['per']))
		print(f"[result] strain gauge dV over the square wave (fit) = {res['dV']:.6e} +/- {res['dV_err']:.1e} V"
			  f"   (strain gauge supplied {args.supply:g} V)")
		print(f"[result] per period: {res['per_mean']:.6e} +/- {res['per_sem']:.1e} V (sem, std {res['per_std']:.1e},"
			  f" {len(res['per'])} periods); drift {res['drift_V_per_s']:.2e} V/s")

		info = dict(vpp=args.vpp, f=args.f, P=P, kt=kt, latency=latency, periods=args.periods, cap=args.cap,
					I=I, range=src_range, ramp_dwell=ramp_dwell, compliance=args.compliance, nplc=args.nplc,
					rate=rate, settle=args.settle, supply=args.supply)
		png = f"{base}_drive.png"
		save_png(png, t_mid, v, level, res, info, stamp)

		readings_csv = f"{base}_readings.csv"
		v_cmd = commanded_voltage(t_mid - latency, v0, kt, P, args.periods)
		with open(readings_csv, 'w', newline='') as fh:
			w = csv.writer(fh)
			w.writerow(['t_start_s', 't_end_s', 'V_drive_cmd', 'V_strain', 'plateau'])
			for row in zip(ta, tb, v_cmd, v, level):
				w.writerow([f"{x:.9e}" for x in row[:4]] + [int(row[4])])

		summary_csv = f"{base}_summary.csv"
		summary = dict(
			stamp=stamp, wave='square', drive_vpp_set=args.vpp, drive_f_set=args.f, drive_f_actual=1 / P,
			strain_gauge_supply_V=args.supply, cap_F=args.cap, I_ramp_A=I, source_range_A=src_range, ramp_s=args.ramp, ramp_dwell_s=ramp_dwell,
			hold_s=t_hold, overhead_s=oh, period_s=P, start_latency_s=latency, periods=args.periods,
			settle_s=args.settle, compliance_V=args.compliance, nplc=args.nplc, readings_per_s=rate,
			n_high=res['n_high'], n_low=res['n_low'],
			strain_dV_fit_V=res['dV'], strain_dV_fit_err_V=res['dV_err'],
			strain_dV_per_period_mean_V=res['per_mean'], strain_dV_per_period_std_V=res['per_std'],
			strain_dV_per_period_sem_V=res['per_sem'], n_periods_used=len(res['per']),
			strain_offset_V=res['offset'], strain_drift_V_per_s=res['drift_V_per_s'],
			fit_resid_rms_V=res['resid_rms'],
		)
		with open(summary_csv, 'w', newline='') as fh:
			w = csv.DictWriter(fh, fieldnames=list(summary))
			w.writeheader()
			w.writerow(summary)

		print(f"[saved] {png}")
		print(f"[saved] {readings_csv}")
		print(f"[saved] {summary_csv}")

	finally:
		if src is not None:
			src.abort_sweep()
			src.set_current(0)
			src.output_off()
			print("[drive] 6220 at 0 A, output off")
			src.close()
		if nvm is not None:
			nvm.close()


if __name__ == '__main__':
	main()
