# RTD readouts → temperatures

This note explains how the two RTD bridge readings logged by `rtd_logger.py` are turned into the
plate temperature $T_A$ (in K) and the temperature difference $T_C - T_D$ (in mK). It also covers
how accurate the results are and what is still to be calibrated.

The formulas and constants are in [`rtd_temperature.py`](rtd_temperature.py). The Grafana
dashboard "HORUS V2 RTD calibration" applies them in its queries; [`make_grafana_dashboard.py`](make_grafana_dashboard.py)
writes those queries.

The circuits are taken from the hand drawing of the bridges (3 Dec 2026).

---

## 1. What is measured

- **Sensors:** three PT100 RTDs sit on the copper plate.
  - **A** is read by the *absolute* bridge.
  - **C** and **D** are read by the *differential* bridge.
- **Excitation:** one SRS DC205 powers both bridges at ±2 V. The polarity flips every 20 s, and no
  reading is taken for 1.6 s after a flip.
- **Readout:** a Keithley 2182A nanovoltmeter reads ch 1 = `rtd_diff` and ch 2 = `rtd_abs`, once a
  second.
- **Logging:** the logger writes the raw voltages, the DC205 setpoint `V_dc205_V` and the Yoctopuce
  air readings to a CSV and to the MySQL table `slowcontrol.rtd_calib`. Nothing is converted
  before storage.
- **Conversion** happens afterwards:
  - in the Grafana queries, so it applies to all logged data and changes whenever the constants
    change;
  - in `rtd_temperature.py`, for analysis in Python;
  - in the logger's console progress lines.

## 2. Step 1: divide by the excitation

Both bridge outputs are proportional to the excitation voltage. So the first step divides each
reading by the signed DC205 setpoint $V$ (±2 V):

$$
r_\text{abs} = \frac{\texttt{rtd\_abs}}{V}, \qquad r_\text{diff} = \frac{\texttt{rtd\_diff}}{V}
$$

- **It removes the square wave.** $r$ is what changes with temperature, and its sign no longer
  depends on the polarity.
- **It cancels offsets over a ± pair.** The 2182A's thermal-EMF offset (~0.1 µV) does not flip
  with $V$. After the division it alternates sign every 20 s, so it averages out over 40 s or
  more. For that reason Grafana averages $r$ over each panel interval and then converts. Over the
  tiny range of $r$ involved, the conversion is effectively linear, so the order doesn't bias the
  result.
- **It uses the setpoint, not a measured voltage.** Any difference between the setpoint and the
  voltage actually across the bridge scales $r$ (see §6).

## 3. Absolute temperature $T_A$

### Circuit (3-wire bridge)

```
                     DC205 V+
                        │
                        │  1 m lead "A+DC"
                        │
         ┌──────────────┴──────────────┐   junction at the "+" end of RTD A, on the plate
         │                             │
     RTD A (R_T)                1 m lead "A+100"
         │                             │
   1 m lead "A−"                R_REF = 100 Ω
         │                             │
      node L ───────── 2182A ───────── node R
   green = ch 2 HI      ch 2       white = ch 2 LO
         │                             │
     R_A = 1 kΩ                    R_B = 1 kΩ
         │                             │
         └──────────────┬──────────────┘
                        │
                     DC205 V−
```

### Bridge equation

Each side is a voltage divider from V+ to V−. The 2182A reads $V_L - V_R$, so after dividing
by $V$:

$$
r_\text{abs} = \frac{R_A}{R_A + R_T} - \frac{R_B}{R_B + R_\text{REF}}
$$

With nominal values the bridge balances ($r_\text{abs} = 0$) when $R_T = 100\ \Omega$, i.e. at 0 °C.
Above 0 °C, $r_\text{abs}$ is negative. This matches the logged data and confirms which way round
the green and white leads are. Solving for the RTD resistance:

$$
R_T = \frac{R_A}{r_\text{abs} + R_B/(R_B + R_\text{REF})} - R_A
$$

**Lead resistance.** This is a 3-wire connection, so the "A−" lead sits in the RTD arm and the
"A+100" lead sits in the reference arm. They have about the same length, so they cancel near
balance. With 0.2 Ω in each, $T_A$ moves by only +8 mK, and the formula ignores them. The "A+DC"
lead only feeds the bridge (see §6).

### PT100 curve

The standard PT100 curve (IEC 60751, Callendar–Van Dusen, for $T \ge 0$ °C) is

$$
R(T) = R_0\,(1 + A\,T + B\,T^2)
\quad\Longrightarrow\quad
T = \frac{-A + \sqrt{A^2 - 4B\,(1 - R_T/R_0)}}{2B}, \qquad T_A\,[\text{K}] = T + 273.15
$$

with $R_0 = 100\ \Omega$, $A = 3.9083\times10^{-3}\ \text{K}^{-1}$ and $B = -5.775\times10^{-7}\ \text{K}^{-2}$.
Below 0 °C the standard adds a $C$ term. Leaving it out costs about 1 mK at −20 °C.

**Sensitivity at 20.8 °C:** $|dr_\text{abs}/dT| = 3.163\times10^{-4}\ \text{K}^{-1}$. That is
3.16 mK per $10^{-6}$ in $r_\text{abs}$, or 1.58 mK per µV of `rtd_abs` at 2 V.

## 4. Temperature difference $T_C - T_D$

### Circuit

```
                 DC205 (one terminal)
                         │
          ┌──────────────┴──────────────┐   C+/D+ junction
          │                             │
     RTD C (R_TC)                  RTD D (R_TD)
          │                             │
       node C ──────── 2182A ──────── node D
          │             ch 1            │
     R_C = 1 kΩ                    R_D = 1 kΩ
          │                             │
          └──────────────┬──────────────┘
                         │
                DC205 (other terminal)
```

The drawing does not say which DC205 terminal goes to the C+/D+ junction, or which node the 2182A
ch 1 HI lead (red) is on. Both are absorbed into one sign, $s$ = `DT_SIGN` (§7).

### Bridge equation and linearisation

$$
s\,r_\text{diff} = \frac{R_C}{R_C + R_{TC}} - \frac{R_D}{R_D + R_{TD}}
$$

All three RTDs are on the same plate, so the formula linearises around the plate temperature from
the absolute bridge. It sets $R_{TD} = R(T_A)$ and $R_{TC} = R(T_A) + R'(T_A)\,\Delta T$, with
$R'(T) = R_0\,(A + 2BT)$:

$$
\Delta T = T_C - T_D = \frac{1}{S}\left[\frac{R_C}{R_C + R} - \frac{R_D}{R_D + R} - s\,r_\text{diff}\right] - \Delta T_0,
\qquad
S = \frac{R_C\,R'(T_A)}{\left(R_C + R(T_A)\right)^2}
$$

- **The first two terms in the bracket cancel with nominal values.** Once $R_C$ and $R_D$ are
  measured, they correct the offset caused by the two resistors not matching.
- **$\Delta T_0$** = `DT_ZERO_K` removes what is left of the zero offset (§7).
- **$S = 3.163\times10^{-4}\ \text{K}^{-1}$ at 20.8 °C.** That is 3.16 mK per $10^{-6}$ in
  $r_\text{diff}$, or 1.58 mK per µV of `rtd_diff` at 2 V.
- **The linearisation error is about $10^{-4}$ of $\Delta T$.** Using $T_A$ for RTD D's temperature
  is a second-order effect: $S$ changes by about 0.1 % per K.

## 5. Worked example (3 Dec 2026, about 10:45)

| Step | Value |
|---|---|
| `rtd_abs` at $V = +2$ V | −13.300 mV |
| $r_\text{abs}$ | −6.6500 × 10⁻³ |
| $R_B/(R_B + R_\text{REF})$ | 0.909091 |
| $R_A/(R_A + R_T) = r_\text{abs} + 0.909091$ | 0.902441 |
| $R_T$ | 108.106 Ω |
| $T_A$ | 20.804 °C = **293.954 K** |
| `rtd_diff` at $V = +2$ V | −22.6 µV |
| $r_\text{diff}$ | −1.130 × 10⁻⁵ |
| $S$ at 20.804 °C | 3.163 × 10⁻⁴ K⁻¹ |
| $T_C - T_D$ (with $s = +1$) | **+35.7 mK** |

Cross-checks:

- **RTD D measured directly.** On 3 Dec, RTD D on its own read 108 Ω on an ohmmeter. A PT100 at
  20.8 °C is 108.1 Ω.
- **Overnight stability.** Over 2–3 Dec, $T_A$ stayed at 293.95–294.00 K and $T_C - T_D$ at
  33–37 mK.
- **The 2 Dec "25 % drop".** On 23 Oct, $r_\text{abs}$ was −8.91 × 10⁻³, which converts to 27.97 °C.
  The 25 % smaller $r_\text{abs}$ seen on 2 Dec is a plate about 7 K colder, not a wiring fault.

## 6. Accuracy

**Changes are good to a few mK.** The absolute value of $T_A$ and the zero of $\Delta T$ are only
as good as the bridge resistor values and the PT100 tolerance. Until those are measured, expect
**±0.2–0.5 K** on $T_A$ and an offset of up to a few hundred mK on $\Delta T$.

| Source | Effect on $T_A$ | Effect on $T_C - T_D$ |
|---|---|---|
| $R_A$ or $R_B$ off by 0.1 % (1 Ω) | ±0.27 K | none |
| $R_\text{REF}$ off by 0.1 Ω | ±0.26 K | none |
| $R_C$ vs $R_D$ mismatch of 0.1 % | none | 0.28 K offset |
| PT100 tolerance at 21 °C (class A / B) | ±0.19 K / ±0.40 K | offset up to twice that |
| Lead resistance, 0.2 Ω in each arm | +8 mK | cancels if equal |
| Excitation error ε (setpoint accuracy, drop in the supply leads: ≈0.04 % for 0.2 Ω in "A+DC") | ε × 21 K (≈8 mK for 0.04 %) | ε × ΔT (negligible) |
| Self-heating at 2 V (1.8 mA, 0.35 mW per RTD) | ≲3 mK (from the 1 V vs 2 V comparison) | ~3 mK between C and D; part of the zero offset |
| 2182A noise | 3.2 mK per 10⁻⁶ in $r$ | 3.2 mK per 10⁻⁶ in $r$ |
| Linearisation | none | ~10⁻⁴ × ΔT |
| Missing C term below 0 °C | ≈1 mK at −20 °C | none |

Why the excitation error is "ε × 21 K": the bridge is balanced at 0 °C, so $r_\text{abs}$ is
roughly proportional to $T$. A fractional error in $r$ therefore becomes the same fractional error
in the ~21 K above 0 °C.

## 7. Calibration still to do

| Constant (in `rtd_temperature.py`) | Status | How to set it |
|---|---|---|
| `DT_SIGN` | +1, **not yet checked** | Warm RTD C with a finger for a few seconds. $T_C - T_D$ should go **up**. If it goes down, set `DT_SIGN = -1`. |
| `R_A`, `R_B`, `R_REF`, `R_C`, `R_D` | nominal (1000, 1000, 100, 1000, 1000 Ω) | Measure each with a 4-wire ohmmeter, supply off and one end lifted. |
| `DT_ZERO_K` | 0, **not calibrated** | Read $T_C - T_D$ with the plate isothermal (no heat flow, after a long settle) and enter that value. |
| Absolute check (optional) | none | Compare $T_A$ once with a reference thermometer on the plate. |

After changing a constant:

1. Run `python make_grafana_dashboard.py` in this directory.
2. In Grafana, go to Dashboards → New → Import, upload `grafana_rtd_calib.json`, pick the MySQL
   data source, and overwrite the existing dashboard.

The new constants then apply to all logged data, past and future. Restart the logger as well if
you want its console lines to use them.

## 8. Where it is implemented

- **[`rtd_temperature.py`](rtd_temperature.py):**
  - constants;
  - `pt100_R`, `pt100_T`;
  - `abs_T(r_abs)` → °C;
  - `diff_dT(r_diff, T_A)` → K;
  - `sql_T_abs`, `sql_dT`: the same formulas as MySQL expressions.
- **[`make_grafana_dashboard.py`](make_grafana_dashboard.py) → `grafana_rtd_calib.json`:**
  - For each panel interval, the queries average $r_\text{abs}$ and $r_\text{diff}$, compute $T_A$,
    then compute $T_C - T_D$ from $r_\text{diff}$ and $T_A$.
  - 2182A overflow readings (9.9 × 10³⁷) are excluded.
  - The $\Delta T$ panel also drops readings with $|r_\text{diff}| \ge 10^{-2}$. That is a bridge
    more than ~30 K off balance, which can only be a wiring fault.
  - The "Latest reading" box converts the newest single reading.
- **[`rtd_logger.py`](rtd_logger.py):** stores raw voltages only. Its progress lines print
  $T_A$ and $T_C - T_D$ of single readings.

Converting a logger CSV in Python:

```python
import sys
sys.path.insert(0, r"C:\Users\mossbauer\Documents\mossbauer_control\scripts\HORUS_v2\calibration\RTD")
import pandas as pd
import rtd_temperature as rt

df = pd.read_csv("data/<run>_readings.csv")
r_abs = df.rtd_abs_V / df.V_dc205_V
r_diff = df.rtd_diff_V / df.V_dc205_V
df["T_A_K"] = rt.abs_T(r_abs) + 273.15
df["dT_mK"] = rt.diff_dT(r_diff, df.T_A_K - 273.15) * 1e3
# single readings carry the alternating 2182A offset (≈ ±0.16 mK on dT); average over ≥ 40 s
```

## 9. What faults look like

| What you see | Likely cause | Seen on |
|---|---|---|
| $r_\text{abs} > 0$, $T_A$ around 250 K | Bridge supply leads, or the 2182A ch 2 leads, reversed. If it's the supply, $r_\text{diff}$ flips sign too. | 7 Dec |
| `rtd_diff` of 0.1–1.8 V, following the DC205 polarity | A short or open in the differential bridge. About 1.6 V means node D is pulled to the resistor side. | 3 Dec 10:51: RTD D shorting to the plate |
| Readings 100–1000× noisier, mean jumping between half-cycles | An RTD lead leaking intermittently to the plate | 7 Dec |
| 9.9 × 10³⁷ | 2182A overflow: open input or over range | 3 Dec, on ch 2, alternating with valid readings while ch 1 read 1.6 V |

## Status (7 Dec 2026)

- **Conversion:** implemented. It reproduces the hand calculation on the 2–3 Dec data.
- **Hardware:** RTD D has leaked intermittently to the copper plate since 3 Dec 10:51. A restart on
  7 Dec showed both channels with reversed sign and erratic. Logging is paused and the DC205 output
  is off until that is fixed.
- **Open items:** `DT_SIGN`, the resistor values and `DT_ZERO_K` (§7) are still to be determined.
