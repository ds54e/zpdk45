# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Corner inputs and mechanical verification of project-authored base models."""
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re


CARD_SHA256 = "9e7e16aa58d81e2e14ff000e51615f347fa624a06d95f40aa2ea86f0966955b7"
CALIBRATION_CARD_SHA256 = "b192697cbc1f9d81ca171c43616c99572a9b605ef29de6a57d082562383a225d"
CORNERS = {"ff": (-1, -1), "ss": (1, 1), "fs": (-1, 1), "sf": (1, -1)}
CALIBRATION = Path(__file__).with_name("calibration.json")
CAL_GEOMETRY = {"wf_nm": 1000, "l_nm": 200, "nf": 1, "m": 1}


def _validate_native_decks(decks):
    if not isinstance(decks, list):
        raise ValueError("calibration receipt native_decks must be an array")
    required = {f"{polarity}_{shift}_{bias}"
                for polarity in ("n", "p") for shift in (-1, 0, 1) for bias in ("0.05", "1")}
    seen = set()
    for row in decks:
        label = row["label"]
        if not isinstance(label, str) or label not in required:
            raise ValueError(f"unexpected calibration run label {label!r}")
        if label in seen:
            raise ValueError(f"duplicate calibration run {label}")
        status = row.get("exit_status")
        if type(status) is not int or status != 0:
            raise ValueError(f"calibration run {label} requires integer exit_status 0 (got {status!r})")
        if row.get("passed") is not True:
            raise ValueError(f"calibration run {label} requires passed=true")
        seen.add(label)
    missing = required - seen
    if missing:
        raise ValueError(f"missing calibration runs for {', '.join(sorted(missing))}")


def calibration(path=None):
    """Read module-local CAL provenance, including in the mutated-root control."""
    try:
        record = json.loads(Path(path or CALIBRATION).read_text())
        if record["card_sha256"] != CALIBRATION_CARD_SHA256:
            raise ValueError("calibration card SHA-256 mismatch")
        if record["geometry"] != CAL_GEOMETRY:
            raise ValueError("calibration geometry mismatch")
        receipt = record["receipt"]
        if (receipt["phase"], receipt["execution"], receipt["verdict"]) != ("CAL", "RUN", "PASS"):
            raise ValueError("successful CAL receipt required")
        _validate_native_decks(receipt.get("native_decks"))
        values = {p: Decimal(str(record["k"][p])) for p in ("n", "p")}
        if any(not k.is_finite() or k <= 0 for k in values.values()):
            raise ValueError("calibration k must be finite and positive")
        for p in values:
            rows = [r for r in receipt["shifts"] if r["polarity"] == p]
            if len(rows) != 4 or {(r["sign"], r["quantity"]) for r in rows} != {
                    (s, q) for s in (-1, 1) for q in ("vth_lin", "vth_sat")}:
                raise ValueError("incomplete CAL receipt")
            measured = sum((Decimal(str(r["realised_v"])) / Decimal(str(r["applied_v"]))
                            for r in rows), Decimal(0)) / 4
            if measured != values[p]:
                raise ValueError("calibration k differs from CAL receipt")
        return record, values
    except (OSError, KeyError, TypeError, ArithmeticError, json.JSONDecodeError) as error:
        raise ValueError("missing or invalid calibration record") from error


def offsets(amounts, path=None):
    """Derive at render time; the record stores measured gains, never offsets."""
    _, gains = calibration(path)
    return {p: (Decimal(str(amounts[p])) / gains[p]).quantize(Decimal("0.0001"))
            for p in ("n", "p")}


def sha256(path):
    """Hash opaque bytes; never decode or parse a compact-model card."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def amplitudes(root):
    result = {}
    for polarity, filename, row_id in (("n", "nmos", "N-S-02"),
                                        ("p", "pmos", "P-S-02")):
        rows = json.loads((Path(root) / f"models/targets/{filename}.json").read_text())
        selected = [row for row in rows if row["id"] == row_id]
        if len(selected) != 1:
            raise ValueError(f"missing or duplicate {row_id}")
        tolerance = selected[0]["tolerance"]
        if tolerance["kind"] != "abs" or tolerance["unit"] != "mV":
            raise ValueError(f"{row_id} must have an absolute mV tolerance")
        amount = Decimal(str(tolerance["amount"])) / 1000
        if not amount.is_finite() or amount <= 0:
            raise ValueError(f"invalid {row_id} tolerance")
        result[polarity] = amount
    return result


def tt_section(path):
    """Stop reading immediately at .endl tt, before any MC section."""
    lines, active = [], False
    with Path(path).open() as handle:
        for line in handle:
            if line.strip().lower() == ".lib tt":
                active = True
            if active:
                lines.append(line)
                if line.strip().lower() == ".endl tt":
                    return "".join(lines)
    raise ValueError("missing complete tt section")


def contracts(root):
    return {p: json.loads((Path(root) / f"devices/{p}fet_core.json").read_text())
            for p in ("n", "p")}


def wrapper_grid(template):
    # The clean-room allowlist admits the tt wrapper, not tech/. Retain its
    # already-generated GRID.1 value; all range bounds come from devices/.
    grids = re.findall(r"abs\(l/([^\s()]+)-nint", template)
    if len(grids) != 2 or len(set(grids)) != 1:
        raise ValueError("tt wrapper grid missing or inconsistent")
    grid = Decimal(grids[0])
    if not grid.is_finite() or grid <= 0:
        raise ValueError("invalid tt wrapper grid")
    return grid


def embedded_model(card, model):
    """Copy a project tt model verbatim, changing only its declaration name."""
    data = Path(card).read_bytes()
    if hashlib.sha256(data).hexdigest() != CARD_SHA256:
        raise ValueError("tt card SHA-256 mismatch")
    name = model.encode() + b".1"
    matches = re.findall(rb"(?m)^\.model " + re.escape(name) + rb" [^\n]+\n(?:\+[^\n]*\n)+", data)
    if len(matches) != 1:
        raise ValueError("missing project tt model")
    return matches[0].replace(name, b"zpdk45_" + name, 1).decode()


def verify_base(library, working_directory=None):
    """Verify legacy tt includes or every wrapper-local renamed base copy."""
    library = Path(library)
    directory = library.parent
    installed_kit = directory.resolve().parts[-2:] == ("libs.tech", "ngspice")
    search_directory = directory if installed_kit else Path(working_directory or directory)
    text = library.read_text()
    includes = re.findall(r"^\.lib\s+(\S+)\s+tt\s*$", text, re.M | re.I)
    for name in includes:
        candidate = Path(name)
        if not candidate.is_absolute():
            local = search_directory / candidate
            candidate = local if local.exists() else directory / candidate
        if sha256(candidate) != CARD_SHA256:
            raise ValueError("tt include SHA-256 mismatch")
    embedded = re.findall(r"(?m)^\.model (zpdk45_[np]fet_core\.1) [^\n]+\n(?:\+[^\n]*\n)+", text)
    if embedded:
        if re.search(r"(?m)^\.model [np]fet_core(?:\.[0-9]+)? ", text):
            raise ValueError("embedded base SHA-256 mismatch")
        header = re.findall(r"^\* (?:Required tt SHA-256|base-card-sha256): ([0-9a-f]{64})$", text, re.M)
        if header != [CARD_SHA256]:
            raise ValueError("embedded base SHA-256 mismatch")
        card = directory / "zpdk45.lib"
        if not installed_kit:
            candidates = (search_directory / card.name, card,
                          Path(__file__).resolve().parents[2] / "models/lib" / card.name)
            card = next((p for p in candidates if p.exists()), None)
        if card is None or sha256(card) != CARD_SHA256:
            raise ValueError("embedded base SHA-256 mismatch")
        for model in ("nfet_core", "pfet_core"):
            expected = embedded_model(card, model)
            blocks = re.findall(r"(?m)^\.model zpdk45_" + model + r"\.1 [^\n]+\n(?:\+[^\n]*\n)+", text)
            if not blocks or any(block != expected for block in blocks):
                raise ValueError("embedded base SHA-256 mismatch")
    elif not includes:
        raise ValueError("missing tt include or embedded base")
    return CARD_SHA256
