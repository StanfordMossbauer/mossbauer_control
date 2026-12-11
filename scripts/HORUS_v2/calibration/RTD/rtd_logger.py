"""
RTD logger for Grafana (HORUS v2).

Reads the absolute and differential RTDs the way mossbauer_sc_general_v3.py does
(rtd_flip_and_poll_thread) and writes every reading to MySQL, for the Grafana dashboard
"HORUS V2 RTD calibration" (grafana_rtd_calib.json next to this script), and to a CSV.

Wiring (shared supply): the DC205 powers both bridges; the 2182A reads ch 1 = rtd_diff and
ch 2 = rtd_abs. The DC205 is held at +VOLTAGE and -VOLTAGE (2 V) in turn, flipped every
FLIP_S (20 s) as in the experiment, so thermal-EMF offsets cancel over a +/- pair. No reading
is taken for SETTLE_S (1.6 s, as in the experiment) after a flip.

Every INTERVAL_S (1 s): both 2182A channels, and T, H, P of both Yoctopuces (--no-yocto: not
read, NULL in SQL). A Yoctopuce that is not plugged in at the start, or is unplugged during the
run, is NULL and is looked for again every YOCTO_RETRY_S (30 s): plugging it in is enough, no
restart needed. Runs until Ctrl-C, or for --hours.

The values are raw voltages, as in science_run1. The dashboard divides each reading by the DC205
setpoint, which removes the sign flips, and converts to the plate temperature T_A and to T_C - T_D
in the query (formulas and bridge constants in rtd_temperature.py; write-up in
temperature_conversion.md), so the conversion applies to all logged data. The progress lines here
show the same conversion of single readings. (The 2182A offset, ~0.1 uV, adds ~+/-0.5% to
rtd_diff / V, alternating with the flips; it cancels over a +/- pair.)

Outputs (data/): <run>_readings.csv   one row per reading, written as it goes
  <run> = <stamp>_rtdcalib
MySQL (SQL_DATABASE on SQL_HOST, unless --no-sql; table created if missing):
                 SQL_TABLE   one row per reading: the CSV columns + TIME (UTC) + run
  The database must be reachable at the start; if it drops out during the run, rows are kept
  and retried, and anything still unwritten at the end is reported (the CSV has everything).

Instruments: DC205 (ASRL9 since Dec 2026; --dc205 if its USB-serial adapter gets another COM
number), Keithley 2182A (GPIB 7), Yoctopuce METEOMK2-2F75D7 (setup) and METEOMK2-2F75B1 (room), USB.
At the end the DC205 is left at +VOLTAGE with the output on, the 2182A reading ch 1 continuously.

Do NOT run while mossbauer_sc_general_v3.py is running (same DC205, 2182A and Yoctopuces).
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
from datetime import datetime, timezone

from rtd_temperature import abs_T, diff_dT

VOLTAGE = 2.0					# V, DC205 magnitude (experiment: rtd_voltage_set = 2)
FLIP_S = 20						# s between polarity flips (experiment: rtd_switch_interval = 20)
SETTLE_S = 1.6					# s without readings after a flip (experiment: settle_s = 1.6)
INTERVAL_S = 1.0				# s between readings (experiment: data_recording_interval = 1)
VMAX = 6.0						# refuse larger DC205 voltages (self-heating)
PRINT_EVERY = 60				# readings between progress lines

DC205_ADDRESS = 'ASRL9::INSTR'	# COM9 (Prolific USB-serial adapter); was ASRL6 before Dec 2026
NVM_GPIB = 7					# 2182A: ch 1 rtd_diff, ch 2 rtd_abs
YOCTO_SETUP = 'METEOMK2-2F75D7'	# T/H/P; replaces METEOMK2-2377A2 (broken, Dec 2026) of mossbauer_sc_general_v3.py
YOCTO_ROOM = 'METEOMK2-2F75B1'	# T_room/H_room/P_room
YOCTO_INVALID = -1e300			# Yoctopuce returns -DBL_MAX when a sensor is offline
YOCTO_RETRY_S = 30				# s between looks for a Yoctopuce that is missing (not plugged in, or unplugged)

SQL_HOST, SQL_USER, SQL_PASSWORD = '192.168.2.2', 'writer', 'mossbauer_writer'	# as mossbauer_sc_general_v3.py
SQL_DATABASE = 'slowcontrol'
SQL_TABLE = 'rtd_calib'			# one row per reading
SQL_BATCH = 50					# max rows per INSERT
SQL_RETRY_S = 5					# s between reconnect attempts while the database is unreachable
SQL_FLUSH_S = 30				# s to wait at the end for rows not yet written

COLUMNS = ['t_s', 'V_dc205_V', 'rtd_diff_V', 'rtd_abs_V',
		   'T_setup_C', 'H_setup', 'P_setup', 'T_room_C', 'H_room', 'P_room']

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')


class Yoctos:
	# The Yoctopuces (T, H, P each). One that is not plugged in at the start, or is unplugged during the run, reads NaN
	# and is looked for again every YOCTO_RETRY_S, so it is picked up as soon as it is plugged in.
	def __init__(self, serials):
		self.serials = serials
		self.dev = [None] * len(serials)	# None: missing
		self.n_bad = 0						# invalid readings from a connected module
		self.next_look = 0.0
		self.look(first=True)

	def look(self, first=False):
		# open the missing Yoctopuces that are plugged in now
		from yoctopuce.yocto_api import YAPI, YRefParam
		from mossbauer_control.instruments import Yoctopuce
		YAPI.UpdateDeviceList(YRefParam())		# notice modules plugged in since the last look
		for i, serial in enumerate(self.serials):
			if self.dev[i] is not None:
				continue
			try:
				y = Yoctopuce(serial)			# raises "Device not found" if it is not plugged in
				if y.measure()[0] < YOCTO_INVALID:
					raise RuntimeError("not responding")
			except Exception as e:
				if first:
					print(f"[WARN] Yoctopuce {serial} not available ({e}); its T, H, P are NULL until it is plugged in"
						  f" (looked for every {YOCTO_RETRY_S:g} s)")
				continue
			self.dev[i] = y
			if not first:
				print(f"[yocto] {serial} found; its T, H, P are logged from now on")
		self.next_look = time.monotonic() + YOCTO_RETRY_S

	def read(self):
		# [T, H, P] of each Yoctopuce in turn; NaN for a missing one or an invalid reading
		if None in self.dev and time.monotonic() >= self.next_look:
			self.look()
		env = []
		for i, y in enumerate(self.dev):
			T = H = P = math.nan
			if y is not None:
				try:
					T, H, P = y.measure()
				except Exception as e:			# unplugged: "Device not found"
					print(f"[WARN] Yoctopuce {self.serials[i]} lost ({e}); its T, H, P are NULL until it is back")
					self.dev[i] = None
					self.next_look = time.monotonic() + YOCTO_RETRY_S
				else:
					if T < YOCTO_INVALID:
						T = H = P = math.nan
						self.n_bad += 1
			env += [T, H, P]
		return env

	def n_found(self):
		return sum(y is not None for y in self.dev)

	def close(self):
		for y in self.dev:
			if y is not None:
				y.close()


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
	# lost connection never delays a reading or a flip; rows that fail wait and are retried after a
	# reconnect. The CSV stays the complete local record.
	def __init__(self, run):
		import mysql.connector
		self.mysql, self.run = mysql.connector, run
		self.conn = self._connect()			# raises here, before the DC205 is touched, if the database is unreachable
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


def run_logger(supply, nvm, yoctos, args, writer, fh, sql=None):
	# flip the DC205 every args.flip s and read every args.interval s until Ctrl-C or args.hours; returns the
	# number of readings
	import pyvisa
	t0 = time.monotonic()
	V = args.voltage
	supply.set_voltage(V)
	next_flip = t0 + args.flip
	settle_until = t0 + SETTLE_S
	end = t0 + args.hours * 3600 if args.hours else math.inf
	n = 0
	next_t = t0
	try:
		while next_t < end:
			now = time.monotonic()
			if now >= next_flip:
				V = -V
				supply.set_voltage(V)
				next_flip += args.flip
				settle_until = now + SETTLE_S
			if now >= settle_until:
				t_utc = datetime.now(timezone.utc)
				try:
					diff, ab = nvm.measure_both_v2()
				except (pyvisa.errors.VisaIOError, ValueError) as e:
					print(f"  [WARN] 2182A read failed ({e})")
					diff = ab = float('nan')
				env = yoctos.read() if yoctos else [math.nan] * 6		# --no-yocto: T, H, P NaN
				row = dict(zip(COLUMNS, [now - t0, V, diff, ab] + env))
				writer.writerow([t_utc.isoformat()] + [f"{row[c]:.9e}" if c != 't_s' else f"{row[c]:.3f}" for c in COLUMNS])
				fh.flush()
				if sql is not None:
					sql.put(t_utc, row)
				n += 1
				if n % PRINT_EVERY == 1:
					T_A = abs_T(ab / V)
					print(f"  t={row['t_s']:7.0f} s  {V:+g} V  rtd_diff={diff:+.4e}  rtd_abs={ab:+.4e}"
						  f"  T_A {T_A + 273.15:.3f} K, T_C-T_D {diff_dT(diff / V, T_A) * 1e3:+.1f} mK"
						  + (f"  T setup {row['T_setup_C']:.2f} C, room {row['T_room_C']:.2f} C" if yoctos else ""))
			next_t += args.interval
			delay = next_t - time.monotonic()
			if delay > 0:
				time.sleep(delay)
			else:
				next_t = time.monotonic()	# fell behind; don't try to catch up
	except KeyboardInterrupt:
		print("[run] stopped (Ctrl-C)")
	if yoctos and yoctos.n_bad:
		print(f"  [WARN] {yoctos.n_bad} invalid Yoctopuce reads (NULL in SQL)")
	return n


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--voltage', type=float, default=VOLTAGE, help='DC205 magnitude (V), flipped +/-')
	ap.add_argument('--flip', type=float, default=FLIP_S, help='s between polarity flips')
	ap.add_argument('--interval', type=float, default=INTERVAL_S, help='s between readings')
	ap.add_argument('--hours', type=float, default=0, help='run time (h); 0 = until Ctrl-C')
	ap.add_argument('--dc205', default=DC205_ADDRESS,
					help='VISA address of the DC205 (its USB-serial adapter gets a new COM number in another USB port)')
	ap.add_argument('--no-yocto', action='store_true', help='do not open the Yoctopuces (T, H, P not read)')
	ap.add_argument('--no-sql', action='store_true', help=f'do not write to the {SQL_DATABASE} database')
	args = ap.parse_args()
	if not 0 < args.voltage <= VMAX:
		raise SystemExit(f"[ERROR] --voltage must be above 0 and at most {VMAX:g} V")
	if args.flip < SETTLE_S + args.interval:
		raise SystemExit(f"[ERROR] --flip must be at least the settle time ({SETTLE_S:g} s) plus one --interval")

	import pyvisa
	from mossbauer_control.instruments import keithley, dc205

	visible = pyvisa.ResourceManager().list_resources()
	if not any(r.startswith('GPIB') and f"::{NVM_GPIB}::" in r for r in visible):
		raise SystemExit(f"[ERROR] RTD nanovoltmeter GPIB::{NVM_GPIB} not visible to VISA (found {visible}). "
						 "Check the USB-GPIB adapter / GPIB cable chain.")
	if args.dc205 not in visible:
		raise SystemExit(f"[ERROR] DC205 port {args.dc205} not visible to VISA (found {visible}). "
						 "Check that its USB-serial adapter (Prolific) is plugged in, or pass --dc205 with its new address.")

	os.makedirs(DATA_DIR, exist_ok=True)
	run = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_rtdcalib"
	readings_csv = os.path.join(DATA_DIR, f"{run}_readings.csv")

	sql = None
	if not args.no_sql:
		sql = SqlLog(run)
		print(f"[sql] readings -> {SQL_DATABASE}.{SQL_TABLE} on {SQL_HOST} (run = {run})")

	supply = nvm = yoctos = None
	n = 0
	try:
		try:
			supply = dc205(address=args.dc205)
		except pyvisa.errors.VisaIOError as e:
			raise SystemExit(f"[ERROR] cannot open the DC205 on {args.dc205} ({e}). "
							 "Is mossbauer_sc_general_v3.py or another program still using it?")
		try:
			if int(supply.query('RNGE?')) == 0 and args.voltage > 1:
				raise SystemExit("[ERROR] DC205 is on the 1 V range; switch it to 10 V first")
		except ValueError:
			print("[WARN] could not read the DC205 range")
		nvm = keithley(gpib_address=NVM_GPIB)
		if not args.no_yocto:
			yoctos = Yoctos((YOCTO_SETUP, YOCTO_ROOM))		# only Yoctopuce() claims the USB hub
		n_yocto = yoctos.n_found() if yoctos else 0

		supply.experiment_setup(V=args.voltage)		# output on
		nvm.experiment_thermo_setup()
		print(f"[drive] DC205 +/-{args.voltage:g} V, flipped every {args.flip:g} s; readings every {args.interval:g} s "
			  f"(2182A + {n_yocto} Yoctopuce{'' if n_yocto == 1 else 's'}), "
			  + (f"for {args.hours:g} h" if args.hours else "until Ctrl-C"))
		print(f"[run] {run}")

		with open(readings_csv, 'w', newline='') as fh:
			w = csv.writer(fh)
			w.writerow(['time_utc'] + COLUMNS)
			n = run_logger(supply, nvm, yoctos, args, w, fh, sql)

	finally:
		if supply is not None:
			supply.set_voltage(args.voltage)
			print(f"[drive] DC205 left at +{args.voltage:g} V, output on")
			supply.close()
		if nvm is not None:
			nvm.experiment_thermo_setup()		# 2182A back to continuous readings on ch 1
			nvm.close()
		if yoctos is not None:
			yoctos.close()
		if sql is not None:
			sql.close()

	print(f"[saved] {readings_csv} ({n} readings)")


if __name__ == '__main__':
	main()
