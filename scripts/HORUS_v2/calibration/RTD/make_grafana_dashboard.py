"""
Writes grafana_rtd_calib.json (Grafana dashboard "HORUS V2 RTD calibration", table slowcontrol.rtd_calib
written by rtd_logger.py). The temperature panels convert the raw readings in the query, with the
formulas and constants of rtd_temperature.py; after changing those, run this and re-import the JSON
(Dashboards > New > Import, same uid: overwrite).

  python make_grafana_dashboard.py
"""
import json
import os

import rtd_temperature as rt
from rtd_logger import VOLTAGE, FLIP_S, YOCTO_SETUP, YOCTO_ROOM

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'grafana_rtd_calib.json')

DS = {"type": "mysql", "uid": "${DS_MYSQL}"}
TABLE = "`slowcontrol`.`rtd_calib`"
# the MySQL server runs in PST, TIME is UTC: compare with the epoch, not $__timeFilter
WHERE = ("WHERE `TIME` BETWEEN TIMESTAMPADD(SECOND, $__unixEpochFrom(), '1970-01-01') "
		 "AND TIMESTAMPADD(SECOND, $__unixEpochTo(), '1970-01-01')")
GROUP = "GROUP BY `run`, FLOOR(`t_s` * 1000 / $__interval_ms)"
R_ABS = "`rtd_abs_V` / `V_dc205_V`"
R_DIFF = "`rtd_diff_V` / `V_dc205_V`"
ABS_OK = "AND `V_dc205_V` <> 0 AND ABS(`rtd_abs_V`) < 1e30"	# 9.9e37 = 2182A overflow
DIFF_OK = f"AND ABS({R_DIFF}) < 1e-2"						# > ~30 K off balance = wiring fault (3 Dec 10:51)


def with_T(valid):
	# per-interval means of r_abs (r), r_diff (x) (the +/- readings average out), and T_A (C) from r
	return (f"SELECT time, x, {rt.sql_T_abs('r')} AS T FROM (\n"
			f"  SELECT MIN(`TIME`) AS time, AVG({R_ABS}) AS r, AVG({R_DIFF}) AS x\n  FROM {TABLE}\n  {WHERE} {valid}\n"
			f"  {GROUP}\n ) g1")

CONSTANTS = (f"Constants (rtd_temperature.py): R_A {rt.R_A:g}, R_B {rt.R_B:g}, R_REF {rt.R_REF:g}, "
			 f"R_C {rt.R_C:g}, R_D {rt.R_D:g} ohm, DT_SIGN {rt.DT_SIGN:+d}, DT_ZERO_K {rt.DT_ZERO_K:g}.")
SEE = "Conversion: see the text panel \"How the RTD readings become temperatures\". "

# worked example for the text panel: 2 Dec, rtd_abs = -13.30 mV at 2 V
R_EX = -13.30e-3 / 2
RT_EX = rt.R_A / (R_EX + rt.R_B / (rt.R_B + rt.R_REF)) - rt.R_A
T_EX = rt.abs_T(R_EX)
S_21 = rt.R_C * rt.R0 * (rt.A + 2 * rt.B * 21) / (rt.R_C + rt.pt100_R(21)) ** 2		# 1/K, both bridges at 21 C

CONVERSION = f"""### How the RTD readings become temperatures

The DC205 drives both bridges at ±{VOLTAGE:g} V, flipped every {FLIP_S:g} s. The 2182A reads ch 2 = **rtd_abs** \
(absolute bridge, RTD A) and ch 1 = **rtd_diff** (differential bridge, RTDs C and D). Every reading is divided by the \
DC205 setpoint, **r = reading / V_DC205**, which removes the flips; r is then averaged over the panel resolution, so \
thermal-EMF offsets cancel over each + / − pair.

#### Plate temperature T_A (RTD A, 3-wire bridge)

1. Bridge: r_abs = R_A / (R_A + R_T) − R_B / (R_B + R_REF)
2. RTD resistance: R_T = R_A / (r_abs + R_B / (R_B + R_REF)) − R_A
3. PT100 curve (IEC 60751), R_T = R0 (1 + A·T + B·T²), solved for T:
   T = (−A + √(A² − 4B (1 − R_T / R0))) / (2B)

Example (2 Dec): r_abs = {R_EX * 1e3:.2f} mV/V → R_T = {RT_EX:.2f} Ω → T_A = {T_EX:.2f} °C = {T_EX + 273.15:.2f} K.
Near room temperature, 1 K changes r_abs by {S_21 * 1e3:.3f} mV/V ({S_21 * VOLTAGE * 1e3:.2f} mV at {VOLTAGE:g} V).

#### Temperature difference T_C − T_D (differential bridge)

DT_SIGN · r_diff = R_C / (R_C + R_TC) − R_D / (R_D + R_TD), linearised around the plate temperature, with R = R(T_A):

T_C − T_D = (R_C / (R_C + R) − R_D / (R_D + R) − DT_SIGN · r_diff) / S − DT_ZERO_K
S = R_C · R′(T_A) / (R_C + R)² ≈ {S_21 * 1e4:.2f} × 10⁻⁴ per K, so 1 µV/V ≈ {1e-6 / S_21 * 1e3:.1f} mK.

#### Constants (rtd_temperature.py)

| R0 | A | B | R_A, R_B | R_REF | R_C, R_D | DT_SIGN | DT_ZERO_K |
|---|---|---|---|---|---|---|---|
| {rt.R0:g} Ω | {rt.A:g} /K | {rt.B:g} /K² | {rt.R_A:g}, {rt.R_B:g} Ω | {rt.R_REF:g} Ω | {rt.R_C:g}, {rt.R_D:g} Ω \
| {rt.DT_SIGN:+d} | {rt.DT_ZERO_K:g} K |

The resistor values are nominal (from the circuit drawing) until they are measured.

#### Accuracy

- Changes in T_A and in T_C − T_D: a few mK.
- Absolute T_A: set by the resistors (0.1 % on R_A or R_B, or 0.1 Ω on R_REF, is 0.27 K), plus the PT100 \
tolerance (class A 0.15 K, class B 0.3 K).
- T_C − T_D: the sign is not yet checked (warming RTD C should make it go up), and the zero is not calibrated \
(a 0.1 % mismatch of R_C and R_D is 0.28 K).
- Left out: 2182A overflows (9.9e37) and |rtd_diff / V| above 1 %, which is a wiring fault, not a temperature.

#### Air temperatures

Yoctopuce sensors at the setup ({YOCTO_SETUP}) and in the room ({YOCTO_ROOM}), in °C as read; no conversion.

Write-up: temperature_conversion.md. Formulas: rtd_temperature.py. This dashboard: make_grafana_dashboard.py \
(all in scripts/HORUS_v2/calibration/RTD).
"""


def color(name, c):
	return {"matcher": {"id": "byName", "options": name},
			"properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": c}}]}


def field(name, props):
	return {"matcher": {"id": "byName", "options": name}, "properties": [{"id": k, "value": v} for k, v in props.items()]}


def ts(pid, title, desc, pos, unit, sql, overrides=(), legend=False, interp="linear", decimals=None, fixed=None):
	# sql: one query, or a list of them (one target each); fixed: one color for a single-series panel
	sqls = [sql] if isinstance(sql, str) else sql
	d = {"unit": unit, "color": {"mode": "fixed", "fixedColor": fixed} if fixed else {"mode": "palette-classic"},
		 "custom": {"lineWidth": 2, "fillOpacity": 0, "showPoints": "never", "spanNulls": False,
					"insertNulls": 60000, "lineInterpolation": interp}}
	if decimals is not None:
		d["decimals"] = decimals
	return {"id": pid, "type": "timeseries", "title": title, "description": desc, "datasource": DS,
			"interval": "1s", "gridPos": dict(zip("xywh", pos)),
			"fieldConfig": {"defaults": d, "overrides": list(overrides)},
			"options": {"legend": {"showLegend": legend, "displayMode": "list", "placement": "bottom", "calcs": []},
						"tooltip": {"mode": "multi", "sort": "none"}},
			"targets": [{"refId": ref, "datasource": DS, "editorMode": "code", "format": "time_series",
						 "rawQuery": True, "rawSql": s} for ref, s in zip("ABCD", sqls)]}


def text(pid, title, pos, content):
	return {"id": pid, "type": "text", "title": title, "gridPos": dict(zip("xywh", pos)),
			"options": {"mode": "markdown", "content": content}}


# one color per entity on every panel: RTD A green, RTDs C-D purple, setup air blue, room air orange
PLATE, AIR_SETUP, AIR_ROOM, DIFF_T = "T_A, plate (RTD A)", "air, setup (Yoctopuce)", "air, room (Yoctopuce)", "T_C - T_D"
SQL_AIR = (f"SELECT MIN(`TIME`) AS time, AVG(`T_setup_C`) AS \"{AIR_SETUP}\", AVG(`T_room_C`) AS \"{AIR_ROOM}\"\n"
		   f"FROM {TABLE}\n{WHERE}\n{GROUP}\nORDER BY time")


def rx(name):
	# field name -> literal for a Grafana field regex
	return name.replace("(", "\\(").replace(")", "\\)")


def raw(pid, title, desc, pos, col, name, c):
	# every reading of one 2182A channel, not averaged; overflows (9.9e37) are gaps
	return ts(pid, title, desc, pos, "volt",
			  f"SELECT `TIME` AS time, CASE WHEN ABS(`{col}`) < 1e30 THEN `{col}` END AS \"{name}\"\nFROM {TABLE}\n{WHERE}\n"
			  f"ORDER BY `TIME`", interp="stepAfter", fixed=c)


RAW_DESC = ("Every reading, not averaged: a square wave following the DC205 flips (+/-2 V every 20 s). Not averaged "
			"because + and - readings would cancel, so keep the time range to a few hours. 2182A overflows (9.9e37) "
			"are left out as gaps.")

panels = [
	{"id": 2, "type": "stat", "title": "Latest reading", "datasource": DS,
	 "gridPos": {"x": 0, "y": 0, "w": 16, "h": 4},
	 "description": "Newest row in the time range: run name, DC205 setpoint, the RTD temperatures from that one reading, "
					"and the two Yoctopuce air temperatures. " + SEE + CONSTANTS,
	 "fieldConfig": {"defaults": {"unit": "none", "color": {"mode": "fixed", "fixedColor": "text"}},
					 "overrides": [field("DC205", {"unit": "volt", "decimals": 0}),
								   field("T_A", {"unit": "kelvin", "decimals": 3}),
								   field("T_A (C)", {"unit": "celsius", "decimals": 3}),
								   field(DIFF_T, {"unit": "suffix: mK", "decimals": 1}),
								   field(AIR_SETUP, {"unit": "celsius", "decimals": 2}),
								   field(AIR_ROOM, {"unit": "celsius", "decimals": 2})]},
	 "options": {"reduceOptions": {"calcs": ["lastNotNull"],
								   "fields": f"/^(run|DC205|T_A|{rx('T_A (C)')}|{DIFF_T}|{rx(AIR_SETUP)}|{rx(AIR_ROOM)})$/",
								   "values": False},
				 "colorMode": "none", "graphMode": "none", "textMode": "value_and_name", "justifyMode": "center",
				 "orientation": "auto", "wideLayout": True, "showPercentChange": False},
	 "targets": [{"refId": "A", "datasource": DS, "editorMode": "code", "format": "table", "rawQuery": True,
				  "rawSql": f"SELECT time, run, DC205, T + 273.15 AS \"T_A\", T AS \"T_A (C)\", "
							f"{rt.sql_dT('x', 'T')} * 1e3 AS \"{DIFF_T}\", setup AS \"{AIR_SETUP}\", room AS \"{AIR_ROOM}\" FROM (\n"
							f" SELECT time, run, DC205, x, setup, room, {rt.sql_T_abs('r')} AS T FROM (\n"
							f"  SELECT `TIME` AS time, `run`, `V_dc205_V` AS DC205, {R_ABS} AS r, {R_DIFF} AS x,"
							f" `T_setup_C` AS setup, `T_room_C` AS room\n"
							f"  FROM {TABLE}\n  {WHERE} {ABS_OK}\n  ORDER BY `TIME` DESC\n  LIMIT 1\n ) g1\n) g2"}]},
	text(8, "How the RTD readings become temperatures", (16, 0, 8, 22), CONVERSION),
	ts(1, "Temperatures (°C): plate and air",
	   "Plate temperature T_A from RTD A (converted from the absolute bridge), and the air temperature at the setup and "
	   "in the room from the two Yoctopuces (empty for runs with --no-yocto or while a sensor is unplugged); averaged "
	   "over the panel resolution. " + SEE,
	   (0, 4, 16, 9), "celsius",
	   [f"SELECT time, T AS \"{PLATE}\" FROM (\n{with_T(ABS_OK)}\n) g2\nORDER BY time", SQL_AIR],
	   overrides=[color(PLATE, "green"), color(AIR_SETUP, "blue"), color(AIR_ROOM, "orange"),
				  field(PLATE, {"decimals": 3})],
	   legend=True, decimals=2),
	ts(3, "Plate temperature T_A (RTD A), mK detail",
	   "The plate temperature of the panel above in kelvin, on its own axis so that mK changes show. Changes are good "
	   "to a few mK; the absolute value only to the bridge resistors (0.1% ~ 0.27 K) and the PT100 class. "
	   + SEE + CONSTANTS,
	   (0, 13, 8, 9), "kelvin",
	   f"SELECT time, T + 273.15 AS \"T_A\" FROM (\n{with_T(ABS_OK)}\n) g2\nORDER BY time", decimals=3, fixed="green"),
	ts(4, "Temperature difference T_C - T_D (RTDs C, D)",
	   "Differential bridge (2182A ch 1), linearised around T_A; averaged over the panel resolution. Changes are "
	   "good to ~1%. The sign is not yet checked (warm RTD C: this should go up) and the zero is not calibrated "
	   "(resistor and PT100 mismatch, up to a few 100 mK). " + SEE + CONSTANTS,
	   (8, 13, 8, 9), "suffix: mK",
	   f"SELECT time, {rt.sql_dT('x', 'T')} * 1e3 AS \"{DIFF_T}\" FROM (\n{with_T(ABS_OK + ' ' + DIFF_OK)}\n) g2\nORDER BY time",
	   decimals=1, fixed="purple"),
	ts(5, "Bridge ratio rtd_abs / V_DC205",
	   "Raw input of T_A: rtd_abs divided by the DC205 setpoint, averaged over the panel resolution. "
	   "23 Oct: -8.91 mV/V (28.0 C); 2 Dec: -6.65 mV/V (20.8 C).",
	   (0, 22, 12, 7), "suffix: mV/V",
	   f"SELECT MIN(`TIME`) AS time, AVG({R_ABS}) * 1e3 AS \"rtd_abs / V\"\nFROM {TABLE}\n{WHERE} {ABS_OK}\n"
	   f"{GROUP}\nORDER BY time", decimals=4, fixed="green"),
	ts(6, "Bridge ratio rtd_diff / V_DC205",
	   "Raw input of T_C - T_D: rtd_diff divided by the DC205 setpoint, averaged over the panel resolution. The 2182A "
	   "offset (~0.1 uV) adds ~+/-0.5% alternating with the 20 s flips; it averages out over 40 s or more.",
	   (12, 22, 12, 7), "suffix: uV/V",
	   f"SELECT MIN(`TIME`) AS time, AVG({R_DIFF}) * 1e6 AS \"rtd_diff / V\"\nFROM {TABLE}\n"
	   f"{WHERE} AND `V_dc205_V` <> 0 AND ABS(`rtd_diff_V`) < 1e30\n"
	   f"{GROUP}\nORDER BY time", decimals=2, fixed="purple"),
	raw(7, "Raw 2182A ch 2: rtd_abs (absolute bridge)", RAW_DESC + " Healthy: about +/-14 mV.",
		(0, 29, 12, 8), "rtd_abs_V", "rtd_abs", "green"),
	raw(9, "Raw 2182A ch 1: rtd_diff (differential bridge)", RAW_DESC + " Healthy: tens of uV.",
		(12, 29, 12, 8), "rtd_diff_V", "rtd_diff", "purple"),
]

dash = {
	"__inputs": [{"name": "DS_MYSQL", "label": "MySQL (slowcontrol)", "description": "the MySQL data source for database slowcontrol",
				  "type": "datasource", "pluginId": "mysql", "pluginName": "MySQL"}],
	"__requires": [{"type": "datasource", "id": "mysql", "name": "MySQL", "version": "1.0.0"},
				   {"type": "panel", "id": "timeseries", "name": "Time series", "version": ""},
				   {"type": "panel", "id": "stat", "name": "Stat", "version": ""},
				   {"type": "panel", "id": "text", "name": "Text", "version": ""}],
	"title": "HORUS V2 RTD calibration", "uid": "horus-v2-rtd-calib", "tags": ["HORUS", "RTD"],
	"description": "slowcontrol.rtd_calib, written by scripts/HORUS_v2/calibration/RTD/rtd_logger.py; "
				   "generated by make_grafana_dashboard.py",
	"editable": True, "graphTooltip": 1, "timezone": "browser", "refresh": "10s", "schemaVersion": 39, "version": 4,
	"time": {"from": "now-6h", "to": "now"}, "timepicker": {}, "templating": {"list": []},
	"annotations": {"list": []}, "links": [], "panels": panels,
}

if __name__ == '__main__':
	with open(OUT, "w", encoding="utf-8", newline="\n") as f:
		json.dump(dash, f, indent=2, ensure_ascii=False)
		f.write("\n")
	print("wrote", OUT, len(panels), "panels")
