"""
Small piezo long-time calibration (HORUS v2).

Drives the small piezo through N_CYCLES (12) experiment-style slow cycles back to back
(mossbauer_sc_general_v3.py flips a constant current every block_unit_time = 300 s), i.e.
2 hours, with REST_S (30 min) of readings at 0 A before and after the cycles, and reads the
strain gauge and both Yoctopuce temperatures every 0.6 s -- the Yoctopuce poll interval of
the experiment (environment_poll_thread). Plots strain and temperature against time on the
same axes. --cycles 1 gives a single 10 min cycle, --rest 0 no rests, --cycles 0 cycles until
Ctrl-C (no rest after; the live plot then shows the last LIVE_WINDOW_S). --discharge s puts s at
0 A before each up ramp after the first, keeping the up and down ramps equal.

--v3 = the small piezo drive of mossbauer_sc_general_v3.py (V3_SETTINGS): +-19 nA flipped every
300 s until Ctrl-C, with the experiment's ~1.1 s discharge before each + block done as 0 A. The
experiment's K263 discharges the piezo to 0 V there and so resets it every cycle; the 6220 cannot,
so here the + and - ramps stay equal and only the 6220 +I/-I mismatch accumulates.

The rests separate a background drift of the readout (same rate before and after, carries
on while the drive is off) from piezo creep (the readout relaxes back after the cycles):
the strain drift rate (straight-line fit against time) of each rest is reported.

Drive (6220 charging the piezo as a capacitor, C = PIEZO_CAPACITANCE_F), each cycle:

	current                                   piezo voltage (setpoint)
	+I for PHASE_S                            V_0 -> V_0 + V_peak,  V_peak = I * PHASE_S / C
	-I for the measured up time               -> V_0
	then straight into the next cycle's +I; 0 A after the last cycle

With I = 100 nA and 300 s: V_peak = 50 V at 0.6 uF (46 V at 0.65 uF), ~0.17 V/s.

Each down ramp lasts exactly as long as the measured up ramp, so the piezo returns to its
start voltage every cycle -- up to the 6220's mismatch between +I and -I, which is not
corrected (the 6220 cannot measure the piezo) and adds up over the cycles, in either
direction: up to ~0.25 V per cycle by the 6220 accuracy; the overnight run 20261116_185747
suggests ~0.08 V per cycle downwards, i.e. ~-1 V after 12 cycles. So the piezo can end
slightly below 0 V. The 6220 compliance limits |V| in both directions: it caps the top but
cannot keep V >= 0. It is set to COMPLIANCE_MARGIN x the peak, rounded up, a safety cap that
is never reached -- if the top clipped, the down ramp would remove more charge than went in
and drive the piezo negative. The range is fixed (200 nA for 100 nA).

Readout per tick: both Yoctopuces (T, H, P), then one 2182A reading (ch 1, NVM_NPLC).
--no-yocto leaves the Yoctopuces free for another program: T, H, P are then NaN (NULL in SQL).

Live plot: a window (LIVE_BACKEND) shows strain and temperature against time and is redrawn
after every reading; GUI updates only run while waiting, and stop LIVE_GUARD_S before each
tick or drive step, so they do not delay the drive. Closing the window does not stop the
run; at the end the window stays open until closed. --no-live turns it off.

Caveats:
  - Open loop: the piezo must start discharged (~0 V). It ends near 0 V (see above), or
    charged if the run stops early -- discharge it before the next run.
  - If the true C is more than ~10% below --cap, the top clips and the end goes negative.
  - V_piezo_est is the delivered charge / C (setpoint), not a measurement.

NOTE: the strain gauge readout scales with its excitation, so --supply (V) is required and
recorded with every run. The script does not set the supply -- pass the value set by hand.

Instruments: Keithley 6220 (GPIB 12) -> piezo, Keithley 2182A (GPIB 6, ch 1) <- strain gauge,
Yoctopuce METEOMK2-2377A2 (setup) and METEOMK2-2F75B1 (room), USB.
The 6220 is set to 0 A and switched off at the end.

Outputs (data/): <name>_readings.csv  (one row per reading, written as it goes;
                                       cycle 0 = rest before, N_CYCLES + 1 = rest after)
                 <name>_cycles.csv    (one row per cycle: durations, slopes, T)
                 <name>_summary.csv   (settings + mean / std over the cycles)
                 <name>_plot.png      (strain and temperature against time)
  <name> = <stamp>_<piezo><T>, e.g. 20261117_123459_oldpiezo4: piezo = --piezo (PIEZO), T = run
  duration to the nearest hour (planned while running; renamed to the actual if stopped early).
MySQL (SQL_DATABASE on SQL_HOST, unless --no-sql; tables created if missing):
                 SQL_TABLE       one row per reading, the readings.csv columns + TIME (UTC) + run
                                 (= <name> as planned), written as it goes
                 SQL_RUNS_TABLE  one row per run: the summary.csv fields + TIME (start, UTC) + run + name
  The database must be reachable at the start; if it drops out during the run, rows are kept and
  retried, and anything still unwritten at the end is reported (the CSV has everything).

Do NOT run while mossbauer_sc_general_v3.py is running (same 2182A and Yoctopuces; with --no-yocto, same 2182A).
"""
import time
import csv
import os
import math
import argparse
import atexit
import numbers
import queue
import threading
from datetime import datetime, timezone, timedelta

import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

import small_piezo_calibration as spc

DRIVE_I = 100e-9				# A, ramp current (the experiment uses 19 nA)
PHASE_S = 300					# s per ramp direction (experiment block_unit_time)
N_CYCLES = 6*3					# cycles back to back: 12 x 10 min = 2 h
REST_S = 300*6					# s of readings at 0 A before and after the cycles
INTERVAL_S = 0.6				# s between readings (experiment environment_poll_thread)
DISCHARGE_S = 0					# s at 0 A before each up ramp after the first (experiment: ~1.1 s, see V3_SETTINGS)
PIEZO_CAPACITANCE_F = spc.PIEZO_CAPACITANCE_F
COMPLIANCE_MARGIN = 1.1			# compliance = this x the peak (safety cap, never reached)
COMPLIANCE_MAX_V = 105			# 6220 limit

K6220_GPIB = spc.K6220_GPIB
NVM_GPIB = spc.NVM_GPIB
NVM_NPLC = 5					# ~170 ms per reading with autozero
YOCTO_SETUP = 'METEOMK2-2377A2'	# T/H/P in mossbauer_sc_general_v3.py
YOCTO_ROOM = 'METEOMK2-2F75B1'	# T_room/H_room/P_room
YOCTO_INVALID = -1e300			# Yoctopuce returns -DBL_MAX when a sensor is offline
PRINT_EVERY = 50				# readings between progress lines (30 s)
LIVE_BACKEND = 'TkAgg'			# interactive matplotlib backend for the live plot
LIVE_GUARD_S = 0.15				# s before a tick / drive step when GUI updates stop (a redraw is ~50-100 ms)
LIVE_SLICE_S = 0.05				# s between GUI event checks while waiting
STEP_GUARD_S = 0.4				# s: a drive step due this soon after a tick goes first (a tick's reads take ~0.25 s)
LIVE_WINDOW_S = 2 * 3600		# s of data the live plot shows in a run without an end (--cycles 0)
PER_CYCLE_MAX = 30				# cycles up to which the plot lists the per-cycle slopes

# the small piezo drive of mossbauer_sc_general_v3.py (slow_piezo_flip_thread, fixed mode): +-19 nA flipped every
# block_unit_time = 300 s until stopped, with a discharge before each + block (K263 at 0 V for 1 s + 0.1 s; here 0 A)
V3_SETTINGS = dict(current=19e-9, phase=300, cycles=0, discharge=1.1)

DATA_DIR = spc.DATA_DIR
PIEZO = 'newpiezo'				# piezo label in the file names: 'newpiezo' or 'oldpiezo'

SQL_HOST, SQL_USER, SQL_PASSWORD = '192.168.2.2', 'writer', 'mossbauer_writer'	# as mossbauer_sc_general_v3.py
SQL_DATABASE = 'slowcontrol'
SQL_TABLE = 'small_piezo_calib'			# one row per reading
SQL_RUNS_TABLE = 'small_piezo_calib_runs'	# one row per run: the summary
SQL_BATCH = 50					# max rows per INSERT
SQL_RETRY_S = 5					# s between reconnect attempts while the database is unreachable
SQL_FLUSH_S = 30				# s to wait at the end for rows not yet written

COLUMNS = ['t_s', 'cycle', 'I_set_A', 'V_piezo_est_V', 'V_strain_V',
		   'T_setup_C', 'H_setup', 'P_setup', 'T_room_C', 'H_room', 'P_room']


def piezo_voltage(t, events, cap):
	# setpoint piezo voltage: charge delivered by the current steps (t_k, I_k) up to t, over C
	t = np.asarray(t, dtype=float)
	q = np.zeros_like(t)
	ends = [e[0] for e in events[1:]] + [math.inf]
	for (t_a, I), t_b in zip(events, ends):
		q = q + I * (np.clip(t, t_a, t_b) - t_a)
	return q / cap


def read_yoctos(yoctos):
	env, n_bad = [], 0
	for y in yoctos:
		T, H, P = y.measure()
		if T < YOCTO_INVALID:
			T = H = P = float('nan')
			n_bad += 1
		env += [T, H, P]
	return env, n_bad


def run_name(stamp, piezo, duration_s):
	# <stamp>_<piezo><T>, T = duration to the nearest hour ('cont' for a run without an end)
	return f"{stamp}_{piezo}{'cont' if math.isinf(duration_s) else math.floor(duration_s / 3600 + 0.5)}"


def sql_value(v):
	# Python / numpy number or string -> what mysql.connector takes; NaN -> NULL
	if isinstance(v, (str, datetime)):
		return v
	if isinstance(v, numbers.Integral):
		return int(v)
	v = float(v)
	return v if math.isfinite(v) else None


class SqlLog:
	# MySQL copy of the readings (SQL_TABLE) and of the summary (SQL_RUNS_TABLE). The rows are queued and
	# written by a background thread, so a slow or lost connection never delays a tick or a drive step;
	# rows that fail wait and are retried after a reconnect. The CSV stays the complete local record.
	def __init__(self, run):
		import mysql.connector
		self.mysql, self.run = mysql.connector, run
		self.conn = self._connect()			# raises here, before the drive starts, if the database is unreachable
		cols = ', '.join(f"`{c}` {'INT' if c == 'cycle' else 'DOUBLE'}" for c in COLUMNS)
		self.conn.cursor().execute(
			f"CREATE TABLE IF NOT EXISTS `{SQL_TABLE}` (`TIME` DATETIME(3) NOT NULL, `run` VARCHAR(64) NOT NULL, {cols},"
			f" PRIMARY KEY (`TIME`), KEY `run` (`run`, `TIME`))")
		self.insert = (f"INSERT IGNORE INTO `{SQL_TABLE}` (`TIME`, `run`, {', '.join(f'`{c}`' for c in COLUMNS)})"
					   f" VALUES ({', '.join(['%s'] * (len(COLUMNS) + 2))})")
		self.q = queue.Queue()
		self.n_put = self.n_sent = self.n_fail = 0
		self.closing = threading.Event()
		self.thread = threading.Thread(target=self._loop, daemon=True)
		self.thread.start()
		atexit.register(self.close)			# flush also if main() ends with an exception

	def _connect(self):
		return self.mysql.connect(host=SQL_HOST, user=SQL_USER, password=SQL_PASSWORD, database=SQL_DATABASE,
								  autocommit=True, connection_timeout=5)

	def put(self, t_utc, row):
		# one reading; t_utc = its time (UTC)
		self.q.put(('reading', [t_utc.replace(tzinfo=None), self.run] + [sql_value(row[c]) for c in COLUMNS]))
		self.n_put += 1

	def put_run(self, t_utc, summary):
		# the summary row, keyed by the start time (UTC)
		self.q.put(('run', dict(TIME=t_utc.replace(tzinfo=None), run=self.run,
								**{k: sql_value(v) for k, v in summary.items()})))
		self.n_put += 1

	def _write(self, batch):
		cur = self.conn.cursor()
		readings = [v for kind, v in batch if kind == 'reading']
		if readings:
			cur.executemany(self.insert, readings)
		for kind, s in batch:
			if kind != 'run':
				continue
			typ = lambda v: 'DATETIME(3)' if isinstance(v, datetime) else 'VARCHAR(64)' if isinstance(v, str) else 'DOUBLE'
			cur.execute(f"CREATE TABLE IF NOT EXISTS `{SQL_RUNS_TABLE}` ("
						+ ', '.join(f"`{k}` {typ(v)}" for k, v in s.items()) + ", PRIMARY KEY (`TIME`), KEY `run` (`run`))")
			cur.execute(f"SHOW COLUMNS FROM `{SQL_RUNS_TABLE}`")
			have = {r[0] for r in cur.fetchall()}
			for k, v in s.items():			# fields added to the summary since the table was made
				if k not in have:
					cur.execute(f"ALTER TABLE `{SQL_RUNS_TABLE}` ADD COLUMN `{k}` {typ(v)}")
			cur.execute(f"INSERT IGNORE INTO `{SQL_RUNS_TABLE}` ({', '.join(f'`{k}`' for k in s)})"
						f" VALUES ({', '.join(['%s'] * len(s))})", list(s.values()))

	def _loop(self):
		batch = []
		while True:
			while len(batch) < SQL_BATCH:
				try:
					batch.append(self.q.get(timeout=0 if batch else 0.5))
				except queue.Empty:
					break
			if not batch:
				if self.closing.is_set():
					return
				continue
			try:
				self._write(batch)
				self.n_sent += len(batch)
				batch = []
			except Exception as e:
				self.n_fail += 1
				if self.n_fail == 1 or self.n_fail % 60 == 0:
					print(f"[WARN] sql: write failed ({e}); {self.n_put - self.n_sent} rows waiting, retrying")
				time.sleep(SQL_RETRY_S)
				try:
					self.conn.reconnect(attempts=1, delay=0)
				except Exception:
					pass

	def close(self):
		if self.closing.is_set():
			return
		self.closing.set()
		self.thread.join(SQL_FLUSH_S)
		left = self.n_put - self.n_sent
		print(f"[sql] {self.n_sent} rows written to {SQL_DATABASE}.{SQL_TABLE} / {SQL_RUNS_TABLE} (run {self.run})"
			  + (f"; {left} NOT written -- they are in the CSV" if left else ""))


def segment_name(cycle, n_cycles):
	# the 'cycle' column: 0 = rest before, n_cycles + 1 = rest after (n_cycles 0: no end)
	if cycle == 0:
		return "rest before (0 A)"
	if n_cycles and cycle > n_cycles:
		return "rest after (0 A)"
	return f"cycle {cycle}/{n_cycles}" if n_cycles else f"cycle {cycle}"


def stats(x):
	# mean / std / n of the finite values
	x = np.asarray(x, dtype=float)
	x = x[np.isfinite(x)]
	nan = float('nan')
	return dict(mean=x.mean() if len(x) else nan, std=x.std(ddof=1) if len(x) > 1 else nan,
				min=x.min() if len(x) else nan, max=x.max() if len(x) else nan, n=len(x))


class LivePlot:
	# strain and temperature against time, redrawn after every reading; any GUI failure
	# (or closing the window) only switches the live plot off
	def __init__(self, args):
		plt.switch_backend(LIVE_BACKEND)
		self.ok = True
		self.n_cycles = args.cycles
		self.total = 2 * args.rest + args.cycles * 2 * args.phase if args.cycles else math.inf
		# a run without an end shows the last LIVE_WINDOW_S only, so a redraw does not grow with the run
		self.n_show = int(LIVE_WINDOW_S / args.interval) + 1 if not args.cycles else None
		self.marks = []			# (t, line) of the drive steps
		self.fig, self.axT = plt.subplots(figsize=(11, 6), layout='constrained')
		self.axS = self.axT.twinx()
		for n in range(args.cycles):
			t_up = args.rest + n * 2 * args.phase
			self.axT.axvspan(t_up / 60, (t_up + args.phase) / 60, color='0.92', zorder=0,
							 label=f"+{args.current * 1e9:g} nA (planned)" if n == 0 else None)
		self.yocto = not args.no_yocto
		off = '' if self.yocto else ', not read'
		self.lT1, = self.axT.plot([], [], color='tab:red', lw=1, label=f'T setup ({YOCTO_SETUP}{off})')
		self.lT2, = self.axT.plot([], [], color='tab:orange', lw=1, label=f'T room ({YOCTO_ROOM}{off})')
		self.lS, = self.axS.plot([], [], '.', color='tab:blue', ms=2.5, label='strain gauge (2182A)')
		span = self.total if self.n_show is None else LIVE_WINDOW_S
		self.axT.set_xlim(-0.02 * span / 60, 1.02 * span / 60)
		self.axT.set_xlabel('time since start (min)')
		self.axT.set_ylabel('temperature (°C)', color='tab:red')
		self.axS.set_ylabel('strain gauge readout (mV)', color='tab:blue')
		self.axT.tick_params(axis='y', colors='tab:red')
		self.axS.tick_params(axis='y', colors='tab:blue')
		for ax in (self.axT, self.axS):
			ax.ticklabel_format(axis='y', useOffset=False)
		self.axT.grid(alpha=0.3)
		h1, l1 = self.axT.get_legend_handles_labels()
		h2, l2 = self.axS.get_legend_handles_labels()
		self.axT.legend(h1 + h2, l1 + l2, loc='lower center', bbox_to_anchor=(0.5, 1.0), ncol=4, fontsize=8,
						frameon=False)
		self.axT.set_title("live: waiting for the first reading", fontsize=10, pad=22)
		plt.show(block=False)
		self.fig.canvas.flush_events()

	def _guard(self, fn):
		if self.ok and not plt.fignum_exists(self.fig.number):
			self.ok = False
			print("[live] plot window closed -- the run continues")
		if not self.ok:
			return
		try:
			fn()
		except Exception as e:
			self.ok = False
			print(f"[live] plot stopped ({e}) -- the run continues")

	def pump(self):
		# process window events and any pending redraw
		self._guard(self.fig.canvas.flush_events)

	def mark(self, t, I):
		def fn():
			if I <= 0:
				self.marks.append((t, self.axT.axvline(t / 60, color='0.4', lw=0.8, ls='--' if I < 0 else ':')))
				self.fig.canvas.draw_idle()
		self._guard(fn)

	def update(self, rows):
		def fn():
			shown = rows if self.n_show is None else rows[-self.n_show:]
			x = np.array([r['t_s'] for r in shown]) / 60
			self.lT1.set_data(x, [r['T_setup_C'] for r in shown])
			self.lT2.set_data(x, [r['T_room_C'] for r in shown])
			self.lS.set_data(x, [r['V_strain_V'] * 1e3 for r in shown])
			r = rows[-1]
			if self.n_show is not None:
				t_lo = max(0.0, r['t_s'] - LIVE_WINDOW_S)
				self.axT.set_xlim(t_lo / 60, (t_lo + 1.02 * LIVE_WINDOW_S) / 60)
				while self.marks and self.marks[0][0] < t_lo:
					self.marks.pop(0)[1].remove()
			for ax in (self.axT, self.axS):
				ax.relim()
				ax.autoscale_view(scalex=False)
			of = f" / {self.total:.0f}" if math.isfinite(self.total) else ""
			self.axT.set_title(f"live: {segment_name(r['cycle'], self.n_cycles)}, t = {r['t_s']:.0f}{of} s,"
							   f"  I {r['I_set_A'] * 1e9:+.0f} nA,  piezo ~{r['V_piezo_est_V']:.1f} V,"
							   f"  strain {r['V_strain_V'] * 1e3:.5f} mV"
							   + (f",  T setup {r['T_setup_C']:.2f} °C" if self.yocto else ""),
							   fontsize=10, pad=22)
			self.fig.canvas.draw_idle()
		self._guard(fn)

	def finish(self, title):
		# keep the window open (blocking) until it is closed
		def fn():
			self.axT.set_title(title, fontsize=10, pad=22)
			self.fig.canvas.draw_idle()
			print("[live] close the plot window to exit")
			plt.show()
		self._guard(fn)


def wait_until(t_abs, live):
	# sleep until perf_counter() reaches t_abs; keep the live plot responsive while there is time
	while True:
		dt = t_abs - time.perf_counter()
		if dt <= 0:
			return
		if live is not None and live.ok and dt > LIVE_GUARD_S:
			live.pump()
			time.sleep(max(0.0, min(LIVE_SLICE_S, t_abs - time.perf_counter() - LIVE_GUARD_S)))
		else:
			time.sleep(dt)


def run_cycles(src, nvm, yoctos, args, writer, fh, live=None, sql=None):
	# args.rest at 0 A, args.cycles cycles back to back (0: until Ctrl-C), args.rest at 0 A; read every
	# args.interval s throughout. Ctrl-C ends it early
	rows, events = [], []
	cycles = []			# per cycle: measured up / flip / end (of the down ramp) times (s since t0)
	n_skipped = n_bad = 0
	interrupted = False
	n_set = args.cycles or math.inf
	t_cycle = 2 * args.phase + args.discharge
	t_cycles_end = args.rest + n_set * t_cycle - args.discharge		# planned; the steps are a few ms late each
	k = 0
	start_utc = None

	def next_event():
		# (time, current) of the next drive step, timed from the measured steps of this cycle: the
		# down ramp lasts as long as the up ramp, then args.discharge s at 0 A and the next cycle
		# (0 A after the last)
		if not cycles:
			return args.rest, args.current
		c = cycles[-1]
		last = len(cycles) >= n_set
		if c['flip'] is None:
			return c['up'] + args.phase, -args.current
		if c['end'] is None:
			return c['flip'] + (c['flip'] - c['up']), 0.0 if last or args.discharge else args.current
		if not last:
			return c['end'] + args.discharge, args.current
		return math.inf, None

	try:
		t0 = time.perf_counter()			# the 6220 is already at 0 A
		start_utc = datetime.now(timezone.utc)
		events.append((0.0, 0.0))
		print(f"[drive] 0 A from t = 0 s  ({start_utc.isoformat()}); cycles from t = {args.rest:g} s,"
			  + (f" rest at 0 A from t ~ {t_cycles_end:g} s, end at t ~ {t_cycles_end + args.rest:g} s"
				 if args.cycles else " until Ctrl-C"))
		while True:
			t_event, I = next_event()
			t_tick = k * args.interval
			if t_event == math.inf and t_tick >= cycles[-1]['end'] + args.rest:
				break

			if t_event <= t_tick + STEP_GUARD_S:
				# drive step first, so the reads of a tick never delay it
				wait_until(t0 + t_event, live)
				src.set_current(I)
				t = time.perf_counter() - t0
				events.append((t, I))
				if cycles and cycles[-1]['flip'] is not None and cycles[-1]['end'] is None:
					cycles[-1]['end'] = t			# 0 A (discharge, or after the last), or +I of the next cycle
				if I > 0:
					cycles.append(dict(up=t, flip=None, end=None))
				elif I < 0:
					cycles[-1]['flip'] = t
				what = " (discharge)" if I == 0 and len(cycles) < n_set else ""
				print(f"[drive] {segment_name(len(cycles), args.cycles)}: {I * 1e9:+g} nA{what} at t = {t:.2f} s,"
					  f" piezo ~{float(piezo_voltage(t, events, args.cap)):.2f} V")
				if live is not None:
					live.mark(t, I)
				continue

			wait_until(t0 + t_tick, live)
			env, bad = read_yoctos(yoctos) if yoctos else ([math.nan] * 6, 0)	# --no-yocto: T, H, P of both NaN
			n_bad += bad
			a = time.perf_counter()
			v = nvm.read()
			t = 0.5 * (a + time.perf_counter()) - t0
			done = len(cycles) == n_set and cycles[-1]['end'] is not None
			row = dict(zip(COLUMNS, [t, len(cycles) + done, events[-1][1], float(piezo_voltage(t, events, args.cap)),
									 v] + env))
			rows.append(row)
			writer.writerow([str(row[c]) if c == 'cycle' else f"{row[c]:.9e}" for c in COLUMNS])
			fh.flush()
			if sql is not None:
				sql.put(start_utc + timedelta(seconds=t), row)
			if live is not None:
				live.update(rows)
			if len(rows) % PRINT_EVERY == 1:
				print(f"[{t:7.1f} s, {segment_name(row['cycle'], args.cycles)}] I {row['I_set_A'] * 1e9:+.0f} nA,"
					  f" piezo ~{row['V_piezo_est_V']:5.2f} V, strain {v * 1e3:.5f} mV,"
					  f" T setup {row['T_setup_C']:.2f} C, T room {row['T_room_C']:.2f} C")

			k_next = max(k + 1, math.ceil((time.perf_counter() - t0) / args.interval))
			n_skipped += k_next - k - 1
			k = k_next
	except KeyboardInterrupt:
		interrupted = True
		if cycles:
			print("\n[WARN] interrupted -- the piezo is left charged; discharge it before the next run")
		else:
			print("\n[WARN] interrupted during the rest before the cycles -- the piezo was not driven")
	return dict(rows=rows, events=events, cycles=cycles, n_cycles=args.cycles, n_skipped=n_skipped, n_bad=n_bad,
				interrupted=interrupted, start_utc=start_utc)


def analyse(run, cap):
	col = {c: np.array([r[c] for r in run['rows']]) for c in COLUMNS}
	t, Vs = col['t_s'], col['V_strain_V']
	nan = float('nan')

	def slope(m):
		# strain gauge readout vs setpoint piezo voltage (V/V)
		return np.polyfit(col['V_piezo_est_V'][m], Vs[m], 1)[0] if m.sum() >= 3 else nan

	def drift(m):
		# straight-line fit of the strain against time at 0 A: rate (V/s) and mean (V)
		if m.sum() < 3:
			return dict(rate=nan, mean=nan, n=int(m.sum()))
		return dict(rate=np.polyfit(t[m], Vs[m], 1)[0], mean=Vs[m].mean(), n=int(m.sum()))

	per = []
	for i, c in enumerate(run['cycles'], start=1):
		m = col['cycle'] == i
		if not m.any():
			continue
		tf = c['flip'] if c['flip'] is not None else math.inf
		tz = c['end'] if c['end'] is not None else math.inf
		ti, vi = t[m], Vs[m]
		per.append(dict(
			cycle=i,
			up_s=tf - c['up'] if c['flip'] is not None else nan,
			down_s=tz - tf if c['end'] is not None else nan,
			V_start_est_V=float(piezo_voltage(c['up'], run['events'], cap)),
			V_peak_est_V=float(piezo_voltage(min(tf, ti[-1]), run['events'], cap)),
			strain_start_V=vi[0],
			strain_flip_V=vi[np.argmin(np.abs(ti - tf))] if c['flip'] is not None else nan,
			strain_end_V=vi[-1],
			strain_slope_up_V_per_V=slope(m & (t < tf)),
			strain_slope_down_V_per_V=slope(m & (t >= tf) & (t < tz)),
			T_setup_mean_C=stats(col['T_setup_C'][m])['mean'],
			T_room_mean_C=stats(col['T_room_C'][m])['mean'],
		))

	res = dict(
		per=per,
		rest_before=drift(col['cycle'] == 0), rest_after=drift(col['cycle'] > (run['n_cycles'] or math.inf)),
		V_max_est=max((p['V_peak_est_V'] for p in per), default=nan),
		V_end_est=float(piezo_voltage(max(t[-1], run['events'][-1][0]), run['events'], cap)),
		strain_start=Vs[0], strain_end=Vs[-1],
		slope_up=stats([p['strain_slope_up_V_per_V'] for p in per]),
		slope_down=stats([p['strain_slope_down_V_per_V'] for p in per]),
		up_s=stats([p['up_s'] for p in per]), down_s=stats([p['down_s'] for p in per]),
		T_setup_C=stats(col['T_setup_C']), T_room_C=stats(col['T_room_C']),
	)
	return col, res


def save_png(path, col, run, res, info, name):
	fig, axT = plt.subplots(figsize=(13, 6.5))
	axS = axT.twinx()
	t_min = col['t_s'] / 60
	for n, c in enumerate(run['cycles']):
		up_end = c['flip'] if c['flip'] is not None else col['t_s'][-1]		# stopped during the up ramp
		axT.axvspan(c['up'] / 60, up_end / 60, color='0.92', zorder=0,
					label=f"+{info['I'] * 1e9:g} nA (up)" if n == 0 else None)
		if c['flip'] is not None:
			axT.axvline(c['flip'] / 60, color='0.4', lw=0.8, ls='--',
						label=f"-{info['I'] * 1e9:g} nA from here" if n == 0 else None)
		if c['end'] is not None and n == run['n_cycles'] - 1:
			axT.axvline(c['end'] / 60, color='0.4', lw=0.8, ls=':', label='0 A from here')
	axT.plot(t_min, col['T_setup_C'], color='tab:red', lw=1, label=f'T setup ({YOCTO_SETUP})')
	axT.plot(t_min, col['T_room_C'], color='tab:orange', lw=1, label=f'T room ({YOCTO_ROOM})')
	axS.plot(t_min, col['V_strain_V'] * 1e3, '.', color='tab:blue', ms=2, label='strain gauge (2182A)')
	axT.set_xlabel('time since start (min)')
	axT.set_ylabel('temperature (°C)', color='tab:red')
	axS.set_ylabel('strain gauge readout (mV)', color='tab:blue')
	axT.tick_params(axis='y', colors='tab:red')
	axS.tick_params(axis='y', colors='tab:blue')
	for ax in (axT, axS):
		ax.ticklabel_format(axis='y', useOffset=False)
	axT.grid(alpha=0.3)
	h1, l1 = axT.get_legend_handles_labels()
	h2, l2 = axS.get_legend_handles_labels()
	axT.legend(h1 + h2, l1 + l2, loc='lower center', bbox_to_anchor=(0.5, 1.0), ncol=3, fontsize=8.5, frameon=False)

	def trange(name):
		s = res[name]
		if not np.isfinite(s['mean']):
			return "not read"
		return f"{s['mean']:.2f} °C ({s['min']:.2f} .. {s['max']:.2f})"

	def slopes(key):
		return " ".join(f"{p[key] * 1e6:.3f}" for p in res['per'])

	su, sd = res['slope_up'], res['slope_down']
	rb, ra = res['rest_before'], res['rest_after']
	per_cycle = (f"  per cycle up (uV/V):   {slopes('strain_slope_up_V_per_V')}\n"
				 f"  per cycle down (uV/V): {slopes('strain_slope_down_V_per_V')}\n"
				 if len(res['per']) <= PER_CYCLE_MAX else "  per cycle: see the cycles CSV\n")
	text = (
		f"drive: {len(res['per'])} cycles of +{info['I'] * 1e9:g} nA for {res['up_s']['mean']:.2f} s,"
		f" -{info['I'] * 1e9:g} nA for {res['down_s']['mean']:.2f} s"
		+ (f", {info['discharge']:g} s at 0 A between cycles" if info['discharge'] else " back to back") +
		f", then 0 A  (6220 {info['range'] * 1e9:g} nA range, compliance {info['compliance']:g} V)\n"
		f"piezo setpoint (C = {info['cap'] * 1e6:g} uF): max {res['V_max_est']:.1f} V, end {res['V_end_est']:+.2f} V\n"
		f"strain vs piezo voltage, mean ± std over cycles: up {su['mean'] * 1e6:.3f} ± {su['std'] * 1e6:.3f} uV/V,"
		f"  down {sd['mean'] * 1e6:.3f} ± {sd['std'] * 1e6:.3f} uV/V\n"
		+ per_cycle +
		f"strain: start {res['strain_start'] * 1e3:.5f} mV, end {res['strain_end'] * 1e3:.5f} mV\n"
		f"rests at 0 A ({info['rest']:g} s): strain drift before {rb['rate'] * 1e6:+.4f} uV/s"
		f" (mean {rb['mean'] * 1e3:.5f} mV),  after {ra['rate'] * 1e6:+.4f} uV/s (mean {ra['mean'] * 1e3:.5f} mV)\n"
		f"T setup {trange('T_setup_C')},  T room {trange('T_room_C')}\n"
		f"readings every {info['interval']:g} s: {len(run['rows'])} ({run['n_skipped']} ticks skipped,"
		f" {run['n_bad']} invalid Yoctopuce reads);  2182A {info['nplc']:g} PLC;"
		f"  strain gauge supplied {info['supply']:g} V"
	)
	axT.text(0.0, -0.12, text, transform=axT.transAxes, va='top', ha='left', family='monospace',
			 fontsize=8.5, bbox=dict(boxstyle='round', facecolor='white'))
	title = f"Small piezo long-time calibration  {name}"
	if run['interrupted']:
		title += "  (INTERRUPTED)"
	axT.set_title(title, pad=40)
	fig.savefig(path, dpi=150, bbox_inches='tight')
	plt.close(fig)


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--current', type=float, default=DRIVE_I, help='ramp current (A)')
	ap.add_argument('--phase', type=float, default=PHASE_S, help='s per ramp direction')
	ap.add_argument('--cycles', type=int, default=N_CYCLES, help='cycles (2 x phase each) back to back; 0 = until Ctrl-C')
	ap.add_argument('--discharge', type=float, default=DISCHARGE_S,
					help='s at 0 A before each up ramp after the first (the experiment discharges ~1.1 s)')
	ap.add_argument('--v3', action='store_true',
					help='the small piezo drive of mossbauer_sc_general_v3.py: ' + ', '.join(f'--{k} {v:g}' for k, v in V3_SETTINGS.items()))
	ap.add_argument('--rest', type=float, default=REST_S, help='s of readings at 0 A before and after the cycles')
	ap.add_argument('--interval', type=float, default=INTERVAL_S, help='s between readings')
	ap.add_argument('--cap', type=float, default=PIEZO_CAPACITANCE_F, help='piezo capacitance (F)')
	ap.add_argument('--compliance', type=float, default=None,
					help=f'6220 voltage compliance (V); default {COMPLIANCE_MARGIN:g} x the peak, rounded up')
	ap.add_argument('--nplc', type=float, default=NVM_NPLC, help='2182A integration time (PLC)')
	ap.add_argument('--supply', type=float, required=True,
					help='strain gauge excitation (V) set on the supply; recorded only, not set')
	ap.add_argument('--piezo', default=PIEZO, help='piezo label in the file names (newpiezo / oldpiezo)')
	ap.add_argument('--no-live', action='store_true', help='no live plot window')
	ap.add_argument('--no-sql', action='store_true', help=f'do not write to the {SQL_DATABASE} database')
	ap.add_argument('--no-yocto', action='store_true', help='do not open the Yoctopuces (T, H, P not read)')
	args = ap.parse_args()
	if args.v3:
		for k, v in V3_SETTINGS.items():
			setattr(args, k, v)

	v_peak = args.current * args.phase / args.cap
	compliance = args.compliance if args.compliance is not None else math.ceil(round(COMPLIANCE_MARGIN * v_peak, 6))
	if args.cycles < 0:
		raise ValueError(f"--cycles {args.cycles} must be >= 0 (0 = until Ctrl-C)")
	if args.rest < 0 or args.discharge < 0:
		raise ValueError(f"--rest {args.rest:g} and --discharge {args.discharge:g} must be >= 0")
	if compliance < v_peak:
		raise ValueError(f"compliance {compliance:g} V is below the peak {v_peak:.1f} V: the top would"
						 f" clip and the down ramp would drive the piezo negative")
	if compliance > COMPLIANCE_MAX_V:
		raise ValueError(f"compliance {compliance:g} V exceeds the 6220 limit {COMPLIANCE_MAX_V} V")

	from mossbauer_control.instruments import K6220, keithley, Yoctopuce

	total = (2 * args.rest + args.cycles * (2 * args.phase + args.discharge) - args.discharge) if args.cycles else math.inf
	between = f", {args.discharge:g} s at 0 A" if args.discharge else ""
	print("NOTE: open-loop capacitor drive -- piezo must start discharged (~0 V)")
	print(f"NOTE: strain gauge is supplied {args.supply:g} V (set by hand on the supply)")
	if args.cycles:
		print(f"[drive] {args.rest:g} s at 0 A, then {args.cycles} cycles of +{args.current * 1e9:g} nA for {args.phase:g} s,"
			  f" -{args.current * 1e9:g} nA for {args.phase:g} s{between or ' back to back'}, then {args.rest:g} s at 0 A"
			  f" ({total / 60:g} min in all)")
	else:
		print(f"[drive] {args.rest:g} s at 0 A, then cycles of +{args.current * 1e9:g} nA for {args.phase:g} s,"
			  f" -{args.current * 1e9:g} nA for {args.phase:g} s{between or ' back to back'} UNTIL CTRL-C")
	print(f"[drive] C = {args.cap * 1e6:g} uF: 0 -> ~{v_peak:.1f} V and back each cycle, {v_peak / args.phase:.3f} V/s;"
		  f" the 6220 +I/-I mismatch is not corrected (0 A does not discharge the piezo) and adds up over the"
		  f" cycles (~0.1% = {0.001 * v_peak * 1e3:.0f} mV per cycle); compliance {compliance:g} V")
	print(f"[readout] {'2182A only (no Yoctopuces)' if args.no_yocto else '2182A + both Yoctopuces'} every {args.interval:g} s"
		  + (f" (~{total / args.interval:.0f} readings)" if args.cycles else ""))

	os.makedirs(DATA_DIR, exist_ok=True)
	stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
	base = os.path.join(DATA_DIR, run_name(stamp, args.piezo, total))		# planned duration
	readings_csv = f"{base}_readings.csv"
	print(f"[saved as] {os.path.basename(base)}_*  (piezo: {args.piezo})")

	sql = None
	if not args.no_sql:
		sql = SqlLog(os.path.basename(base))
		print(f"[sql] readings -> {SQL_DATABASE}.{SQL_TABLE}, summary -> {SQL_RUNS_TABLE} on {SQL_HOST}"
			  f" (run = {sql.run})")

	live = None
	if not args.no_live:
		try:
			live = LivePlot(args)
		except Exception as e:
			print(f"[live] no live plot ({e}) -- continuing without it")
			plt.switch_backend('Agg')

	src = nvm = None
	yoctos = []
	run = None
	try:
		src = K6220(gpib_address=K6220_GPIB)
		nvm = keithley(gpib_address=NVM_GPIB)
		for serial in () if args.no_yocto else (YOCTO_SETUP, YOCTO_ROOM):		# only Yoctopuce() claims the USB hub
			y = Yoctopuce(serial)
			yoctos.append(y)
			if y.measure()[0] < YOCTO_INVALID:
				raise RuntimeError(f"Yoctopuce {serial} is not responding (offline?)")

		nvm.set_voltage_mode()
		nvm.set_channel(1)
		nvm.read_rate(args.nplc)
		nvm.cont_operation(status='OFF')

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

		with open(readings_csv, 'w', newline='') as fh:
			w = csv.writer(fh)
			w.writerow(COLUMNS)
			run = run_cycles(src, nvm, yoctos, args, w, fh, live, sql)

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
		if nvm is not None:
			nvm.close()
		for y in yoctos:
			y.close()

	if run['rows']:
		# named by the planned duration while running; rename if the run stopped early
		actual = os.path.join(DATA_DIR, run_name(stamp, args.piezo, run['rows'][-1]['t_s']))
		if actual != base:
			os.rename(readings_csv, f"{actual}_readings.csv")
			base, readings_csv = actual, f"{actual}_readings.csv"
	print(f"[saved] {readings_csv}")
	if not run['rows']:
		return

	col, res = analyse(run, args.cap)
	print(f"[nvm] {len(run['rows'])} readings, {run['n_skipped']} ticks skipped, {run['n_bad']} invalid Yoctopuce reads")
	print(f"[result] piezo setpoint max {res['V_max_est']:.2f} V, end {res['V_end_est']:+.3f} V"
		  f" -- discharge the piezo before the next run")
	for p in res['per']:
		print(f"[result] cycle {p['cycle']}: up {p['up_s']:.2f} s, down {p['down_s']:.2f} s,"
			  f" piezo {p['V_start_est_V']:.2f} -> {p['V_peak_est_V']:.2f} V,"
			  f" strain vs piezo voltage up {p['strain_slope_up_V_per_V']:.4e}, down {p['strain_slope_down_V_per_V']:.4e} V/V,"
			  f" T setup {p['T_setup_mean_C']:.3f} C")
	su, sd = res['slope_up'], res['slope_down']
	print(f"[result] strain vs piezo voltage over {su['n']} cycles: up {su['mean']:.4e} +/- {su['std']:.1e},"
		  f" down {sd['mean']:.4e} +/- {sd['std']:.1e} V/V (mean +/- std)   (strain gauge supplied {args.supply:g} V)")
	for name in ('rest_before', 'rest_after'):
		s = res[name]
		print(f"[result] {name} (0 A): strain drift {s['rate']:+.3e} V/s, mean {s['mean']:.6e} V ({s['n']} readings)")
	for name in ('T_setup_C', 'T_room_C'):
		s = res[name]
		print(f"[result] {name} mean {s['mean']:.3f}, min {s['min']:.3f}, max {s['max']:.3f}")

	info = dict(I=args.current, cap=args.cap, compliance=compliance, range=src_range, interval=args.interval,
				nplc=args.nplc, supply=args.supply, rest=args.rest, discharge=args.discharge)
	png = f"{base}_plot.png"
	save_png(png, col, run, res, info, os.path.basename(base))

	cycles_csv = f"{base}_cycles.csv"
	if res['per']:			# none if stopped during the rest before the cycles
		with open(cycles_csv, 'w', newline='') as fh:
			w = csv.DictWriter(fh, fieldnames=['stamp'] + list(res['per'][0]))
			w.writeheader()
			for p in res['per']:
				w.writerow(dict(stamp=stamp, **p))
		print(f"[saved] {cycles_csv}")

	summary_csv = f"{base}_summary.csv"
	summary = dict(
		stamp=stamp, piezo=args.piezo, start_utc=run['start_utc'].isoformat(), interrupted=int(run['interrupted']),
		drive_I_A=args.current, phase_s=args.phase, discharge_s=args.discharge, cycles_set=args.cycles,
		cycles_done=len(res['per']),
		cap_F=args.cap, V_max_est_V=res['V_max_est'], V_end_est_V=res['V_end_est'],
		compliance_V=compliance, source_range_A=src_range, nplc=args.nplc, interval_s=args.interval,
		n_readings=len(run['rows']), n_skipped_ticks=run['n_skipped'], yoctos_read=int(not args.no_yocto),
		n_yocto_invalid=run['n_bad'],
		strain_gauge_supply_V=args.supply, strain_start_V=res['strain_start'], strain_end_V=res['strain_end'],
	)
	for key in ('slope_up', 'slope_down'):
		for stat in ('mean', 'std', 'n'):
			summary[f"strain_{key}_{stat}" + ('_V_per_V' if stat != 'n' else '')] = res[key][stat]
	summary['rest_s'] = args.rest
	for name in ('rest_before', 'rest_after'):
		summary[f"{name}_strain_drift_V_per_s"] = res[name]['rate']
		summary[f"{name}_strain_mean_V"] = res[name]['mean']
		summary[f"{name}_n"] = res[name]['n']
	for name in ('T_setup_C', 'T_room_C'):
		for stat in ('mean', 'min', 'max'):
			summary[f"{name}_{stat}"] = res[name][stat]
	with open(summary_csv, 'w', newline='') as fh:
		w = csv.DictWriter(fh, fieldnames=list(summary))
		w.writeheader()
		w.writerow(summary)

	print(f"[saved] {png}")
	print(f"[saved] {summary_csv}")
	if sql is not None:
		sql.put_run(run['start_utc'], dict(name=os.path.basename(base), **summary))
		sql.close()
	if live is not None:
		live.finish(f"{'INTERRUPTED' if run['interrupted'] else 'finished'}: {len(res['per'])} cycles,"
					f" {len(run['rows'])} readings  (saved {os.path.basename(png)})")


if __name__ == '__main__':
	main()
