# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Load the four v4.0 technology records without following symlinks.

The legacy banked IO Liberty reference is 1.80 V at 25 °C. The ff_125c IO
rail of 1.98 V at 125 °C is a v4.0 project assumption.

Package profiles describe one connection with series R and L and a shunt C
from the die-side terminal to the return. The profile band applies to all
three elements. Substrate layers run from the
surface down. Vertical resistance is the layer's area product divided by the
cross-sectional area in square micrometres. Layer uncertainty scales both
resistances together. DNW multiplies the coupled signal amplitude.

Global corner coordinates shift absolute VT magnitudes in sigma units for
nMOS and pMOS. The same per-sigma scale and the given n/p correlation define
the covariance for global sampling. For equal-area pairs, the Pelgrom
coefficients give pair-difference sigma by division by the square root of
active area per device in square micrometres. Independent per-device draws
use that sigma divided by sqrt(2). Core MOS coefficients apply at their
three discrete drawn lengths.
The 50 nm entries in `variation.json` are the source's 40 nm rows, mapped
by project choice.

The spatial field uses the squared-exponential correlation
exp(-distance**2 / (2 * correlation_length_um**2)). Its RFF angular wave
vectors are normal with standard deviation 1 / correlation_length_um per
axis. The gradient adds a signed VT-magnitude shift along each wafer axis.
"""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from sys import float_info


TECH_DIR = Path(__file__).absolute().parent
PROCESS_CORNERS = ("tt", "ss", "ff", "sf", "fs")
PROFILES = ("nominal", "low_inductance", "high_inductance")
LAYERS = ("surface", "epitaxial", "bulk")
CORE_MOS = ("nfet_core", "pfet_core")
OTHER_MOS = ("nfet_hvt", "pfet_hvt", "nfet_thkox", "pfet_thkox")
HART_SOURCE = "sources/hart-2020-cryo-mismatch.json"
PASSIVE_QUANTITIES = {
    "res_poly": "resistance",
    "cap_mom": "capacitance",
    "var_nmos": "capacitance",
    "ind_spiral": "inductance",
    "dio_np": "saturation_current",
    "dio_pn": "saturation_current",
}


def _require(condition, path, message):
    if not condition:
        raise ValueError(f"{path}: {message}")


def _fields(record, path, *names):
    _require(isinstance(record, dict), path, "expected an object")
    missing = set(names) - record.keys()
    unknown = record.keys() - set(names)
    _require(not (missing or unknown), path,
             f"missing keys {sorted(missing)}, unknown keys {sorted(unknown)}")


def _number(value, path, *, positive=False):
    _require(type(value) in (int, float) and -float_info.max <= value <= float_info.max,
             path, "expected a finite number")
    if positive:
        _require(value > 0, path, "expected a positive number")
    return value


def _positive_fields(record, path, *names):
    for name in names:
        _number(record[name], f"{path}.{name}", positive=True)


def _literal(value, expected, path):
    _require(type(value) is type(expected) and value == expected, path, f"expected {expected!r}")


def _exact_number(value, expected, path):
    _require(_number(value, path) == expected, path, f"expected {expected!r}")


def _project(record, path):
    _literal(record["provenance"], "project_value", f"{path}.provenance")


def _band(record, path, *, strict=False):
    _fields(record, path, "min_mult", "max_mult", "provenance")
    _positive_fields(record, path, "min_mult", "max_mult")
    low, high = record["min_mult"], record["max_mult"]
    if strict:
        _require(low < 1 < high, path, "multipliers must strictly enclose 1")
    else:
        _require(low <= 1 <= high, path, "multipliers must enclose 1")
    _project(record, path)


def _validate_pvt(record):
    _fields(record, "pvt", "schema_version", "provenance", "legacy_io_characterization_v",
            "legacy_io_characterization_temperature_c", "corners")
    _project(record, "pvt")
    _exact_number(record["legacy_io_characterization_v"], 1.8, "pvt.legacy_io_characterization_v")
    _exact_number(record["legacy_io_characterization_temperature_c"], 25,
                  "pvt.legacy_io_characterization_temperature_c")
    corners = record["corners"]
    _fields(corners, "pvt.corners", *PROCESS_CORNERS, "ff_125c")
    fields = ("process", "core_v", "io_v", "temperature_c")
    for name, corner in corners.items():
        path = f"pvt.corners.{name}"
        if name == "ff_125c":
            _fields(corner, path, *fields, "provenance")
            _project(corner, path)
            _literal(corner["process"], "ff", f"{path}.process")
        else:
            _fields(corner, path, *fields)
            _literal(corner["process"], name, f"{path}.process")
        _positive_fields(corner, path, "core_v", "io_v")
        path += ".temperature_c"
        envelope = corner["temperature_c"]
        _fields(envelope, path, "min", "nom", "max")
        low, nominal, high = (_number(envelope[k], f"{path}.{k}") for k in ("min", "nom", "max"))
        _require(low <= nominal <= high, path, "expected min <= nom <= max")
        _require((low, high) == (-40, 125), path, "expected the -40 through 125 °C envelope")
    _exact_number(corners["tt"]["io_v"], record["legacy_io_characterization_v"], "pvt.corners.tt.io_v")
    _exact_number(corners["ff"]["core_v"], 1.1, "pvt.corners.ff.core_v")
    leakage = corners["ff_125c"]
    path = "pvt.corners.ff_125c"
    _require(leakage["temperature_c"]["nom"] == leakage["temperature_c"]["max"],
             path, "expected the maximum temperature")
    _require(leakage["core_v"] == corners["ff"]["core_v"], path, "expected the ff core supply")
    _exact_number(leakage["io_v"], 1.98, f"{path}.io_v")


def _validate_package(record):
    _fields(record, "package", "schema_version", "provenance", "topology", "profiles")
    _project(record, "package")
    _literal(record["topology"], "series_rl_die_shunt_c", "package.topology")
    profiles = record["profiles"]
    _fields(profiles, "package.profiles", *PROFILES)
    for name, profile in profiles.items():
        path = f"package.profiles.{name}"
        _fields(profile, path, "r_ohm", "l_nh", "c_pf", "uncertainty")
        _positive_fields(profile, path, "r_ohm", "l_nh", "c_pf")
        _band(profile["uncertainty"], f"{path}.uncertainty", strict=True)
    _require(profiles["low_inductance"]["l_nh"] < profiles["nominal"]["l_nh"] < profiles["high_inductance"]["l_nh"],
             "package.profiles", "expected increasing low, nominal and high inductance")


def _validate_substrate(record):
    _fields(record, "substrate", "schema_version", "provenance", "layers", "tap_coupling", "dnwell")
    _project(record, "substrate")
    layers = record["layers"]
    _require(isinstance(layers, list) and len(layers) == len(LAYERS),
             "substrate.layers", "expected surface, epitaxial and bulk layers")
    quantities = ("thickness_um", "sheet_r_ohm_per_square", "vertical_r_area_ohm_um2")
    for name, layer in zip(LAYERS, layers):
        path = f"substrate.layers.{name}"
        _fields(layer, path, "name", *quantities, "uncertainty")
        _literal(layer["name"], name, f"{path}.name")
        _positive_fields(layer, path, *quantities)
        _band(layer["uncertainty"], f"{path}.uncertainty")
    taps = record["tap_coupling"]
    _fields(taps, "substrate.tap_coupling", "pwell", "nwell")
    for name, tap in taps.items():
        path = f"substrate.tap_coupling.{name}"
        _fields(tap, path, "layer", "r_ohm", "uncertainty")
        _require(tap["layer"] in LAYERS, f"{path}.layer", "expected a substrate layer name")
        _positive_fields(tap, path, "r_ohm")
        _band(tap["uncertainty"], f"{path}.uncertainty")
    path = "substrate.dnwell"
    dnwell = record["dnwell"]
    _fields(dnwell, path, "coupling_amplitude_multiplier", "uncertainty")
    _positive_fields(dnwell, path, "coupling_amplitude_multiplier")
    _band(dnwell["uncertainty"], f"{path}.uncertainty")
    _require(dnwell["coupling_amplitude_multiplier"] * dnwell["uncertainty"]["max_mult"] <= 1,
             path, "coupling must stay at or below 1 over the uncertainty band")


def _validate_global(record):
    path = "variation.global"
    _fields(record, path, "provenance", "vt_magnitude_v_per_sigma", "n_p_correlation", "corner_shifts_sigma")
    _project(record, path)
    _positive_fields(record, path, "vt_magnitude_v_per_sigma")
    correlation = _number(record["n_p_correlation"], f"{path}.n_p_correlation")
    _require(-1 <= correlation <= 1, f"{path}.n_p_correlation", "expected a correlation from -1 to 1")
    shifts = record["corner_shifts_sigma"]
    _fields(shifts, f"{path}.corner_shifts_sigma", *PROCESS_CORNERS)
    for name, shift in shifts.items():
        corner = f"{path}.corner_shifts_sigma.{name}"
        _fields(shift, corner, "n", "p")
        for polarity, speed in zip(("n", "p"), name):
            field = f"{corner}.{polarity}"
            value = _number(shift[polarity], field)
            sign = (value > 0) - (value < 0)
            _require(sign == {"f": -1, "t": 0, "s": 1}[speed], field, "shift sign disagrees with corner")


def _validate_local(record):
    path = "variation['local']"
    _fields(record, path, "reference_temperature_k", "temperature_dependence", "mos", "passives")
    _exact_number(record["reference_temperature_k"], 300, f"{path}.reference_temperature_k")
    _literal(record["temperature_dependence"], "unevaluated", f"{path}.temperature_dependence")
    mos = record["mos"]
    _fields(mos, f"{path}.mos", *CORE_MOS, *OTHER_MOS)
    quantities = ("A_VT_mv_um", "A_beta_pct_um")
    for family in CORE_MOS:
        name = f"{path}.mos.{family}"
        item = mos[family]
        _fields(item, name, "provenance", "by_drawn_length_nm")
        _literal(item["provenance"], HART_SOURCE, f"{name}.provenance")
        by_length = item["by_drawn_length_nm"]
        _fields(by_length, f"{name}.by_drawn_length_nm", "50", "120", "400")
        for length, values in by_length.items():
            entry = f"{name}.by_drawn_length_nm.{length}"
            _fields(values, entry, *quantities)
            _positive_fields(values, entry, *quantities)
    for family in OTHER_MOS:
        name = f"{path}.mos.{family}"
        item = mos[family]
        _fields(item, name, *quantities, "provenance")
        _positive_fields(item, name, *quantities)
        _project(item, name)
    passives = record["passives"]
    _fields(passives, f"{path}.passives", *PASSIVE_QUANTITIES)
    for device, quantity in PASSIVE_QUANTITIES.items():
        name = f"{path}.passives.{device}"
        item = passives[device]
        _fields(item, name, "quantity", "A_relative_pct_um", "provenance")
        _literal(item["quantity"], quantity, f"{name}.quantity")
        _positive_fields(item, name, "A_relative_pct_um")
        _project(item, name)


def _validate_variation(record):
    _fields(record, "variation", "schema_version", "global", "local", "spatial")
    _validate_global(record["global"])
    _validate_local(record["local"])
    path = "variation.spatial"
    spatial = record["spatial"]
    _fields(spatial, path, "provenance", "kernel", "correlation_length_um", "vt_magnitude_sigma_mv", "wafer_gradient")
    _project(spatial, path)
    _literal(spatial["kernel"], "squared_exponential", f"{path}.kernel")
    _positive_fields(spatial, path, "correlation_length_um", "vt_magnitude_sigma_mv")
    gradient = spatial["wafer_gradient"]
    path += ".wafer_gradient"
    components = ("vt_magnitude_x_mv_per_mm", "vt_magnitude_y_mv_per_mm")
    _fields(gradient, path, "origin", *components)
    _literal(gradient["origin"], "wafer_center", f"{path}.origin")
    for component in components:
        _number(gradient[component], f"{path}.{component}")


# Insertion order also defines the bundle digest's file order.
_VALIDATORS = {
    "pvt": _validate_pvt,
    "package": _validate_package,
    "substrate": _validate_substrate,
    "variation": _validate_variation,
}


def _unique_object(pairs):
    record = {}
    for key, value in pairs:
        _require(key not in record, "JSON", f"duplicate key {key!r}")
        record[key] = value
    return record


def _parse_float(token):
    return _number(float(token), "JSON")


def _reject_constant(token):
    raise ValueError(f"JSON: non-finite constant {token}")


@contextmanager
def _open_tech_directory(tech_dir):
    path = Path(tech_dir).absolute()
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    directory_fd = None
    try:
        anchor, *parts = path.parts
        directory_fd = os.open(anchor, flags)
        for part in parts:
            mode = os.fstat(directory_fd).st_mode
            _require(not (mode & stat.S_IWOTH) or mode & stat.S_ISVTX,
                     path, "world-writable ancestor directory must be sticky")
            child_fd = os.open(part, flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = child_fd
        _require(not (os.fstat(directory_fd).st_mode & stat.S_IWOTH),
                 path, "world-writable technology directory")
        yield directory_fd
    except OSError as error:
        raise ValueError(f"{path}: cannot open technology directory: {error}") from error
    finally:
        if directory_fd is not None:
            os.close(directory_fd)


def _load(name, directory_fd):
    filename = f"{name}.json"
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        try:
            mode = os.fstat(fd).st_mode
            _require(stat.S_ISREG(mode), filename, "expected a regular file")
            _require(not (mode & stat.S_IWOTH), filename, "world-writable schema file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read()
        finally:
            os.close(fd)
        record = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                            parse_float=_parse_float, parse_constant=_reject_constant)
        _VALIDATORS[name](record)
        _literal(record["schema_version"], 1, f"{name}.schema_version")
        return record, raw
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError(f"{filename}: {error}") from error


def load_schema(name, tech_dir=TECH_DIR):
    """Read one schema by stem: pvt, package, substrate or variation."""
    _require(isinstance(name, str) and name in _VALIDATORS, "schema", "unexpected schema name")
    with _open_tech_directory(tech_dir) as directory_fd:
        record, _ = _load(name, directory_fd)
        return record


def load_bundle(tech_dir=TECH_DIR):
    """Read all four schemas from one directory and key them by schema stem."""
    with _open_tech_directory(tech_dir) as directory_fd:
        return {name: _load(name, directory_fd)[0] for name in _VALIDATORS}


def bundle_digest(tech_dir=TECH_DIR):
    """Hash each validated file's name, NUL, decimal byte length, NUL and raw bytes."""
    digest = sha256()
    with _open_tech_directory(tech_dir) as directory_fd:
        for name in _VALIDATORS:
            _, raw = _load(name, directory_fd)
            digest.update(f"{name}.json\0{len(raw)}\0".encode("ascii"))
            digest.update(raw)
    return digest.hexdigest()
