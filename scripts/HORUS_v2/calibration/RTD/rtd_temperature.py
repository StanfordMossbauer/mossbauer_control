"""
Bridge readings -> temperatures for the HORUS v2 RTDs (PT100, IEC 60751).
Full write-up (derivations, worked example, error budget): temperature_conversion.md

Circuits from the hand drawing of 3 Dec 2026. All three RTDs (A, C, D) sit on the copper plate.
The DC205 powers both bridges; every reading is divided by the DC205 setpoint (r = reading / V),
which removes the +/- flips.

Absolute bridge, 3-wire (2182A ch 2 = rtd_abs):
  V+ -- 1 m lead "A+DC" -- "+" end of RTD A, at the plate, then two arms to V-:
    RTD A -- 1 m lead "A-"   -- node L -- R_A (1 k) -- V-
    1 m lead "A+100" -- R_REF (100) -- node R -- R_B (1 k) -- V-
  2182A green (ch 2 HI) on node L, white (ch 2 LO) on node R:
    r_abs = R_A / (R_A + R_T) - R_B / (R_B + R_REF)        (< 0 above 0 C)
  The "A-" and "A+100" leads are in opposite arms and cancel (0.2 ohm each: +8 mK); "A+DC" only
  feeds the bridge.

Differential bridge (2182A ch 1 = rtd_diff):
  C+/D+ junction -- RTD C -- node C -- R_C (1 k) -- other DC205 terminal
                 -- RTD D -- node D -- R_D (1 k) --
  2182A ch 1 across node C and node D:
    DT_SIGN * r_diff = R_C / (R_C + R_TC) - R_D / (R_D + R_TD)
  Linearised around the plate temperature T_A (R_TD = R(T_A), R_TC = R(T_A) + R'(T_A) dT):
    dT = T_C - T_D = (R_C/(R_C + R) - R_D/(R_D + R) - DT_SIGN * r_diff) / S,
    S = R_C R'(T_A) / (R_C + R)^2  ~ 3.16e-4 /K at 21 C
  The linearisation error is ~1e-4 of dT.

Accuracy with the nominal values below:
  - changes are good to a few mK (1e-6 in r is ~3 mK);
  - the absolute T_A only to the resistor values: 0.1% on R_A or R_B, or 0.1 ohm on R_REF, is ~0.27 K;
    the PT100 itself adds 0.15 K (class A) or 0.3 K (class B). Measured values of R_A, R_B, R_REF
    (4-wire, supply off) remove the first part;
  - the zero of dT depends on the R_C/R_D match (0.1%: 0.28 K) and on the two PT100s. Measured R_C, R_D
    correct the first; for the rest, read dT with the plate isothermal and put it in DT_ZERO_K.

make_grafana_dashboard.py writes these formulas into the dashboard queries (sql_T_abs, sql_dT), so
after a change here, run it and re-import grafana_rtd_calib.json; it applies to all logged data.
"""
import numpy as np

R0 = 100.0						# ohm, PT100 at 0 C
A = 3.9083e-3					# 1/K     IEC 60751 (T >= 0 C; below 0 C the missing C term is < 1 mK
B = -5.775e-7					# 1/K^2   down to -20 C)

R_A = 1000.0					# ohm, abs bridge, RTD arm      } nominal values from the drawing;
R_B = 1000.0					# ohm, abs bridge, R_REF arm    } replace by measured ones
R_REF = 100.0					# ohm, abs bridge reference     }
R_C = 1000.0					# ohm, diff bridge, RTD C arm   }
R_D = 1000.0					# ohm, diff bridge, RTD D arm   }

DT_SIGN = +1					# +1 if warming RTD C makes rtd_diff / V more negative (NOT YET CHECKED)
DT_ZERO_K = 0.0					# K, dT read with the plate isothermal (not yet measured)


def pt100_R(T):
	# PT100 resistance (ohm) at T (C)
	return R0 * (1 + A * T + B * T * T)


def pt100_T(R):
	# T (C) of a PT100 with resistance R (ohm); NaN for unphysical R
	with np.errstate(invalid='ignore'):
		return (-A + np.sqrt(A * A - 4 * B * (1 - R / R0))) / (2 * B)


def abs_T(r_abs):
	# plate temperature T_A (C) from r_abs = rtd_abs / V_dc205
	return pt100_T(R_A / (r_abs + R_B / (R_B + R_REF)) - R_A)


def diff_dT(r_diff, T):
	# T_C - T_D (K) from r_diff = rtd_diff / V_dc205, at plate temperature T (C)
	R = pt100_R(T)
	S = R_C * R0 * (A + 2 * B * T) / (R_C + R) ** 2
	return (R_C / (R_C + R) - R_D / (R_D + R) - DT_SIGN * r_diff) / S - DT_ZERO_K


# The same formulas as MySQL expressions, for the Grafana queries. r, x, T are SQL expressions.
def _c(v):
	return f"({v!r})"


def sql_T_abs(r):
	# abs_T (C)
	R_T = f"({_c(R_A)} / (({r}) + {_c(R_B / (R_B + R_REF))}) - {_c(R_A)})"
	return f"((-{_c(A)} + SQRT({_c(A * A)} - {_c(4 * B)} * (1 - {R_T} / {_c(R0)}))) / {_c(2 * B)})"


def sql_dT(x, T):
	# diff_dT (K)
	R = f"({_c(R0)} * (1 + {_c(A)} * ({T}) + {_c(B)} * ({T}) * ({T})))"
	S = f"({_c(R_C * R0)} * ({_c(A)} + {_c(2 * B)} * ({T})) / POW({_c(R_C)} + {R}, 2))"
	return (f"(({_c(R_C)} / ({_c(R_C)} + {R}) - {_c(R_D)} / ({_c(R_D)} + {R}) - {_c(DT_SIGN)} * ({x})) / {S}"
			f" - {_c(DT_ZERO_K)})")
