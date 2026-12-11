"""
Writes grafana_piezo_velocity.json (Grafana dashboard "HORUS V2 piezo velocity", table
slowcontrol.piezo_readout written by piezo_logger.py). The displacement and velocity panels convert
the raw strain gauge readings in the query, with the factors of piezo_logger.py; after changing
those, run this and re-import the JSON (Dashboards > New > Import, same uid: overwrite).

  python make_grafana_piezo_dashboard.py
"""
import json
import math
import os

from piezo_logger import SMALL_FACTOR, LARGE_FACTOR, SUPPLY_V, INTERVAL_S, SQL_TABLE

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'grafana_piezo_velocity.json')

DS = {"type": "mysql", "uid": "${DS_MYSQL}"}
TABLE = f"`slowcontrol`.`{SQL_TABLE}`"
# the MySQL server runs in PST, TIME is UTC: compare with the epoch, not $__timeFilter
WHERE = ("WHERE `TIME` BETWEEN TIMESTAMPADD(SECOND, $__unixEpochFrom(), '1970-01-01') "
		 "AND TIMESTAMPADD(SECOND, $__unixEpochTo(), '1970-01-01')")
BIN = "FLOOR(`t_s` * 1000 / $__interval_ms)"
GROUP = f"GROUP BY `run`, {BIN}"
SMALL_OK = "AND ABS(`V_small_V`) < 1"						# 9.9e37 = 2182A overflow
LARGE_OK = "AND `R_large_V` >= 0 AND `f_large_Hz` > 0"
X_SMALL = f"`V_small_V` * 1e3 / ({SMALL_FACTOR:g} * `supply_V`)"						# um, > 0 = readout rising
X_LARGE = f"2 * SQRT(2) * `R_large_V` * 1e3 / ({LARGE_FACTOR:g} * `supply_V`)"		# um peak to peak
V_LARGE = f"PI() * `f_large_Hz` * {X_LARGE} * 1e-3"									# mm/s peak
SLOPE = "(AVG(t * x) - AVG(t) * AVG(x)) / NULLIF(AVG(t * t) - AVG(t) * AVG(t), 0)"		# least squares, x against t
FIT_S = 60				# s of the newest readings the "Latest reading" panel fits the small piezo velocity over

CONSTANTS = (f"Constants (piezo_logger.py): small piezo {SMALL_FACTOR:g} mV/um/V, large piezo {LARGE_FACTOR:g} mV/um/V, "
			 f"times the logged bridge supply ({SUPPLY_V:g} V).")
SEE = "Conversion: see the text panel \"How the readouts become velocities\". "

# worked examples for the text panel
K_SMALL = SMALL_FACTOR * SUPPLY_V				# mV/um at the supply
K_LARGE = LARGE_FACTOR * SUPPLY_V
STRAIN_PER_V = 18.54e-6							# V/V, small piezo strain readout vs piezo voltage (run 20261130_111644_newpiezo24)
C_SMALL = 0.65e-6								# F, small piezo capacitance
V_19 = STRAIN_PER_V * 19e-9 / C_SMALL / (K_SMALL * 1e-3) * 1e9		# nm/s at +-19 nA (experiment)
V_100 = STRAIN_PER_V * 100e-9 / C_SMALL / (K_SMALL * 1e-3) * 1e9	# nm/s at +-100 nA (calibrations)
R_EX = 0.4627e-3								# V rms, lock-in R at 20 Vpp, 10 Hz (large_piezo_calibration, 13 Nov)
XPP_EX = 2 * math.sqrt(2) * R_EX * 1e3 / K_LARGE

CONVERSION = f"""### How the readouts become velocities

Both strain gauges are Wheatstone bridges supplied **{SUPPLY_V:g} V**. Their readout scales with that supply, so every \
reading is divided by the supply logged with it (piezo_logger.py --supply), times the calibration factor in mV/µm/V.

#### Small piezo (slow stage): Keithley 2182A, ch 1

1. Displacement: x = V_small / (k_small · supply), k_small = **{SMALL_FACTOR:g} mV/µm/V** \
→ {K_SMALL:.4f} mV/µm at {SUPPLY_V:g} V.
2. Velocity: least-squares slope of x against time over each panel interval (at least 10 s; the panel's \
Query options set it). An interval that spans a drive flip gives a value in between.

Positive = strain readout rising, i.e. piezo voltage rising. k_small is the magnitude of the capacitance-bridge \
calibration (cap_bridge, 12 h run 3 Dec: −{SMALL_FACTOR:g} mV/µm/V, sign there: > 0 = gap opens).

The displacement panel shows x relative to the first reading in the time range: the bridge offset (a few mV) \
has no meaning as a position.

Example: the 6220 drive at ±100 nA (0.65 µF) ramps the piezo at 0.154 V/s; the strain readout moves \
{STRAIN_PER_V * 1e6:.2f} µV per V → **±{V_100:.2f} nm/s**. The experiment's ±19 nA → ±{V_19:.2f} nm/s.

#### Large piezo (fast stage): SR860 lock-in, R at the drive frequency

1. Strain amplitude: the lock-in R is rms, so peak to peak = 2√2 · R.
2. Displacement amplitude: x_pp = 2√2 · R / (k_large · supply), k_large = **{LARGE_FACTOR:g} mV/µm/V** \
→ {K_LARGE:.4f} mV/µm at {SUPPLY_V:g} V.
3. Peak velocity of the sine: v_peak = 2π f · x_pp / 2 = π f x_pp, f = lock-in reference frequency.

Example (13 Nov, 20 Vpp at 10 Hz): R = {R_EX * 1e3:.4f} mV rms → x_pp = {XPP_EX:.3f} µm → \
v_peak = {math.pi * 10 * XPP_EX * 1e-3:.3f} mm/s at 10 Hz, or {math.pi * 200 * XPP_EX * 1e-3:.2f} mm/s at 200 Hz \
for the same amplitude.

With the drive off, R is the noise floor (a few µV) and f is not meaningful; rows with f ≤ 0 are left out.

#### Constants (piezo_logger.py)

| bridge supply | k_small | k_large | readings |
|---|---|---|---|
| {SUPPLY_V:g} V (logged per row) | {SMALL_FACTOR:g} mV/µm/V | {LARGE_FACTOR:g} mV/µm/V | every {INTERVAL_S:g} s |

Logger: piezo_logger.py. This dashboard: make_grafana_piezo_dashboard.py (both in \
scripts/HORUS_v2/calibration/piezos).
"""


def field(name, props):
	return {"matcher": {"id": "byName", "options": name}, "properties": [{"id": k, "value": v} for k, v in props.items()]}


def ts(pid, title, desc, pos, unit, sql, fixed, decimals=None, interval="1s"):
	# one query, one series in one color
	d = {"unit": unit, "color": {"mode": "fixed", "fixedColor": fixed},
		 "custom": {"lineWidth": 2, "fillOpacity": 0, "showPoints": "never", "spanNulls": False,
					"insertNulls": 600000, "lineInterpolation": "linear"}}
	if decimals is not None:
		d["decimals"] = decimals
	return {"id": pid, "type": "timeseries", "title": title, "description": desc, "datasource": DS,
			"interval": interval, "gridPos": dict(zip("xywh", pos)),
			"fieldConfig": {"defaults": d, "overrides": []},
			"options": {"legend": {"showLegend": False, "displayMode": "list", "placement": "bottom", "calcs": []},
						"tooltip": {"mode": "multi", "sort": "none"}},
			"targets": [{"refId": "A", "datasource": DS, "editorMode": "code", "format": "time_series",
						 "rawQuery": True, "rawSql": sql}]}


def text(pid, title, pos, content):
	return {"id": pid, "type": "text", "title": title, "gridPos": dict(zip("xywh", pos)),
			"options": {"mode": "markdown", "content": content}}


def mean(expr, name, ok):
	# expr averaged over the panel resolution
	return f"SELECT MIN(`TIME`) AS time, AVG({expr}) AS \"{name}\"\nFROM {TABLE} r\n{WHERE} {ok}\n{GROUP}\nORDER BY time"


# one color per piezo: small blue, large orange
SMALL, LARGE = "blue", "orange"
V_SMALL, X_SMALL_N, V_LARGE_N, X_LARGE_N = "velocity", "displacement", "peak velocity", "displacement (pp)"

SQL_V_SMALL = (f"SELECT MIN(time) AS time, {SLOPE} * 1e3 AS \"{V_SMALL}\"\nFROM (\n"
			   f"  SELECT `TIME` AS time, `run`, {BIN} AS b, `t_s` - {BIN} * $__interval_ms / 1000 AS t, {X_SMALL} AS x\n"
			   f"  FROM {TABLE} r\n  {WHERE} {SMALL_OK}\n ) d\n"
			   f"GROUP BY `run`, b\nHAVING COUNT(*) >= 3\nORDER BY time")
SQL_X_SMALL = (f"SELECT MIN(`TIME`) AS time, AVG({X_SMALL}) - MIN(x0.v) AS \"{X_SMALL_N}\"\n"
			   f"FROM {TABLE} r,\n (SELECT {X_SMALL} AS v FROM {TABLE} r0\n  {WHERE} {SMALL_OK}\n  ORDER BY `TIME` LIMIT 1) x0\n"
			   f"{WHERE} {SMALL_OK}\n{GROUP}\nORDER BY time")
# newest row, and the small piezo velocity fitted over the FIT_S s before it (same run)
SQL_LATEST = (f"SELECT g.time, g.run, g.small AS \"small: strain gauge\", fit.v AS \"small: velocity\",\n"
			  f" g.R AS \"large: lock-in R\", g.theta AS \"large: phase\", g.f AS \"large: frequency\",\n"
			  f" g.xpp AS \"large: {X_LARGE_N}\", g.vpk AS \"large: {V_LARGE_N}\"\nFROM (\n"
			  f"  SELECT `TIME` AS time, `run`, `V_small_V` * 1e3 AS small, `R_large_V` * 1e6 AS R,"
			  f" `theta_large_deg` AS theta, `f_large_Hz` AS f,\n   {X_LARGE} AS xpp, {V_LARGE} AS vpk\n"
			  f"  FROM {TABLE} r\n  {WHERE}\n  ORDER BY `TIME` DESC\n  LIMIT 1\n ) g LEFT JOIN (\n"
			  f"  SELECT run, {SLOPE} * 1e3 AS v FROM (\n"
			  f"   SELECT p.`run` AS run, p.`t_s` - l.t1 AS t, {X_SMALL} AS x\n"
			  f"   FROM {TABLE} p JOIN (\n"
			  f"    SELECT `run` AS run1, `t_s` AS t1 FROM {TABLE} r1\n    {WHERE}\n    ORDER BY `TIME` DESC\n    LIMIT 1\n"
			  f"   ) l ON p.`run` = l.run1 AND p.`t_s` > l.t1 - {FIT_S} AND p.`t_s` <= l.t1\n"
			  f"   WHERE ABS(p.`V_small_V`) < 1\n  ) d\n  GROUP BY run\n ) fit ON fit.run = g.run")

LATEST_FIELDS = ["run", "small: strain gauge", "small: velocity", "large: lock-in R", "large: phase", "large: frequency",
				 f"large: {X_LARGE_N}", f"large: {V_LARGE_N}"]


def rx(name):
	# field name -> literal for a Grafana field regex
	return name.replace("(", "\\(").replace(")", "\\)")


panels = [
	{"id": 1, "type": "stat", "title": "Latest reading", "datasource": DS,
	 "gridPos": {"x": 0, "y": 0, "w": 16, "h": 4},
	 "description": f"Newest row in the time range: run name; small piezo strain gauge reading and its velocity fitted "
					f"over the last {FIT_S} s; large piezo lock-in R, phase and reference frequency, and the displacement "
					f"amplitude and peak velocity from that one reading. " + SEE + CONSTANTS,
	 "fieldConfig": {"defaults": {"unit": "none", "color": {"mode": "fixed", "fixedColor": "text"}},
					 "overrides": [field("small: strain gauge", {"unit": "suffix: mV", "decimals": 4}),
								   field("small: velocity", {"unit": "suffix: nm/s", "decimals": 3}),
								   field("large: lock-in R", {"unit": "suffix: µV", "decimals": 2}),
								   field("large: phase", {"unit": "degree", "decimals": 1}),
								   field("large: frequency", {"unit": "hertz", "decimals": 2}),
								   field(f"large: {X_LARGE_N}", {"unit": "suffix: µm", "decimals": 4}),
								   field(f"large: {V_LARGE_N}", {"unit": "suffix: mm/s", "decimals": 4})]},
	 "options": {"reduceOptions": {"calcs": ["lastNotNull"],
								   "fields": "/^(" + "|".join(rx(f) for f in LATEST_FIELDS) + ")$/", "values": False},
				 "colorMode": "none", "graphMode": "none", "textMode": "value_and_name", "justifyMode": "center",
				 "orientation": "auto", "wideLayout": True, "showPercentChange": False},
	 "targets": [{"refId": "A", "datasource": DS, "editorMode": "code", "format": "table", "rawQuery": True,
				  "rawSql": SQL_LATEST}]},
	text(8, "How the readouts become velocities", (16, 0, 8, 40), CONVERSION),
	ts(2, "Small piezo velocity (nm/s)",
	   "Slow stage: least-squares slope of the strain gauge displacement against time over each panel interval (at "
	   "least 10 s: Query options > Min interval). Positive = strain readout rising (piezo voltage rising). An "
	   "interval that spans a drive flip gives a value in between. " + SEE + CONSTANTS,
	   (0, 4, 16, 8), "suffix: nm/s", SQL_V_SMALL, SMALL, decimals=3, interval="10s"),
	ts(3, "Small piezo displacement (µm)",
	   "Strain gauge reading / (k_small x supply), relative to the first reading in the time range (the bridge offset "
	   "has no meaning as a position); averaged over the panel resolution. " + SEE + CONSTANTS,
	   (0, 12, 8, 7), "suffix: µm", SQL_X_SMALL, SMALL, decimals=4),
	ts(4, "Small piezo strain gauge readout (2182A)",
	   "Raw input: Keithley 2182A ch 1, averaged over the panel resolution. 2182A overflows (9.9e37) are left out.",
	   (8, 12, 8, 7), "suffix: mV", mean("`V_small_V` * 1e3", "strain gauge", SMALL_OK), SMALL, decimals=4),
	ts(5, "Large piezo peak velocity (mm/s)",
	   "Fast stage: peak velocity of the sine, pi x f x displacement (pp), from the lock-in R and reference frequency; "
	   "averaged over the panel resolution. With the drive off this is the noise floor. " + SEE + CONSTANTS,
	   (0, 19, 16, 8), "suffix: mm/s", mean(V_LARGE, V_LARGE_N, LARGE_OK), LARGE, decimals=4),
	ts(6, "Large piezo displacement amplitude (µm pp)",
	   "2 sqrt(2) x lock-in R / (k_large x supply), peak to peak; averaged over the panel resolution. " + SEE + CONSTANTS,
	   (0, 27, 8, 7), "suffix: µm", mean(X_LARGE, X_LARGE_N, LARGE_OK), LARGE, decimals=4),
	ts(7, "Large piezo strain gauge: lock-in R (SR860)",
	   "Raw input: SR860 R (rms) at the reference frequency, averaged over the panel resolution.",
	   (8, 27, 8, 7), "suffix: µV", mean("`R_large_V` * 1e6", "lock-in R", LARGE_OK), LARGE, decimals=3),
	ts(9, "Lock-in reference frequency (SR860)",
	   "Frequency of the DS360 sync at the SR860 REF IN (200 Hz in the experiment); enters the peak velocity. "
	   "Not meaningful while the drive is off.",
	   (0, 34, 16, 6), "hertz", mean("`f_large_Hz`", "reference frequency", LARGE_OK), "purple", decimals=2),
]

dash = {
	"__inputs": [{"name": "DS_MYSQL", "label": "MySQL (slowcontrol)", "description": "the MySQL data source for database slowcontrol",
				  "type": "datasource", "pluginId": "mysql", "pluginName": "MySQL"}],
	"__requires": [{"type": "datasource", "id": "mysql", "name": "MySQL", "version": "1.0.0"},
				   {"type": "panel", "id": "timeseries", "name": "Time series", "version": ""},
				   {"type": "panel", "id": "stat", "name": "Stat", "version": ""},
				   {"type": "panel", "id": "text", "name": "Text", "version": ""}],
	"title": "HORUS V2 piezo velocity", "uid": "horus-v2-piezo-velocity", "tags": ["HORUS", "piezo"],
	"description": f"slowcontrol.{SQL_TABLE}, written by scripts/HORUS_v2/calibration/piezos/piezo_logger.py; "
				   "generated by make_grafana_piezo_dashboard.py",
	"editable": True, "graphTooltip": 1, "timezone": "browser", "refresh": "10s", "schemaVersion": 39, "version": 1,
	"time": {"from": "now-1h", "to": "now"}, "timepicker": {}, "templating": {"list": []},
	"annotations": {"list": []}, "links": [], "panels": panels,
}

if __name__ == '__main__':
	with open(OUT, "w", encoding="utf-8", newline="\n") as f:
		json.dump(dash, f, indent=2, ensure_ascii=False)
		f.write("\n")
	print("wrote", OUT, len(panels), "panels")
