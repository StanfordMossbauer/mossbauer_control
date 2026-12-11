"""
Piezo readout logger for Grafana (HORUS v2).

Reads the strain gauges of both piezos and writes every reading to MySQL, for the Grafana
dashboard "HORUS V2 piezo velocity" (grafana_piezo_velocity.json next to this script, written by
make_grafana_piezo_dashboard.py), and to a CSV. Drives nothing: the piezos are driven by whatever
else is running (K263 / 6220 for the small piezo, DS360 for the large one).

  small piezo (slow stage)  strain gauge -> Keithley 2182A (GPIB 6, ch 1), DC voltage
  large piezo (fast stage)  strain gauge -> SR860 lock-in (GPIB 4, A-B): R (V rms), phase and
                            reference frequency at the drive (DS360 sync -> SR860 REF IN)

Both Wheatstone bridges are supplied SUPPLY_V (4 V). The script does not set the supply --
--supply only records the value set by hand. Every INTERVAL_S (1 s): one 2182A reading
(NVM_NPLC) and one SR860 snapshot. Runs until Ctrl-C, or for --hours.

The values are raw, as in science_run1 (sp_strain; A, phi, f). The dashboard converts them in
the query, so the conversion applies to all logged data:
  small piezo  displacement x = V_small / (SMALL_FACTOR * supply); velocity = straight-line slope
               of x against time over each panel interval
  large piezo  displacement x_pp = 2 sqrt(2) R / (LARGE_FACTOR * supply) (peak to peak);
               peak velocity = 2 pi f * x_pp / 2
The progress lines here show the same conversion of the latest readings.

The SR860 is set up as in large_piezo_calibration.py (experiment_setup: external TTL reference,
A-B, DC, float, 100 mV input range) with a TC_S time constant; --no-lockin-setup leaves it as it is.

Outputs (data/): <run>_readings.csv   one row per reading, written as it goes
  <run> = <stamp>_piezos
MySQL (SQL_DATABASE on SQL_HOST, unless --no-sql; table created if missing):
                 SQL_TABLE   one row per reading: the CSV columns + TIME (UTC) + run
  The database must be reachable at the start; if it drops out during the run, rows are kept
  and retried, and anything still unwritten at the end is reported (the CSV has everything).

Instruments: Keithley 2182A (GPIB 6), SR860 (GPIB 4). At the end the 2182A is left reading
continuously; the SR860 keeps its settings.

Do NOT run while mossbauer_sc_general_v3.py, the small piezo calibrations (incl. cap_bridge; same
2182A) or large_piezo_calibration*.py (same SR860) are running.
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
from collections import deque
from datetime import datetime, timezone

import numpy as np

SUPPLY_V = 4.0					# V, excitation of both strain gauge bridges (set by hand)
SMALL_FACTOR = 0.12722			# mV/um/V, small piezo strain gauge: magnitude of the capacitance-bridge calibration
								# cap_bridge/data/20261203_194300_capcalib_12h (-0.12722 there, where > 0 = gap opens);
								# here > 0 = strain readout rising
LARGE_FACTOR = 0.09329			# mV/um/V, large piezo strain gauge (large piezo calibration)
INTERVAL_S = 1.0				# s between readings (experiment: data_recording_interval = 1)
NVM_NPLC = 5					# 2182A integration time (PLC), ~170 ms per reading with autozero
TC_S = 0.1						# s, SR860 time constant (20 periods at 200 Hz)
PRINT_EVERY = 60				# readings between progress lines; the small piezo velocity there is fitted over them

NVM_GPIB = 6					# 2182A reading the small piezo strain gauge (ch 1)
SR860_GPIB = 4					# lock-in reading the large piezo strain gauge (was 10 in the v3 scripts)

SQL_HOST, SQL_USER, SQL_PASSWORD = '192.168.2.2', 'writer', 'mossbauer_writer'	# as mossbauer_sc_general_v3.py
SQL_DATABASE = 'slowcontrol'
SQL_TABLE = 'piezo_readout'		# one row per reading
SQL_BATCH = 50					# max rows per INSERT
SQL_RETRY_S = 5					# s between reconnect attempts while the database is unreachable
SQL_FLUSH_S = 30				# s to wait at the end for rows not yet written

COLUMNS = ['t_s', 'supply_V', 'V_small_V', 'R_large_V', 'theta_large_deg', 'f_large_Hz']

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')


def small_um(V, supply):
	# small piezo strain gauge reading (V) -> displacement (um); > 0 = readout rising
	return V * 1e3 / (SMALL_FACTOR * supply)


def large_um_pp(R, supply):
	# lock-in R (V rms) of the large piezo strain gauge -> displacement, peak to peak (um)
	return 2 * math.sqrt(2) * R * 1e3 / (LARGE_FACTOR * supply)


def sql_value(v):
	# Python / numpy number or string -> what mysql.connector takes; NaN -> NULL
	if isinstance(v, (str, datetime)):
		return v
	if isinstance(v, numbers.Integral):
		return int(v)
	v = float(v)
	return v if math.isfinite(v) else None


class SqlLog:
	# MySQL copy of the readings. The rows are queued and written by a background thread, so a slow or
	# lost connection never delays a reading; rows that fail wait and are retried after a reconnect.
	# The CSV stays the complete local record.
	def __init__(self, run):
		import mysql.connector
		self.mysql, self.run = mysql.connector, run
		self.conn = self._connect()			# raises here, before the instruments are touched, if the database is unreachable
		cols = ', '.join(f"`{c}` DOUBLE" for c in COLUMNS)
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
		self.q.put([t_utc.replace(tzinfo=None), self.run] + [sql_value(row[c]) for c in COLUMNS])
		self.n_put += 1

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
				self.conn.cursor().executemany(self.insert, batch)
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
		print(f"[sql] {self.n_sent} rows written to {SQL_DATABASE}.{SQL_TABLE} (run {self.run})"
			  + (f"; {left} NOT written -- they are in the CSV" if left else ""))


def run_logger(nvm, lock_in, args, writer, fh, sql=None):
	# read both strain gauges every args.interval s until Ctrl-C or args.hours; returns the number of readings
	import pyvisa
	t0 = time.monotonic()
	end = t0 + args.hours * 3600 if args.hours else math.inf
	recent = deque(maxlen=PRINT_EVERY)		# (t_s, x_um) of the small piezo, for the velocity in the progress line
	n = 0
	next_t = t0
	try:
		while next_t < end:
			t_utc = datetime.now(timezone.utc)
			a = time.monotonic()
			try:
				V = nvm.read()
			except (pyvisa.errors.VisaIOError, ValueError) as e:
				print(f"  [WARN] 2182A read failed ({e})")
				V = math.nan
			t = 0.5 * (a + time.monotonic()) - t0
			try:
				R, theta, f = lock_in.read_all()
			except (pyvisa.errors.VisaIOError, ValueError) as e:
				print(f"  [WARN] SR860 read failed ({e})")
				R = theta = f = math.nan
			row = dict(zip(COLUMNS, [t, args.supply, V, R, theta, f]))
			writer.writerow([t_utc.isoformat()] + [f"{row[c]:.3f}" if c == 't_s' else f"{row[c]:.9e}" for c in COLUMNS])
			fh.flush()
			if sql is not None:
				sql.put(t_utc, row)
			n += 1
			if abs(V) < 1:						# not NaN, not a 2182A overflow (9.9e37)
				recent.append((t, small_um(V, args.supply)))
			if n % PRINT_EVERY == 1:
				v_small = np.polyfit(*zip(*recent), 1)[0] * 1e3 if len(recent) >= 3 else math.nan
				x_pp = large_um_pp(R, args.supply)
				print(f"  t={t:7.0f} s  small: {V * 1e3:+.5f} mV, {v_small:+.3f} nm/s (fit over {len(recent)} readings)"
					  f"  large: R {R * 1e6:.3f} uV rms, {theta:+.1f} deg, {f:.2f} Hz -> {x_pp:.4f} um pp,"
					  f" {math.pi * f * x_pp * 1e-3:.4f} mm/s peak")
			next_t += args.interval
			delay = next_t - time.monotonic()
			if delay > 0:
				time.sleep(delay)
			else:
				next_t = time.monotonic()	# fell behind; don't try to catch up
	except KeyboardInterrupt:
		print("[run] stopped (Ctrl-C)")
	return n


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--supply', type=float, default=SUPPLY_V,
					help='strain gauge bridge excitation (V) set on the supply; recorded only, not set')
	ap.add_argument('--interval', type=float, default=INTERVAL_S, help='s between readings')
	ap.add_argument('--nplc', type=float, default=NVM_NPLC, help='2182A integration time (PLC)')
	ap.add_argument('--tc', type=float, default=TC_S, help='SR860 time constant (s; snaps to the nearest setting)')
	ap.add_argument('--no-lockin-setup', action='store_true', help='leave the SR860 settings as they are')
	ap.add_argument('--hours', type=float, default=0, help='run time (h); 0 = until Ctrl-C')
	ap.add_argument('--no-sql', action='store_true', help=f'do not write to the {SQL_DATABASE} database')
	args = ap.parse_args()
	if args.supply <= 0:
		raise SystemExit("[ERROR] --supply must be above 0 V")

	import pyvisa
	from mossbauer_control.instruments import keithley, SRS860

	visible = pyvisa.ResourceManager().list_resources()
	for what, addr in (('small piezo nanovoltmeter (2182A)', NVM_GPIB), ('large piezo lock-in (SR860)', SR860_GPIB)):
		if not any(r.startswith('GPIB') and f"::{addr}::" in r for r in visible):
			raise SystemExit(f"[ERROR] {what} GPIB::{addr} not visible to VISA (found {visible}). "
							 "Check the USB-GPIB adapter / GPIB cable chain.")

	os.makedirs(DATA_DIR, exist_ok=True)
	run = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_piezos"
	readings_csv = os.path.join(DATA_DIR, f"{run}_readings.csv")

	sql = None
	if not args.no_sql:
		sql = SqlLog(run)
		print(f"[sql] readings -> {SQL_DATABASE}.{SQL_TABLE} on {SQL_HOST} (run = {run})")

	nvm = lock_in = None
	n = 0
	try:
		nvm = keithley(gpib_address=NVM_GPIB)
		lock_in = SRS860(gpib_address=SR860_GPIB)

		nvm.set_voltage_mode()
		nvm.set_channel(1)
		nvm.read_rate(args.nplc)
		nvm.cont_operation(status='OFF')
		if not args.no_lockin_setup:
			lock_in.experiment_setup()			# ext TTL ref, A-B, DC, float, 100 mV input range
			tc = lock_in.set_time_constant(args.tc)		# snaps to the nearest SR860 setting
			print(f"[lock-in] set up as in large_piezo_calibration.py, time constant {tc:g} s; settling ...")
			time.sleep(max(3.0, 10 * tc))
		print(f"[readout] 2182A ({args.nplc:g} PLC) + SR860 every {args.interval:g} s, strain gauges supplied"
			  f" {args.supply:g} V, " + (f"for {args.hours:g} h" if args.hours else "until Ctrl-C"))
		print(f"[run] {run}")

		with open(readings_csv, 'w', newline='') as fh:
			w = csv.writer(fh)
			w.writerow(['time_utc'] + COLUMNS)
			n = run_logger(nvm, lock_in, args, w, fh, sql)

	finally:
		if nvm is not None:
			nvm.cont_operation(status='ON')		# 2182A back to continuous readings
			nvm.close()
		if lock_in is not None:
			lock_in.close()
		if sql is not None:
			sql.close()

	print(f"[saved] {readings_csv} ({n} readings)")


if __name__ == '__main__':
	main()
