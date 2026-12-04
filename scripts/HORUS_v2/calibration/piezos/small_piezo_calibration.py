"""
Small piezo calibration (HORUS v2).

Drives the small (slow stage) piezo with a ~2 Hz, 20 Vpp (-10 V .. +10 V) sinusoid and
reads the strain gauge on the 2182A nanovoltmeter; prints the peak-to-peak change of the
strain gauge readout over a drive period and saves a plot of readout + drive voltage.

The Keithley 6220 is a current source only (no voltage mode), so the piezo is driven as a
capacitor: a custom list sweep of currents I_k = C * (V(t_k+1) - V(t_k)) / dwell makes the
piezo voltage ramp linearly through the points of V(t) = Vpp/2 * sin(2 pi t / T_sine), i.e. a
piecewise-linear sine. C = PIEZO_CAPACITANCE_F (0.65 uF); the peak current is ~82 uA.

Each period is (N_POINTS - 1) sine steps followed by one 0 A point (ZERO_HOLD_S) at the
0 V crossing. The 6220 holds the LAST list point after the sweep, so the list must end at
0 A -- otherwise the piezo is charged into compliance after the last period.
The sine currents sum to zero over a period, so the drive does not drift.

The step dwell (delay + instrument overhead) sets frequency and amplitude, so 0 A sweeps of
1 and 3 periods are timed first (difference = one period, without the fixed start latency),
the delay is corrected, and the currents are computed from the measured dwell.

Caveats:
  - Open loop: assumes the piezo starts discharged (~0 V). The 6220 can neither discharge
    nor measure the piezo -- short the leads (or K263 discharge) first if it may be charged.
  - The voltage compliance (COMPLIANCE_V) clips the drive if C is off.
  - The 6220 current offset integrates into a slow voltage drift (~0.08 V/s per 50 nA).
  - The drive trace in the plot is the commanded setpoint, not a measurement.

NOTE: the strain gauge readout scales with its excitation, so --supply (V) is required and
recorded with every calibration. The script does not set the supply -- pass the value set
by hand on the supply.

Instruments: Keithley 6220 (GPIB 12) -> piezo, Keithley 2182A (GPIB 6, ch 1) <- strain gauge.
The 6220 output is set to 0 A and switched off at the end.

Outputs (data/): <stamp>_smallpiezocalib_drive.png, <stamp>_smallpiezocalib_readings.csv,
                 <stamp>_smallpiezocalib_summary.csv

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

DRIVE_F = 2						# Hz
DRIVE_VPP = 20					# V peak-to-peak (-10 .. +10 V)
PIEZO_CAPACITANCE_F = 0.6e-6	# F, small piezo capacitance
N_POINTS = 97					# list points per period: N_POINTS-1 sine steps + one 0 A point (6220 max 100);
								# N_POINTS-1 divisible by 4 so the steps hit +/-Vpp/2 exactly
ZERO_HOLD_S = 1e-3				# s, delay of the 0 A point (6220 minimum delay)
N_PERIODS = 10					# drive periods
COMPLIANCE_V = 11				# V, 6220 voltage compliance (clips the drive)

K6220_GPIB = 12
NVM_GPIB = 6					# 2182A reading the small piezo strain gauge
NVM_NPLC = 1					# integration time; 1 PLC is ~3% of a 2 Hz period
BASELINE_S = 1.0				# s of 0 A readings before the drive

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')


def sine_steps(vpp, n_steps):
	# voltage change per sine step; sums to zero over the period
	V = vpp / 2 * np.sin(2 * np.pi * np.arange(n_steps + 1) / n_steps)
	return np.diff(V)


def period_lists(step_currents, delay):
	currents = np.append(step_currents, 0.0)			# end every period (and the sweep) at 0 A
	delays = [delay] * len(step_currents) + [ZERO_HOLD_S]
	return currents, delays


def raise_on_errors(src, where):
	errs = src.get_errors()
	if errs:
		raise RuntimeError(f"6220 errors after {where}: {errs}")


def time_period(src, n, delay, compliance, rng):
	# duration of one period of the list (0 A), from sweeps of 1 and 3 periods
	T = {}
	for count in (1, 3):
		currents, delays = period_lists(np.zeros(n - 1), delay)
		src.setup_list_sweep(currents, delays, count=count, compliance=compliance, current_range=rng)
		src.arm_sweep()
		raise_on_errors(src, 'timing sweep setup')
		t = time.perf_counter()
		src.start()
		src.wait_complete()
		T[count] = time.perf_counter() - t
	return (T[3] - T[1]) / 2, T[1]


def calibrate_timing(src, n, f, compliance, rng):
	d0 = (1 / f - ZERO_HOLD_S) / (n - 1)
	P0, T1 = time_period(src, n, d0, compliance, rng)
	if P0 < 0.5 / f:
		raise RuntimeError(f"timing sweep period {P0:.4f} s (< half of nominal): *OPC? did not wait"
						   f" for the sweep -> cannot calibrate the drive")
	oh = (P0 - (n - 1) * d0 - ZERO_HOLD_S) / n
	delay = (1 / f - ZERO_HOLD_S - n * oh) / (n - 1)
	if delay < 1e-3:
		raise ValueError(f"corrected delay {delay * 1e3:.3f} ms < 1 ms -> use fewer --points")
	P, _ = time_period(src, n, delay, compliance, rng)
	oh2 = (P - (n - 1) * delay - ZERO_HOLD_S) / n
	print(f"[timing] delay {d0 * 1e3:.3f} ms: period {P0:.4f} s, start latency {(T1 - P0) * 1e3:.1f} ms,"
		  f" overhead {oh * 1e3:.3f} ms/point")
	print(f"[timing] delay {delay * 1e3:.3f} ms: period {P:.4f} s, overhead {oh2 * 1e3:.3f} ms/point")
	return delay, delay + oh2, P


def acquire(nvm, duration):
	t, v = [], []
	t_end = time.perf_counter() + duration
	while time.perf_counter() < t_end:
		ta = time.perf_counter()
		r = nvm.read()
		tb = time.perf_counter()
		t.append(0.5 * (ta + tb))
		v.append(r)
	return np.array(t), np.array(v)


def commanded_voltage(t_rel, v_amp, n_steps, dwell, P, periods):
	k = np.arange(n_steps + 1)
	phase = np.mod(t_rel, P)
	v = np.interp(phase, k * dwell, v_amp * np.sin(2 * np.pi * k / n_steps), right=0.0)	# 0 V during the 0 A point
	v[(t_rel < 0) | (t_rel >= periods * P)] = 0.0
	return v


def analyse(t_rel, v, P, periods):
	pp, counts = [], []
	for p in range(periods):
		m = (t_rel >= p * P) & (t_rel < (p + 1) * P)
		counts.append(int(m.sum()))
		if m.sum() >= 3:
			pp.append(v[m].max() - v[m].min())
	pp = np.array(pp)

	# cross-check: sine at the drive frequency + offset + linear drift
	m = (t_rel >= 0) & (t_rel <= periods * P)
	w = 2 * np.pi / P
	tt = t_rel[m]
	X = np.column_stack([np.sin(w * tt), np.cos(w * tt), np.ones_like(tt), tt])
	(a, b, c0, drift), *_ = np.linalg.lstsq(X, v[m], rcond=None)

	return dict(
		pp=pp, counts=counts,
		pp_mean=pp.mean() if len(pp) else float('nan'),
		pp_std=pp.std(ddof=1) if len(pp) > 1 else float('nan'),
		Vpp_fit=2 * math.hypot(a, b),
		phase_fit_deg=math.degrees(math.atan2(b, a)),
		drift_V_per_s=drift,
	)


def save_png(path, t_rel, v, baseline, res, info, stamp):
	fig, axV = plt.subplots(figsize=(11, 5.5))
	axS = axV.twinx()
	t_fine = np.linspace(t_rel.min(), t_rel.max(), 20000)
	v_fine = commanded_voltage(t_fine, info['vpp'] / 2, info['n'] - 1, info['dwell'], info['P'], info['periods'])
	axV.plot(t_fine, v_fine, color='tab:blue', lw=1, label='drive (commanded, 6220)')
	axS.plot(t_rel, (v - baseline) * 1e3, '.-', color='tab:red', lw=0.8, ms=3, label='strain gauge (2182A)')
	for p in range(info['periods'] + 1):
		axV.axvline(p * info['P'], color='0.6', lw=0.6, ls=':')
	axV.set_xlabel('time since sweep start (s)')
	axV.set_ylabel('drive voltage, commanded (V)', color='tab:blue')
	axS.set_ylabel('strain gauge − baseline (mV)', color='tab:red')
	axV.tick_params(axis='y', colors='tab:blue')
	axS.tick_params(axis='y', colors='tab:red')
	axV.grid(alpha=0.3)

	text = (
		f"strain gauge Vpp per period = {res['pp_mean'] * 1e3:.4f} ± {res['pp_std'] * 1e3:.4f} mV"
		f"  ({len(res['pp'])} periods)\n"
		f"strain gauge Vpp (sine fit) = {res['Vpp_fit'] * 1e3:.4f} mV,"
		f"  phase {res['phase_fit_deg']:.1f} deg\n"
		f"baseline = {baseline:.6f} V,  strain gauge supplied {info['supply']:g} V\n"
		f"\n"
		f"drive: {info['vpp']:g} Vpp, {info['f']:g} Hz set ({1 / info['P']:.4f} Hz actual)\n"
		f"6220 list sweep: {info['n']} pts/period, C = {info['cap'] * 1e6:g} uF,"
		f" I_peak = {info['I_peak'] * 1e6:.1f} uA, compliance {info['compliance']:g} V"
	)
	axV.text(0.0, -0.14, text, transform=axV.transAxes, va='top', ha='left', family='monospace',
			 fontsize=9, bbox=dict(boxstyle='round', facecolor='white'))
	h1, l1 = axV.get_legend_handles_labels()
	h2, l2 = axS.get_legend_handles_labels()
	axV.legend(h1 + h2, l1 + l2, loc='lower center', bbox_to_anchor=(0.5, 1.0), ncol=2, fontsize=9, frameon=False)
	axV.set_title(f"Small piezo calibration  {stamp}", pad=24)
	fig.savefig(path, dpi=150, bbox_inches='tight')
	plt.close(fig)


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--vpp', type=float, default=DRIVE_VPP, help='drive Vpp (V)')
	ap.add_argument('--f', type=float, default=DRIVE_F, help='drive frequency (Hz)')
	ap.add_argument('--cap', type=float, default=PIEZO_CAPACITANCE_F, help='piezo capacitance (F)')
	ap.add_argument('--periods', type=int, default=N_PERIODS, help='drive periods')
	ap.add_argument('--points', type=int, default=N_POINTS, help='list points per period (<=100)')
	ap.add_argument('--compliance', type=float, default=COMPLIANCE_V, help='6220 voltage compliance (V)')
	ap.add_argument('--nplc', type=float, default=NVM_NPLC, help='2182A integration time (PLC)')
	ap.add_argument('--baseline', type=float, default=BASELINE_S, help='s of 0 A readings before drive')
	ap.add_argument('--supply', type=float, required=True,
					help='strain gauge excitation (V) set on the supply; recorded only, not set')
	args = ap.parse_args()

	from mossbauer_control.instruments import K6220, keithley

	n = args.points
	dV = sine_steps(args.vpp, n - 1)
	d_nom = (1 / args.f - ZERO_HOLD_S) / (n - 1)
	rng = 1.2 * args.cap * np.abs(dV).max() / d_nom		# fixed source range, with margin

	print("NOTE: open-loop capacitor drive -- piezo must start discharged (~0 V)")
	print(f"NOTE: strain gauge is supplied {args.supply:g} V (set by hand on the supply)")
	print(f"[drive] {args.vpp:g} Vpp, {args.f:g} Hz, C = {args.cap * 1e6:g} uF,"
		  f" {n - 1} sine steps + 0 A point per period, {args.periods} periods")

	os.makedirs(DATA_DIR, exist_ok=True)
	stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
	base = os.path.join(DATA_DIR, f"{stamp}_smallpiezocalib")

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
		raise_on_errors(src, 'setup')

		delay, dwell, P = calibrate_timing(src, n, args.f, args.compliance, rng)
		step_currents = args.cap * dV / dwell
		I_peak = np.abs(step_currents).max()
		print(f"[drive] actual {1 / P:.4f} Hz, step {dwell * 1e3:.3f} ms, I_peak = {I_peak * 1e6:.2f} uA")

		tb, vb = acquire(nvm, args.baseline)
		baseline = vb.mean()
		print(f"[nvm] baseline {baseline:.6e} V ({len(vb)} readings)")

		currents, delays = period_lists(step_currents, delay)
		src.setup_list_sweep(currents, delays, count=args.periods, compliance=args.compliance, current_range=rng)
		src_range = float(src.query("SOUR:CURR:RANG?"))
		if I_peak > src_range:
			raise RuntimeError(f"I_peak {I_peak:.3e} A exceeds the 6220 range {src_range:.3e} A")
		src.arm_sweep()
		raise_on_errors(src, 'sine sweep setup')

		duration = args.periods * P
		t0 = time.perf_counter()
		src.start()
		td, vd = acquire(nvm, duration + 0.5)
		src.wait_complete(timeout_s=duration + 30)
		src.abort_sweep()
		src.set_current(0)
		raise_on_errors(src, 'sine sweep')

		t_rel = np.concatenate([tb, td]) - t0
		v = np.concatenate([vb, vd])
		v_cmd = commanded_voltage(t_rel, args.vpp / 2, n - 1, dwell, P, args.periods)

		res = analyse(t_rel, v, P, args.periods)
		rate = len(vd) / (td[-1] - td[0])
		print(f"[nvm] {rate:.1f} readings/s, readings per period: {res['counts']}")
		if min(res['counts']) < 10:
			print("  [WARN] < 10 readings in some period -> peak-to-peak may be underestimated")
		print("[nvm] peak-to-peak per period (V): " + ", ".join(f"{x:.4e}" for x in res['pp']))
		print(f"[result] strain gauge peak-to-peak over a drive period = {res['pp_mean']:.6e}"
			  f" +/- {res['pp_std']:.1e} V   (strain gauge supplied {args.supply:g} V)")
		print(f"[result] sine fit: Vpp = {res['Vpp_fit']:.6e} V, phase {res['phase_fit_deg']:.1f} deg,"
			  f" drift {res['drift_V_per_s']:.2e} V/s")

		info = dict(vpp=args.vpp, f=args.f, P=P, dwell=dwell, n=n, periods=args.periods,
					cap=args.cap, I_peak=I_peak, compliance=args.compliance, supply=args.supply)
		png = f"{base}_drive.png"
		save_png(png, t_rel, v, baseline, res, info, stamp)

		readings_csv = f"{base}_readings.csv"
		with open(readings_csv, 'w', newline='') as fh:
			w = csv.writer(fh)
			w.writerow(['t_s', 'V_drive_cmd', 'V_strain'])
			for row in zip(t_rel, v_cmd, v):
				w.writerow([f"{x:.9e}" for x in row])

		summary_csv = f"{base}_summary.csv"
		summary = dict(
			stamp=stamp, drive_vpp_set=args.vpp, drive_f_set=args.f, drive_f_actual=1 / P,
			strain_gauge_supply_V=args.supply, cap_F=args.cap, I_peak_A=I_peak, source_range_A=src_range,
			points=n, periods=args.periods, delay_s=delay, dwell_s=dwell, period_s=P,
			compliance_V=args.compliance, nplc=args.nplc, readings_per_s=rate,
			baseline_V=baseline,
			strain_pp_mean_V=res['pp_mean'], strain_pp_std_V=res['pp_std'],
			strain_Vpp_fit_V=res['Vpp_fit'], strain_phase_fit_deg=res['phase_fit_deg'],
			strain_drift_V_per_s=res['drift_V_per_s'],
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
