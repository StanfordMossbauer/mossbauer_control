"""
Live plot of the RTD bridge voltages (HORUS v2), and the temperatures from them, for debugging.

Reads both 2182A channels (ch 1 = rtd_diff, ch 2 = rtd_abs) every INTERVAL_S (1 s) and plots the last --window s
(5 min) in a matplotlib window, updated as the readings come in. The DC205 is driven as in rtd_logger.py:
+/-VOLTAGE (2 V), flipped every FLIP_S (20 s) so the offsets cancel, no readings for SETTLE_S (1.6 s) after a flip.
--flip 0 holds it at +VOLTAGE instead.

The window (blue: readings at +V, orange: at -V, red ticks along the top: 2182A overflow, 9.9e37):
  rows 1-2, left    the raw readings; they change sign with the DC205.
            right   reading x sign(V), the flips removed. The two colours should lie on top of each other; the gap
                    between them is twice the offset (thermal EMF + 2182A), which the flipping cancels.
  row 3             each reading converted with rtd_temperature.py, as in the Grafana dashboard: the plate
                    temperature T_A from rtd_abs / V and T_C - T_D from rtd_diff / V (sign not yet checked). A T_A
                    outside T_OK_C means ch 2 is not reading the bridge (or reads it with the wrong sign); T_C - T_D
                    then uses T_FALLBACK_C for its sensitivity (0.1 % per K, so this hardly matters).
  Titles, over the window: mean = (mean at +V + mean at -V) / 2; offset = half the difference; noise = std of
  successive differences / sqrt 2 within a half-cycle (drifts and flips don't count).
  Healthy at 2 V (2-3 Dec 2026): rtd_diff -23 uV, noise 0.22 uV; rtd_abs -13.30 mV, noise 0.31 uV (~1 mK).
  The status line on top: the DC205 setting and counts.
|rtd_diff| above FAULT_V (0.1 V) is the 3 Dec fault (a bridge node pulled to a supply side by a leak path); the
times it appears and clears are printed, which helps when moving wires to find it.

--no-dc205: the DC205 is not opened or changed, e.g. to see the noise with its output off (7 Dec: ~10 nV on ch 1,
~40 nV on ch 2); the right column is then the same as the left, and there is no temperature row.

The readings are also saved to data/<stamp>_rtddebug_readings.csv (--no-csv: not saved); nothing goes to MySQL.
Stop by closing the window or with Ctrl-C. The DC205 is then left at +VOLTAGE with its output as it was before the
start (switched off again if it was off), the 2182A reading ch 1 continuously.

Do NOT run while rtd_logger.py or mossbauer_sc_general_v3.py is running (same DC205 and 2182A).
"""
import time
import csv
import os
import math
import argparse
import threading
from collections import deque
from datetime import datetime, timezone

import numpy as np
import matplotlib.pyplot as plt
from matplotlib.ticker import Formatter, EngFormatter
from matplotlib.transforms import blended_transform_factory

from rtd_logger import VOLTAGE, FLIP_S, SETTLE_S, INTERVAL_S, VMAX, DC205_ADDRESS, NVM_GPIB, DATA_DIR
from rtd_temperature import abs_T, diff_dT

WINDOW_S = 300					# s of readings shown
REDRAW_S = 0.5					# s between plot updates
OVERFLOW_V = 1e30				# the 2182A reads 9.9e37 on overflow
FAULT_V = 0.1					# |rtd_diff| above this: leak path to a supply side (healthy: tens of uV at 2 V)
HEALTHY_NOISE = {'rtd_diff': 0.22e-6, 'rtd_abs': 0.31e-6}	# V, 2-3 Dec 2026 at 2 V (see noise in the docstring)
T_OK_C = (0.0, 60.0)			# C, plausible plate temperatures (near room temperature; a reversed rtd_abs sign gives ~ -T)
T_FALLBACK_C = 21.0				# C, plate temperature for the T_C - T_D sensitivity when T_A is not plausible

COLOR_POS, COLOR_NEG = '#2a78d6', '#eb6834'		# readings at +V, -V
COLOR_OVERFLOW = '#d03b3b'
INK, INK2, GRID, AXIS = '#0b0b0b', '#52514e', '#e1e0d9', '#c3c2b7'

PREFIX = {-9: 'n', -6: '\N{MICRO SIGN}', -3: 'm', 0: '', 3: 'k'}


class SIFormatter(Formatter):
	# tick labels with one SI prefix for the whole axis and as many decimals as the tick spacing needs, so that
	# e.g. -13.3031 mV and -13.3032 mV stay apart
	exp, places = 0, 0

	def __init__(self, unit):
		self.unit = unit

	def set_locs(self, locs):
		super().set_locs(locs)
		locs = np.asarray(locs, dtype=float)
		big = np.max(np.abs(locs)) if len(locs) else 0
		self.exp = int(np.clip(3 * np.floor(np.log10(big) / 3), -9, 3)) if big > 0 else 0
		step = np.min(np.diff(locs)) / 10 ** self.exp if len(locs) > 1 else 1
		self.places = next((p for p in range(10) if (x := step * 10 ** p) > 0.999 and abs(x - round(x)) < 1e-3 * x), 9)

	def __call__(self, x, pos=None):
		return f"{x / 10 ** self.exp:.{self.places}f} {PREFIX[self.exp]}{self.unit}".replace('-', '\N{MINUS SIGN}')


def eng(x, places=2, unit='V'):
	return '\N{EN DASH}' if not np.isfinite(x) else EngFormatter(unit=unit, places=places)(x)


class Reader(threading.Thread):
	# Flips the DC205 and reads the 2182A in the background, so the window stays responsive. While it runs, only
	# this thread talks to the instruments.
	def __init__(self, supply, nvm, args, writer=None, fh=None):
		super().__init__(daemon=True)
		self.supply, self.nvm, self.args, self.writer, self.fh = supply, nvm, args, writer, fh
		self.lock = threading.Lock()
		self.rows = deque(maxlen=int(args.window / args.interval) + 10)	# (t_s, V, rtd_diff, rtd_abs); V nan: --no-dc205
		self.n = self.n_fail = 0
		self.stop = threading.Event()
		self.error = None

	def run(self):
		try:
			self._loop()
		except Exception as e:
			self.error = e

	def _loop(self):
		import pyvisa
		args, supply = self.args, self.supply
		t0 = time.monotonic()
		V = math.nan
		next_flip, settle_until = math.inf, t0
		if supply is not None:
			V = args.voltage
			supply.set_voltage(V)
			next_flip = t0 + args.flip if args.flip else math.inf
			settle_until = t0 + SETTLE_S
		fault = False
		next_t = t0
		while not self.stop.is_set():
			now = time.monotonic()
			if now >= next_flip:
				V = -V
				supply.set_voltage(V)
				next_flip += args.flip
				settle_until = now + SETTLE_S
			if now >= settle_until:
				t_utc = datetime.now(timezone.utc)
				try:
					diff, ab = self.nvm.measure_both_v2()
				except (pyvisa.errors.VisaIOError, ValueError) as e:
					print(f"  [WARN] 2182A read failed ({e})")
					diff = ab = math.nan
					self.n_fail += 1
				with self.lock:
					self.rows.append((now - t0, V, diff, ab))
					self.n += 1
				if self.writer is not None:
					self.writer.writerow([t_utc.isoformat(), f"{now - t0:.3f}", f"{V:.9e}", f"{diff:.9e}", f"{ab:.9e}"])
					self.fh.flush()
				if not math.isnan(diff) and (abs(diff) > FAULT_V) != fault:
					fault = not fault
					print(f"[fault] t={now - t0:6.0f} s  " + (
						f"rtd_diff = {diff:+.4g} V: a bridge node is pulled to a supply side (leak path)" if fault else
						f"cleared, rtd_diff = {diff:+.4g} V"))
			next_t += args.interval
			delay = next_t - time.monotonic()
			if delay > 0:
				self.stop.wait(delay)
			else:
				next_t = time.monotonic()	# fell behind; don't try to catch up


def stats(sign, c):
	# over the window, for values c with the flips removed (NaN: no value) and the DC205 sign: mean, offset, noise
	ok = np.isfinite(c)
	means = [np.mean(c[(sign == s) & ok]) if np.any((sign == s) & ok) else np.nan for s in (1, -1)]
	if all(np.isfinite(means)):
		mean, offset = (means[0] + means[1]) / 2, (means[0] - means[1]) / 2
	else:
		mean, offset = np.nanmean(means) if np.any(np.isfinite(means)) else np.nan, np.nan
	same = (sign[1:] == sign[:-1]) & ok[1:] & ok[:-1]	# successive readings in the same half-cycle
	d = np.diff(c)[same]
	noise = np.std(d, ddof=1) / math.sqrt(2) if len(d) > 1 else np.nan
	return mean, offset, noise


def make_figure(args):
	plt.rcParams.update({
		'font.size': 9, 'axes.titlesize': 9, 'axes.edgecolor': AXIS, 'axes.labelcolor': INK2, 'axes.grid': True,
		'axes.spines.top': False, 'axes.spines.right': False, 'grid.color': GRID, 'grid.linewidth': 0.75,
		'xtick.color': INK2, 'ytick.color': INK2, 'text.color': INK, 'figure.facecolor': 'white'})
	nrows = 2 if args.no_dc205 else 3
	fig, axs = plt.subplots(nrows, 2, sharex=True, figsize=(13, 4 + 2.8 * nrows))
	fig.canvas.manager.set_window_title('RTD live')
	panels = []
	for k, ax in enumerate(axs.flat):
		top = blended_transform_factory(ax.transData, ax.transAxes)
		p = dict(ax=ax,
				 pos=ax.plot([], [], color=COLOR_POS, lw=1.5, marker='o', ms=2.5)[0],
				 neg=ax.plot([], [], color=COLOR_NEG, lw=1.5, marker='o', ms=2.5)[0],
				 over=ax.plot([], [], ls='none', marker='|', ms=12, mew=2, color=COLOR_OVERFLOW, transform=top)[0])
		ax.yaxis.set_major_formatter(SIFormatter('V' if k < 4 else 'K'))
		panels.append(p)
	for ax in axs[-1]:
		ax.set_xlabel('time since start (s)')
	ax = axs[0, 0]
	handles, labels = [ax.lines[0]], ['reading']
	if not args.no_dc205:
		labels = [f'+{args.voltage:g} V']
		if args.flip:
			handles, labels = handles + [ax.lines[1]], labels + [f'\N{MINUS SIGN}{args.voltage:g} V']
	fig.legend(handles + [ax.lines[2]], labels + ['2182A overflow'], loc='upper left', bbox_to_anchor=(0.003, 0.965),
			   ncol=3, frameon=False)
	fig.subplots_adjust(left=0.07, right=0.98, top=1 - 1.1 / (4 + 2.8 * nrows), bottom=0.06, hspace=0.5, wspace=0.18)
	status = fig.text(0.01, 0.99, '', ha='left', va='top', fontsize=10)
	return fig, panels, status


def show(p, t, sign, yy, over=None):
	# one panel: yy (NaN: no value) split by DC205 sign, y range from the values shown
	p['pos'].set_data(t, np.where(sign > 0, yy, np.nan))
	p['neg'].set_data(t, np.where(sign < 0, yy, np.nan))
	if over is not None:
		p['over'].set_data(t[over], np.full(over.sum(), 0.96))
	fin = yy[np.isfinite(yy)]
	if len(fin):
		a, b = fin.min(), fin.max()
		pad = 0.08 * (b - a) if b > a else max(abs(b) * 1e-3, 1e-9)
		p['ax'].set_ylim(a - pad, b + pad)


def update(fig, panels, status, reader, args):
	with reader.lock:
		rows = np.array(reader.rows, dtype=float).reshape(-1, 4)
		n = reader.n
	if not len(rows):
		return
	lo = max(0.0, rows[-1, 0] - args.window)
	t, V, diff, ab = rows[rows[:, 0] >= lo].T
	sign = np.where(V < 0, -1, 1)
	for i, (name, ch, y) in enumerate((('rtd_diff', 1, diff), ('rtd_abs', 2, ab))):
		over = np.abs(y) >= OVERFLOW_V
		y = np.where(over, np.nan, y)
		mean, offset, noise = stats(sign, sign * y)
		show(panels[2 * i], t, sign, y, over)
		show(panels[2 * i + 1], t, sign, sign * y, over)
		last = y[np.isfinite(y)][-1] if np.any(np.isfinite(y)) else np.nan
		panels[2 * i]['ax'].set_title(f"{name} (2182A ch {ch}), raw\nlast {eng(last, 3)}   overflows {over.sum()} of {len(y)}",
									  loc='left')
		panels[2 * i + 1]['ax'].set_title(
			f"{name} \N{MULTIPLICATION SIGN} sign(V)\nmean {eng(mean, 3)}   offset {eng(offset)}   noise {eng(noise)}"
			f"   (healthy {eng(HEALTHY_NOISE[name])})", loc='left')
	panels[0]['ax'].set_xlim(lo, lo + args.window)

	if len(panels) > 4:
		# V is the DC205 setpoint with its sign, so reading / V has the flips removed
		r_abs = np.where(np.abs(ab) < OVERFLOW_V, ab / V, np.nan)
		r_diff = np.where(np.abs(diff) < OVERFLOW_V, diff / V, np.nan)
		T_A = abs_T(r_abs)
		bad = ~((T_A > T_OK_C[0]) & (T_A < T_OK_C[1]))		# includes NaN
		dT = diff_dT(r_diff, np.where(bad, T_FALLBACK_C, T_A))
		T_K = T_A + 273.15
		show(panels[4], t, sign, T_K)
		show(panels[5], t, sign, dT)
		mean, offset, noise = stats(sign, T_K)
		note = (f"\nnot {T_OK_C[0]:g} to {T_OK_C[1]:g} \N{DEGREE SIGN}C: ch 2 is not reading the bridge, or with the"
				f" wrong sign" if np.mean(bad) > 0.5 else '')
		panels[4]['ax'].set_title(
			f"T_A, plate (from rtd_abs)\nmean {eng(mean, 3, 'K')} ({mean - 273.15:.3f} \N{DEGREE SIGN}C)   "
			f"offset {eng(offset, 2, 'K')}   noise {eng(noise, 2, 'K')}{note}", loc='left')
		mean, offset, noise = stats(sign, dT)
		note = f"\nsensitivity taken at {T_FALLBACK_C:g} \N{DEGREE SIGN}C, as T_A is not plausible" if np.mean(bad) > 0.5 else ''
		panels[5]['ax'].set_title(
			f"T_C \N{MINUS SIGN} T_D (from rtd_diff; sign not yet checked)\nmean {eng(mean, 2, 'K')}   "
			f"offset {eng(offset, 2, 'K')}   noise {eng(noise, 2, 'K')}{note}", loc='left')

	if args.no_dc205:
		drive = 'DC205 not controlled (--no-dc205)'
	else:
		drive = f"DC205 \N{PLUS-MINUS SIGN}{args.voltage:g} V, flipped every {args.flip:g} s" if args.flip else \
			f"DC205 +{args.voltage:g} V, not flipped"
	if np.any(np.abs(diff) > FAULT_V):
		drive += f"     LEAK: |rtd_diff| > {FAULT_V:g} V in the window (a bridge node pulled to a supply side)"
	status.set_text(f"{drive}     {n} readings, {reader.n_fail} read failures")


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--voltage', type=float, default=VOLTAGE, help='DC205 magnitude (V), flipped +/-')
	ap.add_argument('--flip', type=float, default=FLIP_S, help='s between polarity flips; 0 = hold at +voltage')
	ap.add_argument('--interval', type=float, default=INTERVAL_S, help='s between readings')
	ap.add_argument('--window', type=float, default=WINDOW_S, help='s of readings shown')
	ap.add_argument('--dc205', default=DC205_ADDRESS, help='VISA address of the DC205')
	ap.add_argument('--no-dc205', action='store_true', help='do not open or change the DC205')
	ap.add_argument('--no-csv', action='store_true', help='do not save the readings')
	args = ap.parse_args()
	if not 0 < args.voltage <= VMAX:
		raise SystemExit(f"[ERROR] --voltage must be above 0 and at most {VMAX:g} V")
	if args.flip and args.flip < SETTLE_S + args.interval:
		raise SystemExit(f"[ERROR] --flip must be 0 or at least the settle time ({SETTLE_S:g} s) plus one --interval")

	import pyvisa
	from mossbauer_control.instruments import keithley, dc205

	visible = pyvisa.ResourceManager().list_resources()
	if not any(r.startswith('GPIB') and f"::{NVM_GPIB}::" in r for r in visible):
		raise SystemExit(f"[ERROR] RTD nanovoltmeter GPIB::{NVM_GPIB} not visible to VISA (found {visible})")
	if not args.no_dc205 and args.dc205 not in visible:
		raise SystemExit(f"[ERROR] DC205 port {args.dc205} not visible to VISA (found {visible}); pass --dc205")

	supply = nvm = reader = fh = None
	was_on = True
	try:
		if not args.no_dc205:
			try:
				supply = dc205(address=args.dc205)
			except pyvisa.errors.VisaIOError as e:
				raise SystemExit(f"[ERROR] cannot open the DC205 on {args.dc205} ({e}). "
								 "Is rtd_logger.py or mossbauer_sc_general_v3.py still using it?")
			if int(supply.query('RNGE?')) == 0 and args.voltage > 1:
				raise SystemExit("[ERROR] DC205 is on the 1 V range; switch it to 10 V first")
			was_on = supply.query('SOUT?').strip() in ('1', 'ON')
		nvm = keithley(gpib_address=NVM_GPIB)
		if supply is not None:
			supply.experiment_setup(V=args.voltage)		# output on
			print(f"[drive] DC205 output on (was {'on' if was_on else 'off'}), " + (
				f"+/-{args.voltage:g} V flipped every {args.flip:g} s" if args.flip else f"held at +{args.voltage:g} V"))
		nvm.experiment_thermo_setup()

		writer = None
		if not args.no_csv:
			os.makedirs(DATA_DIR, exist_ok=True)
			path = os.path.join(DATA_DIR, f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_rtddebug_readings.csv")
			fh = open(path, 'w', newline='')
			writer = csv.writer(fh)
			writer.writerow(['time_utc', 't_s', 'V_dc205_V', 'rtd_diff_V', 'rtd_abs_V'])
			print(f"[csv] {path}")

		reader = Reader(supply, nvm, args, writer, fh)
		reader.start()
		fig, panels, status = make_figure(args)
		plt.show(block=False)
		print("[run] close the window or press Ctrl-C to stop")
		try:
			while plt.fignum_exists(fig.number) and reader.is_alive():
				update(fig, panels, status, reader, args)
				plt.pause(REDRAW_S)
		except KeyboardInterrupt:
			print("[run] stopped (Ctrl-C)")
		if reader.error is not None:
			print(f"[ERROR] reading stopped: {reader.error!r}")

	finally:
		if reader is not None:
			reader.stop.set()
			reader.join(10)
		if supply is not None:
			supply.set_voltage(args.voltage)
			if not was_on:
				supply.write('SOUT OFF')
			print(f"[drive] DC205 left at +{args.voltage:g} V, output {'on' if was_on else 'off (as before the start)'}")
			supply.close()
		if nvm is not None:
			nvm.experiment_thermo_setup()		# 2182A back to continuous readings on ch 1
			nvm.close()
		if fh is not None:
			fh.close()
		if reader is not None:
			print(f"[run] {reader.n} readings")


if __name__ == '__main__':
	main()
