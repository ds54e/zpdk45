# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read the approved wire corners from a selected installed kit."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re


FILENAME = 'extraction_corners.json'
INSTALLED = f'libs.tech/pex/{FILENAME}'
RELEASE = '1.4'
REFERENCE_TEMPERATURE_C = 27

# The declaration supplies values to consumers. These constants enforce the
# approved project values and scope recorded in docs/decisions.md.
_FACTORS = ('metal_sheet_r_multiplier', 'via_r_per_cut_multiplier',
            'interconnect_c_multiplier')
_ELBOW = 'metal10_elbow_excess_squares'
_APPROVED = {
    'low': (Decimal('0.90'), Decimal('0.85'), Decimal('0.95')),
    'typ': (Decimal('1'), Decimal('1'), Decimal('1')),
    'high': (Decimal('1.10'), Decimal('1.15'), Decimal('1.05')),
}
_APPROVED_ELBOW = Decimal('0.386')
_VERSION = re.compile(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)')
_METADATA = {
    'schema_version': 1,
    'release': RELEASE,
    'reference_temperature_c': REFERENCE_TEMPERATURE_C,
    'units': {**dict.fromkeys(_FACTORS, 'dimensionless'),
              'reference_temperature_c': 'degC', _ELBOW: 'squares per elbow'},
    'capacitance_terms': ['mutual', 'field_substrate'],
    'elbow_scope': {'layer': 'metal10', 'angle_deg': 90,
                    'geometry': 'isolated winding',
                    'reference': 'pin-centre length divided by width'},
    'provenance': {'class': 'PROJECT_VALUE', 'approved_on': '2026-11-28',
                   'decision': 'docs/decisions.md#wire-corners-and-spiral-bends'},
}


@dataclass(frozen=True)
class Corner:
    """Exact factors and the bend excess for one named wire corner at 27 °C."""

    selector: str
    metal_sheet_r_multiplier: Decimal
    via_r_per_cut_multiplier: Decimal
    interconnect_c_multiplier: Decimal  # Applies to mutual and field-substrate terms.
    metal10_elbow_excess_squares: Decimal


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate key {key!r}')
        result[key] = value
    return result


def _nonfinite(token):
    raise ValueError(f'nonfinite number {token}')


def _decode(data):
    return json.loads(data, parse_float=Decimal, parse_constant=_nonfinite,
                      object_pairs_hook=_unique_keys)


def _keys(value, expected, label):
    if not isinstance(value, dict):
        raise ValueError(f'{label}: expected an object')
    missing, extra = expected - value.keys(), value.keys() - expected
    if missing or extra:
        raise ValueError(f'{label}: missing keys {sorted(missing)}, extra keys {sorted(extra)}')


def _number(value, label):
    if type(value) not in (int, Decimal) or not Decimal(value).is_finite():
        raise ValueError(f'{label}: expected a finite number')
    return Decimal(value)


def _validate(document):
    _keys(document, {*_METADATA, 'corners'}, 'declaration')
    for key, approved in _METADATA.items():
        value = document[key]
        if type(value) is not type(approved) or value != approved:
            raise ValueError(f'{key}: expected {approved!r}')

    rows = document['corners']
    _keys(rows, _APPROVED.keys(), 'corners')
    result = {}
    for selector, values in rows.items():
        _keys(values, {*_FACTORS, _ELBOW}, selector)
        numbers = {field: _number(value, f'{selector}.{field}')
                   for field, value in values.items()}
        for field in _FACTORS:
            if numbers[field] <= 0:
                raise ValueError(f'{selector}.{field}: expected a positive factor')
        if numbers[_ELBOW] != _APPROVED_ELBOW:
            raise ValueError(f'{selector}.{_ELBOW}: expected the approved +0.386 squares')
        result[selector] = Corner(selector, **numbers)

    for index, field in enumerate(_FACTORS):
        low, typ, high = (getattr(result[selector], field) for selector in ('low', 'typ', 'high'))
        if typ != 1:
            raise ValueError(f'typ.{field}: expected a unit factor')
        if not low < typ < high:
            raise ValueError(f'{field}: expected low < typ < high')
        for selector, row in result.items():
            expected = _APPROVED[selector][index]
            if getattr(row, field) != expected:
                raise ValueError(f'{selector}.{field}: expected the approved factor {expected}')
    return result


def parse_corners(data, path):
    """Validate every row and its metadata before returning any values."""
    try:
        return _validate(_decode(data))
    except (ValueError, InvalidOperation) as exc:
        raise ValueError(f'{path}: {exc}') from exc


def load_corner(selector, *, kit_root, temperature_c=REFERENCE_TEMPERATURE_C, selected_version=None):
    """Read one row from the supplied kit's table, with no checkout fallback."""
    checkout_root = Path(__file__).resolve().parents[2]
    return _load_corner(selector, kit_root=kit_root, checkout_root=checkout_root,
                        temperature_c=temperature_c, selected_version=selected_version)


def _load_corner(selector, *, kit_root, checkout_root, temperature_c=REFERENCE_TEMPERATURE_C,
                 selected_version=None):
    kit_root = Path(kit_root)
    marker = kit_root / 'tech/kit.json'
    checkout_marker = checkout_root / 'tech/kit.json'
    error = f'{marker}: {FILENAME} requires kit release {RELEASE} or later matching the checkout'
    try:
        metadata = _decode(marker.read_bytes()) if marker.is_file() else None
        checkout = (metadata if marker.resolve() == checkout_marker.resolve()
                    else _decode(checkout_marker.read_bytes()))
        checkout_version = checkout.get('version') if isinstance(checkout, dict) else None
    except (OSError, ValueError, InvalidOperation, RuntimeError) as exc:
        raise ValueError(error) from exc
    if (not isinstance(checkout_version, str)
            or not _VERSION.fullmatch(checkout_version)
            or tuple(map(int, checkout_version.split('.'))) < (1, 4)
            or not isinstance(metadata, dict)
            or (selected_version is not None and selected_version != checkout_version)):
        raise ValueError(error)
    if metadata.get('version') != checkout_version:
        raise ValueError(f'{error}. The installed kit release differs from the checkout. '
                         'Build the selected kit with make pdk.')
    # Match release.selectable_versions without importing the checkout reader.
    for config in (checkout, metadata):
        if 'components' not in config and 'selectable_versions' not in config:
            continue
        pair = config.get('selectable_versions')
        if (not isinstance(pair, list) or len(pair) < 2
                or not all(isinstance(tag, str) and _VERSION.fullmatch(tag) for tag in pair)
                or checkout_version not in pair):
            raise ValueError(error)
        numbers = [tuple(map(int, tag.split('.'))) for tag in pair]
        if any(low >= high for low, high in zip(numbers, numbers[1:])):
            raise ValueError(error)
    if temperature_c != REFERENCE_TEMPERATURE_C:
        raise ValueError(f'{FILENAME}: only {REFERENCE_TEMPERATURE_C} °C is supported')
    if not isinstance(selector, str) or selector not in _APPROVED:
        raise ValueError(f'{FILENAME}: unknown wire corner {selector!r}; select low, typ or high')
    path = kit_root / INSTALLED
    return parse_corners(path.read_bytes(), path)[selector]
