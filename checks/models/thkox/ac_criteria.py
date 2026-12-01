# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent loaded thick-oxide AC references for the 1.3 discrete grid.

The device contracts and AC grid supply drawn W and L, signed VDS and VSB,
the gate bracket, and the isolated parallel count N. Work in SI throughout.
Lower-case g, d and b denote magnitudes of VGS, VDS and VSB. Re-bias at each
temperature for i = total_uA * 1e-6 / N (A per unit). Multiply all five
unit derivatives and capacitances by N. Parallel units have identical
terminal voltages, individual junctions, and additive admittances.

Channel current and derivatives
-------------------------------
Use a smooth charge-sheet overdrive U = h * log(1 + exp((g - v0)/h)),
where h = 2*n*k*T/q and T = degrees_C + 273.15 K (298.15 or 300.15 K).
U and h are in V. Its gate derivative is s = 1 - exp(-U/h). In weak
inversion the squared overdrive gives gm/i -> 1/(n*k*T/q).
With E = critical_field * L (V), integrate a linearly falling inversion
sheet to x with a series high-field velocity reduction 1/(1 + x/E).
The resulting profile is F = x*(U - x/2)/(1 + x/E), in V^2.
Its stationary point solves U = x + x^2/(2*E), giving
VDSAT = 2*U/(1 + sqrt(1 + 2*U/E)). Set x = min(d,VDSAT).
Let D = 1 - exp(-d/(k*T/q)) enforce source/drain diffusion balance
and C = 1 + d/VA add channel-length modulation. Then i = beta*F*D*C.
VA is proportional to L, so the same drain increment modulates a
smaller fraction of a long channel.

At T0 = 300.15 K, W = the anchor width and VSB = 0, choose v0 so
the ratio of the two F*D*C values equals the ratio of the frozen full
drive current and constant-current threshold anchors for that length.
Use signed anchor gate/drain magnitudes. The threshold current is the
anchor criterion times W/L, and drive is abs(ID/W) times anchor width.
beta0 (A/V^2) is the drive current divided by its F*D*C. With body bias
and temperature use v0 = v0_anchor + gamma*(sqrt(psi+b) - sqrt(psi))
+ threshold_tc*(T-T0), and beta = beta0*(W/W_anchor)*(T0/T)^mobility_power.
Both solves are monotone bisections to binary64 precision on their brackets.

With D, S and B fixed, gm_unit = beta * D*C * x*s/(1+x/E).
With G, S and B fixed, gds_unit = beta * (
 F_x*D*C + F*(exp(-d/(k*T/q))/(k*T/q)*C + D/VA)).
F_x = (U - x - x^2/(2*E))/(1+x/E)^2 below VDSAT and zero in saturation.
At the stationary point, x following U contributes no first derivative.
Signed ID and the signed gate/drain voltages reverse together for pMOS,
giving positive Re(YDG) and de-embedded Re(YDD) for both polarities.

Quasi-static gate and junction capacitance
-----------------------------------------
Cox = epsilon0*EPSROX/TOXE (F/m^2) uses the frozen electrical oxide
assumptions. With a = x/VDSAT, interpolate the intrinsic charge-sheet
limits from (1/2,1/2) for a uniform inversion sheet to (2/3,0) for a
pinched-off sheet. The gate-charge sensitivity s suppresses this
inversion contribution in weak inversion. alphaS = s*(1/2 + a/6)
and alphaD = s*(1-a)/2. CgX_unit = Cox*W*L*alphaX + W*eX (F), where
eX = Cox times the equivalent overlap/fringe length (F/m).
Use G<-S and G<-D with other terminals individually AC clamped.

For Cdb use A = extension*W (m^2), P_iso = W + 2*extension (m)
and P_gate = W (m) from the rectangular drawn drain. The extension
is the active-to-gate distance, measured by rectangle integration in
checks/models/junction/layout.py for the channel layout used by both
thick-oxide PCells. For each of area, isolation edge and gate edge,
phi_k(T) = phi_k(T0) + phi_tc*(T-T0), j_k0(T) = j_k0(T0) *
(phi_k(T0)/phi_k(T))^m_k, and j_k(VR,T) = j_k0(T)*(1+VR/phi_k(T))^-m_k.
VR = abs(VDS+VSB) in V, j_area is in F/m^2, both edge densities
are in F/m, and m is dimensionless. This is the differential depletion
capacitance law with fixed grading and a temperature-shifted potential.
Cdb_unit = A*j_area + P_iso*j_iso + P_gate*j_gate. Drive D and sense B
with G, S and B AC clamped. Score the same-instance VGS=0 B<-D reading
at the same VDS, VSB, VDB, temperature and frequency in every regime.
Use on-state B<-D only as a saturation cross-check. Below VDSAT
it can include a substantial intrinsic -dQb/dVD. D<-B is refused.

The charge and transport equations are quasi-static. The local transit
scale estimated from unit gm and inversion gate capacitance is well below
the shortest sampled period, and the ideal external load is removed as a
complex admittance. Use identical analytical values at the three declared
frequencies and check their measured consistency. Coverage is discrete.
"""

from collections import defaultdict
from decimal import Decimal
from functools import cache
from hashlib import sha256
import json
from math import exp, expm1, isfinite, log1p, sqrt
from pathlib import Path
import re
from types import MappingProxyType
from typing import NamedTuple

from checks.models.thkox import ac_grid, criteria

ROOT = ac_grid.ROOT
TABLE_DIR = Path("models/targets/thkox/ac13")
MANIFEST = TABLE_DIR / "SHA256SUMS"
CRITERIA_FILE = Path("checks/models/thkox/ac_criteria.py")
# The manifest hashes this source with only the digest field zeroed. All
# remaining bytes are covered, and the embedded digest is checked separately.
MANIFEST_SHA256 = "2bc32c4972af8429cde38ceb2b10eddd3f55060fcdb9b11019e750f760dc8695"

DC_PINS = {
    "nmos": "c0037a9e1fb852dd48ed37e9fa338d7e0dd400c731af8bd661f8016b3cab5803",
    "pmos": "78212876baa774f5361f4ff51e9b9ca9553dfd612028e2dea82d8e246d27a507",
}
POLARITY_SIGN = {"nmos": 1, "pmos": -1}
KEY_FIELDS = ("temperature_C", *ac_grid.ComparisonKey._fields)

# k (J/K) and q (C) are exact SI constants. Epsilon0 (F/m) is rounded
# to ten significant digits. The drain extension (m) is drawn geometry.
K_OVER_Q = 1.380649e-23 / 1.602176634e-19
EPSILON0 = 8.854187818e-12
T0_K = 300.15
DRAIN_EXTENSION_M = 165e-9

# Channel coefficients are project values, shared by both polarities.
# Use moderate weak-inversion slope and light effective body coupling.
# The low critical field gives stronger velocity reduction over the short
# channel. The drive anchors set the individual polarities' beta scales.
SLOPE_FACTOR = 1.45
CRITICAL_FIELD_V_PER_M = 8e5
EARLY_FIELD_V_PER_M = 8 / 180e-9
BODY_POTENTIAL_V = 0.70
BODY_COUPLING_SQRT_V = 0.14
THRESHOLD_TC_V_PER_K = -1e-3
MOBILITY_POWER = 1.5  # lattice scattering reduces mobility as T rises
EDGE_LENGTH_M = 8e-9  # project value for each gate edge's overlap and fringe

# Project values. Area density represents a depletion width of order
# 0.1 um in silicon. Smaller lateral junction widths set the edge scales.
# Use an abrupt area junction and more graded sidewalls. The gate edge and
# isolation edge have separate scales to allow different depletion shapes.
# Each tuple is (zero-bias density at T0, phi at T0 in V, grading exponent).
JUNCTION = {
    "nmos": ((9e-4, 0.85, 0.5), (1.6e-10, 0.75, 1 / 3), (2.2e-10, 0.80, 0.4)),
    "pmos": ((8e-4, 0.80, 0.5), (1.8e-10, 0.70, 1 / 3), (2.0e-10, 0.75, 0.4)),
}
JUNCTION_PHI_TC_V_PER_K = -1.5e-3  # project value for decreasing built-in potential


class Refusal(ValueError):
    """A loaded AC reference or measurement failed validation."""


class Observable(NamedTuple):
    drive: str
    sense: str
    extract: str
    unit: str
    relative: float
    floor: float


# Project-value predictive bands for the analytical approximations.
# Output slope and drainward gate charge carry the broadest relative
# bands because channel pinch-off and edge terms are weakly constrained.
# Floors are absolute bank SI units. They preserve a meaningful tolerance
# when a percentage of a small derivative or capacitance is too small.
OBSERVABLES = MappingProxyType({
    "gm": Observable("G", "D", "Re(YDG)", "S", 0.40, 2e-8),
    "gds": Observable("D", "D", "Re(YDD)", "S", 0.50, 1e-8),
    "Cgs": Observable("S", "G", "-Im(YGS)/omega", "F", 0.35, 2e-17),
    "Cgd": Observable("D", "G", "-Im(YGD)/omega", "F", 0.45, 2e-17),
    "Cdb": Observable("D", "B", "-Im(YBD)/omega", "F", 0.40, 2e-17),
})

# Separate measurement allowances, all project values. The bias and load
# budgets are small compared with the physical acceptance bands.
BIAS_CURRENT_RELATIVE = 1e-5
BIAS_UNIT_CURRENT_FLOOR_A = 1e-12
BIAS_VOLTAGE_RESIDUAL_V = 1e-6
LOAD_RELATIVE = 1e-6
LOAD_ADMITTANCE_FLOOR_S = 1e-10
FREQUENCIES_HZ = (100_000, 300_000, 1_000_000)
FREQUENCY_RELATIVE = 0.02
TEMPERATURES_C = (25, 27)
TEMPERATURE_RELATIVE = 0.05
CONSISTENCY_FLOOR_FRACTION = 0.20
CDB_SATURATION_RELATIVE = 0.20


def _finite(value):
    if not isinstance(value, (int, float, Decimal)) or isinstance(value, bool):
        return False
    try:
        return isfinite(value)
    except (OverflowError, ValueError):
        return False


def _width(target, relative, floor):
    return max(relative * abs(target), floor)


def band(observable, target):
    """Signed, inclusive limits with half-width max(relative*abs(target), SI floor)."""
    if not _finite(target):
        raise Refusal(f"BAND.{observable}: nonfinite target")
    spec = OBSERVABLES[observable]
    target = float(target)
    width = _width(target, spec.relative, spec.floor)
    return target - width, target + width


def accepts(observable, target, observed):
    lo, hi = band(observable, target)
    return _finite(observed) and lo <= float(observed) <= hi


def bias_residual_ok(point, signed_unit_current_A, voltage_residuals_V):
    """Check solved current per unit and all D/G/S/B clamp voltage residuals.

    Voltage residuals are observed minus requested at each terminal. The
    grid's signed reach and bracket checks apply separately.
    """
    current = float(point.signed_unit_uA) * 1e-6
    return (
        _finite(signed_unit_current_A)
        and point.sign * signed_unit_current_A > 0
        and abs(float(signed_unit_current_A) - current)
        <= _width(current, BIAS_CURRENT_RELATIVE, BIAS_UNIT_CURRENT_FLOOR_A)
        and voltage_residuals_V.keys() == set("DGSB")
        and all(_finite(v) and abs(v) <= BIAS_VOLTAGE_RESIDUAL_V
                for v in voltage_residuals_V.values())
    )


def deembed_gds(point, loaded_YDD, metered_load_YDD):
    """Check complex load and loaded-plane readings in S, then return Re(YDD)-Re(load)."""
    expected = point.drain_load.admittance(point.comparison_key.frequency_Hz)
    if not all(_finite(y.real) and _finite(y.imag) for y in (loaded_YDD, metered_load_YDD)):
        raise Refusal("LOAD.residual: nonfinite drain admittance")
    if abs(metered_load_YDD - expected) > _width(expected, LOAD_RELATIVE, LOAD_ADMITTANCE_FLOOR_S):
        raise Refusal("LOAD.residual: metered drain load differs from 1/R + j*omega*C")
    return point.drain_load.deembed_YDD(loaded_YDD, point.comparison_key.frequency_Hz).real


def frequency_consistent(observable, target, readings):
    """Require all three readings at one signed, settled operating point."""
    if readings.keys() != set(FREQUENCIES_HZ) or not all(map(_finite, readings.values())):
        return False
    if not _finite(target):
        return False
    readings = list(map(float, readings.values()))
    floor = CONSISTENCY_FLOOR_FRACTION * OBSERVABLES[observable].floor
    return max(readings) - min(readings) <= _width(float(target), FREQUENCY_RELATIVE, floor)


def temperature_consistent(observable, targets, readings):
    """Score (27 C minus 25 C) at a matched key and fixed bank current.

    Compare the signed measured difference to the signed reference difference.
    Its half-width uses the larger target magnitude and an absolute SI floor.
    """
    if targets.keys() != set(TEMPERATURES_C) or readings.keys() != targets.keys():
        return False
    if not all(map(_finite, (*targets.values(), *readings.values()))):
        return False
    low, high = (float(targets[t]) for t in TEMPERATURES_C)
    obs_low, obs_high = (float(readings[t]) for t in TEMPERATURES_C)
    floor = CONSISTENCY_FLOOR_FRACTION * OBSERVABLES[observable].floor
    half_width = _width(max(abs(low), abs(high)), TEMPERATURE_RELATIVE, floor)
    delta = high - low
    return delta - half_width <= obs_high - obs_low <= delta + half_width


def cdb_accepted(row, *, off_B_from_D, on_B_from_D=None):
    """Apply the junction band to the matched off-state B<-D reading.

    In saturation also bound the on/off difference with a separate project
    value (20% of the target magnitude or the Cdb acceptance floor).
    """
    target = row["targets"]["Cdb"]
    if not accepts("Cdb", target, off_B_from_D):
        return False
    if row["regime"] == "saturation":
        return _finite(on_B_from_D) and abs(float(on_B_from_D) - float(off_B_from_D)) <= _width(
            float(target), CDB_SATURATION_RELATIVE, OBSERVABLES["Cdb"].floor)
    return row["regime"] == "below_vdsat"


class Channel(NamedTuple):
    profile_V2: float
    gate_derivative_V: float
    drain_derivative_V: float
    charge_slope: float
    saturation_V: float
    drop_V: float


def _channel(g, d, v0, length, temperature):
    ut = K_OVER_Q * temperature
    h = 2 * SLOPE_FACTOR * ut
    u = h * log1p(exp((g - v0) / h))
    s = -expm1(-u / h)
    e = CRITICAL_FIELD_V_PER_M * length
    va = EARLY_FIELD_V_PER_M * length
    saturation = 2 * u / (1 + sqrt(1 + 2 * u / e))
    x = min(d, saturation)
    velocity = 1 + x / e
    profile = x * (u - x / 2) / velocity
    profile_d = (u - x - x*x / (2 * e)) / velocity**2 if d < saturation else 0
    diffusion = -expm1(-d / ut)
    modulation = 1 + d / va
    gain = diffusion * modulation
    return Channel(profile * gain, x * s / velocity * gain,
                   profile_d * gain + profile * (exp(-d / ut) / ut * modulation + diffusion / va),
                   s, saturation, x)


def _solve(function, target, lo, hi):
    if not function(lo) < target < function(hi):
        raise Refusal("ANALYTICAL.bracket: current or anchor ratio is outside the reference bracket")
    for _ in range(56):
        mid = (lo + hi) / 2
        if function(mid) < target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


@cache
def _calibrate(length_nm, width_nm, vth, low_d, criterion, g_full, d_full, drive_A_per_m):
    length = length_nm * 1e-9
    width = width_nm * 1e-9
    current_at_threshold = criterion * width / length
    current_on = drive_A_per_m * width

    def ratio(v0):
        on = _channel(g_full, d_full, v0, length, T0_K).profile_V2
        threshold = _channel(vth, low_d, v0, length, T0_K).profile_V2
        return on / threshold

    v0 = _solve(ratio, current_on / current_at_threshold, 0, g_full)
    beta0 = current_on / _channel(g_full, d_full, v0, length, T0_K).profile_V2
    return v0, beta0


def _junction(polarity, width, reverse_voltage, delta_K):
    densities = []
    for j0, phi0, m in JUNCTION[polarity]:
        phi = phi0 + JUNCTION_PHI_TC_V_PER_K * delta_K
        densities.append(j0 * (phi0 / phi)**m * (1 + reverse_voltage / phi)**(-m))
    geometry = (DRAIN_EXTENSION_M * width, width + 2 * DRAIN_EXTENSION_M, width)
    return sum(size * density for size, density in zip(geometry, densities, strict=True))


def reference_row(point, polarity, dc_rows):
    """Recompute one bank row using only its grid key and the five frozen DC rows."""
    oxide, *anchors = dc_rows
    key = point.comparison_key
    threshold, drive = [r for r in anchors if r["condition"]["L_nm"] == [key.L_nm]]
    tc, dc = threshold["condition"], drive["condition"]
    width, length = float(key.W_nm) * 1e-9, key.L_nm * 1e-9
    d, b = abs(float(key.VDS_V)), abs(float(key.VSB_V))
    anchor_width_nm = tc["W_nm"]
    # The anchor's uA/um is numerically equal to A/m.
    v0, beta = _calibrate(key.L_nm, anchor_width_nm, abs(float(threshold["value"])),
                          abs(float(tc["VDS_V"])), float(tc["criterion_A_per_W_L"]),
                          abs(float(dc["VGS_V"])), abs(float(dc["VDS_V"])),
                          abs(float(drive["value"])))
    temperature = point.temperature_C + 273.15
    delta_K = temperature - T0_K
    v0 += BODY_COUPLING_SQRT_V * (sqrt(BODY_POTENTIAL_V + b) - sqrt(BODY_POTENTIAL_V))
    v0 += THRESHOLD_TC_V_PER_K * delta_K
    beta *= width / (anchor_width_nm * 1e-9) * (T0_K / temperature)**MOBILITY_POWER

    def current(gate):
        return beta * _channel(gate, d, v0, length, temperature).profile_V2

    g = _solve(current, float(point.unit_uA) * 1e-6, 0, abs(float(point.gate_end_VGS_V)))
    channel = _channel(g, d, v0, length, temperature)
    a = channel.drop_V / channel.saturation_V
    cox = EPSILON0 * float(oxide["condition"]["EPSROX"]) / (float(oxide["value"]) * 1e-9)
    area_cap = cox * width * length
    edge_cap = cox * width * EDGE_LENGTH_M
    values = {
        "gm": beta * channel.gate_derivative_V,
        "gds": beta * channel.drain_derivative_V,
        "Cgs": area_cap * channel.charge_slope * (1 / 2 + a / 6) + edge_cap,
        "Cgd": area_cap * channel.charge_slope * (1 - a) / 2 + edge_cap,
        "Cdb": _junction(polarity, width, abs(float(key.VDS_V + key.VSB_V)), delta_K),
    }
    return {
        "key": [point.temperature_C, *key],
        "N": point.N,
        "regime": "saturation" if d >= channel.saturation_V else "below_vdsat",
        "VGS_reference_V": point.sign * g,
        "VDSAT_magnitude_V": channel.saturation_V,
        "targets": {name: point.N * value for name, value in values.items()},
    }


def table_path(polarity, use):
    prefix = {"nmos": "n", "pmos": "p"}[polarity]
    if use not in ("fit", "holdout"):
        raise Refusal("USE.table: require fit or holdout")
    return TABLE_DIR / f"{prefix}-{use}.json"


TABLE_FILES = frozenset(table_path(p, use) for p in POLARITY_SIGN for use in ("fit", "holdout"))
COMMON_FILES = frozenset({
    CRITERIA_FILE,
    Path("checks/models/thkox/ac_grid.py"),
    Path("devices/thkox/ac_range.json"),
    Path("devices/thkox/nfet_thkox.json"),
    Path("devices/thkox/pfet_thkox.json"),
    Path("devices/thkox/loaded_range.json"),
})
FROZEN_FILES = TABLE_FILES | COMMON_FILES


def frozen_file_digest(path, content):
    """Hash bytes, zeroing only the self-referential manifest digest in this module."""
    if path == CRITERIA_FILE:
        content, count = re.subn(rb'^MANIFEST_SHA256 = "[0-9a-f]{64}"$',
                                 b'MANIFEST_SHA256 = "' + b'0' * 64 + b'"', content, flags=re.M)
        if count != 1:
            raise Refusal("PIN.criteria: expected one manifest digest field")
    return sha256(content).hexdigest()


def verify_manifest(root=ROOT, *, files=FROZEN_FILES):
    """Authenticate the whole index and read only the requested pinned file bytes."""
    content = (root / MANIFEST).read_bytes()
    if sha256(content).hexdigest() != MANIFEST_SHA256:
        raise Refusal("PIN.manifest: frozen SHA256SUMS digest differs")
    entries = {}
    for line in content.decode("ascii").splitlines():
        digest, name = line.split("  ", 1)
        path = Path(name)
        if path in entries or re.fullmatch("[0-9a-f]{64}", digest) is None:
            raise Refusal("PIN.inventory: malformed or duplicate manifest entry")
        entries[path] = digest
    if entries.keys() != FROZEN_FILES or not files <= FROZEN_FILES:
        raise Refusal("PIN.inventory: unexpected pinned file set")

    verified = {}
    pin_line = f'MANIFEST_SHA256 = "{MANIFEST_SHA256}"'.encode()
    for path in sorted(files):
        data = (root / path).read_bytes()
        if frozen_file_digest(path, data) != entries[path]:
            raise Refusal(f"PIN.file: digest differs for {path}")
        if path == CRITERIA_FILE and pin_line not in data.splitlines():
            raise Refusal("PIN.criteria: embedded manifest digest differs")
        verified[path] = data
    return verified


def read_dc_rows(polarity, root=ROOT):
    """Read the fixed oxide and four scored DC rows from the original pinned bytes."""
    path = TABLE_DIR.parent / f"{polarity}.json"
    content = (root / path).read_bytes()
    if sha256(content).hexdigest() != DC_PINS[polarity]:
        raise Refusal("DC.source: frozen 1.2 target bytes differ")
    return criteria.fit_rows(json.loads(content, parse_float=Decimal))


def _point_map(grid, polarity, use):
    fit = use == "fit"
    return {point.key: point for point in grid
            if point.sign == POLARITY_SIGN[polarity] and (point.use == "fit") == fit}


def _observable_specs():
    return {
        name: dict(drive=spec.drive, sense=spec.sense, extract=spec.extract, unit=spec.unit,
                   ac_clamps=sorted(set("DGSB") - {spec.drive}))
        for name, spec in OBSERVABLES.items()
    }


CDB_REFERENCE = {
    "VGS_V": 0,
    "match": ["instance", "VDS", "VSB", "VDB", "temperature", "frequency"],
    "on_state_cross_check": "saturation",
}


def reference_table(polarity, use, grid, dc_rows):
    """Generate one freeze table from the analytical basis and the declared grid."""
    table_path(polarity, use)
    table = {
        "schema_version": 1,
        "release": "1.3",
        "polarity": polarity,
        "use": use,
        "class": "project value",
        "basis": str(CRITERIA_FILE),
        "operating_grid": ac_grid.DECLARATION,
        "value_scope": "identical isolated parallel bank, SI units",
        "key_fields": list(KEY_FIELDS),
        "observables": _observable_specs(),
        "Cdb_reference": CDB_REFERENCE,
    }
    if use == "fit":
        table["dc_objective"] = {
            "release": "1.2",
            "source": str(TABLE_DIR.parent / f"{polarity}.json"),
            "sha256": DC_PINS[polarity],
            "rows": dc_rows,
        }
    table["rows"] = [reference_row(point, polarity, dc_rows)
                     for point in _point_map(grid, polarity, use).values()]
    return table


def validate_table(table, polarity, use, grid, *, dc_rows=None):
    """Join a decoded table to exact grid keys and return its keyed rows.

    The byte guard is separate so the same schema checks can be used while
    constructing a freeze and while diagnosing an altered table.
    """
    table_path(polarity, use)
    if (table.get("schema_version"), table.get("release"), table.get("polarity"), table.get("use")) != (
            1, "1.3", polarity, use):
        raise Refusal("TABLE.identity: release, polarity or use differs")
    if table.get("key_fields") != list(KEY_FIELDS):
        raise Refusal("KEY.fields: operating key fields differ")
    specs = table.get("observables", {})
    if specs.keys() != OBSERVABLES.keys():
        raise Refusal("OBSERVABLE.inventory: expected gm, gds, Cgs, Cgd and Cdb")
    for name, expected in _observable_specs().items():
        if specs[name] != expected:
            raise Refusal(f"OBSERVABLE.{name}: require {expected['sense']}<-{expected['drive']}"
                          f" using {expected['extract']} in {expected['unit']} with declared clamps")
    if table.get("Cdb_reference") != CDB_REFERENCE:
        raise Refusal("OBSERVABLE.Cdb: require matched off-state B<-D and saturation cross-check")

    if use == "fit":
        expected_projection = {"release": "1.2", "source": str(TABLE_DIR.parent / f"{polarity}.json"),
                               "sha256": DC_PINS[polarity], "rows": dc_rows}
        if dc_rows is None or table.get("dc_objective") != expected_projection:
            raise Refusal("DC.projection: objective differs from frozen 1.2 oxide and DC rows")
    elif "dc_objective" in table:
        raise Refusal("USE.objective: DC rows belong only to the fit table")

    points = _point_map(grid, polarity, use)
    rejected = _point_map(grid, polarity, "holdout") if use == "fit" else {}
    rows = {}
    for row in table["rows"]:
        raw_key = row.get("key", [])
        if not isinstance(raw_key, list) or len(raw_key) != len(KEY_FIELDS):
            raise Refusal("KEY.fields: operating key fields differ")
        temperature, wrapper, w, length, nf, m, body, vds, vsb, total, frequency = raw_key
        if (any(type(x) is not int for x in (temperature, length, nf, m, total, frequency))
                or not isinstance(wrapper, str) or not isinstance(body, str)
                or not all(map(_finite, (w, vds, vsb)))):
            raise Refusal("KEY.fields: invalid operating key field type")
        sign = POLARITY_SIGN[polarity]
        if sign * vds <= 0 or sign * vsb < 0:
            raise Refusal("SIGN.bias: VDS and VSB must have the declared polarity")
        key = temperature, ac_grid.ComparisonKey(*raw_key[1:])
        if key in rejected:
            raise Refusal("USE.holdout: withheld operating key in fit objective")
        if key in rows:
            raise Refusal("KEY.duplicate: repeated operating key")
        point = points.get(key)
        if point is None:
            raise Refusal("KEY.unexpected: operating key is outside the declared table")
        _validate_row(row, point)
        rows[key] = row
    if rows.keys() != points.keys():
        raise Refusal("KEY.missing: required operating key is absent")
    return rows


def _validate_row(row, point):
    if type(row.get("N")) is not int or row["N"] != point.N:
        raise Refusal("BANK.count: require the frozen grid count")
    gate = row.get("VGS_reference_V")
    if not _finite(gate) or not 0 < point.sign * gate < point.sign * point.gate_end_VGS_V:
        raise Refusal("SIGN.bias: reference VGS must be inside the signed gate bracket")
    vdsat = row.get("VDSAT_magnitude_V")
    if not _finite(vdsat) or vdsat <= 0:
        raise Refusal("REGIME.VDSAT: saturation voltage magnitude must be positive and finite")
    regime = "saturation" if abs(point.comparison_key.VDS_V) >= vdsat else "below_vdsat"
    if row.get("regime") != regime:
        raise Refusal("REGIME.VDSAT: regime disagrees with the drain and saturation voltages")
    targets = row.get("targets", {})
    if targets.keys() != OBSERVABLES.keys():
        raise Refusal("OBSERVABLE.inventory: expected gm, gds, Cgs, Cgd and Cdb")
    for name, value in targets.items():
        if not _finite(value):
            raise Refusal(f"TARGET.{name}: reference must be finite")
        if value <= 0:
            raise Refusal(f"SIGN.{name}: reference must be positive for either polarity")


def temperature_pairs(*tables):
    """Join validated tables by polarity/wrapper, W, L, NF, M, body, biases, |ID|, f and N."""
    pairs = defaultdict(dict)
    for table in tables:
        for (temperature, key), row in table.items():
            pair = pairs[key, row["N"]]
            if temperature in pair:
                raise Refusal("KEY.duplicate: repeated temperature operating key")
            pair[temperature] = row
    for pair in pairs.values():
        if pair.keys() != set(TEMPERATURES_C):
            missing = sorted(set(TEMPERATURES_C) - pair.keys())
            raise Refusal(f"TEMPERATURE.pair: missing {missing[0]} C partner")
    return dict(pairs)


def _read_table(polarity, use, root):
    path = table_path(polarity, use)
    verified = verify_manifest(root, files=COMMON_FILES | {path})
    dc_rows = read_dc_rows(polarity, root) if use == "fit" else None
    table = json.loads(verified[path], parse_float=Decimal)
    rows = validate_table(table, polarity, use, ac_grid.read_grid(root), dc_rows=dc_rows)
    return rows, dc_rows


def read_fit(polarity, root=ROOT):
    """Return the authenticated, keyed AC objective and its frozen DC projection.

    No withheld table is opened. A separate read_holdout call is required
    to obtain held-back rows for validation.
    """
    return _read_table(polarity, "fit", root)


def read_holdout(polarity, root=ROOT):
    """Return authenticated held-back rows for validation after fitting."""
    rows, _ = _read_table(polarity, "holdout", root)
    return rows
