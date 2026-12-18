# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Corner inputs and mechanical verification of project-authored base models."""
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import shlex
from string import whitespace


CARD_SHA256 = "9e7e16aa58d81e2e14ff000e51615f347fa624a06d95f40aa2ea86f0966955b7"
# Digest of the complete library emitted by models.corner.generate.
_CORNER_SHA256 = "66561b3310b2614dd2b59b9dc47b86abcacaf80d116e5f6c4c9b7f3258d9b261"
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


def _verify_card(card):
    try:
        if not card.is_file():
            raise ValueError(f"cannot read tt card {card}")
        digest = sha256(card)
    except OSError as error:
        raise ValueError(f"cannot read tt card {card}") from error
    if digest != CARD_SHA256:
        raise ValueError(f"tt card SHA-256 mismatch: {card}")


def _verify_legacy_card(token, search_directory, directory):
    quoted = token[0] in "\"'"
    name = token[1:-1] if quoted else token
    if any(char in name for char in "\"'\0") or (not quoted and (";" in name or "//" in name)):
        raise ValueError("invalid tt card path")
    # ngspice 44.2 splits nested .lib paths at the first whitespace even inside quotes.
    first = name.lstrip(whitespace)
    end = next((i for i, char in enumerate(first) if char in whitespace), len(first))
    first = first[:end]
    if not first or first.startswith(("$", "~/")):
        raise ValueError("invalid or environment-dependent tt card path")
    try:
        if first != name and ((search_directory / first).exists() or (directory / first).exists()):
            raise ValueError(f"ambiguous quoted tt card path: {name}")
        local = search_directory / name
        _verify_card(local if local.exists() else directory / name)
    except OSError as error:
        raise ValueError(f"cannot resolve tt card {name}") from error


def verify_base(library, working_directory=None):
    """Verify the canonical embedded corner library or legacy tt includes."""
    library = Path(library)
    directory = library.parent
    search_directory = Path(working_directory or directory)
    data = library.read_bytes()
    if hashlib.sha256(data).hexdigest() == _CORNER_SHA256:
        card = directory / "zpdk45.lib"
        if directory.resolve().parts[-2:] != ("libs.tech", "ngspice"):
            candidates = (search_directory / card.name, card,
                          Path(__file__).resolve().parents[2] / "models/lib" / card.name)
            card = next((p for p in candidates if p.exists()), card)
        _verify_card(card)
        return CARD_SHA256

    if b"\0" in data:
        raise ValueError("NUL in corner library")
    found_include = False
    previous_lib = False
    open_section = None
    directory = library.resolve().parent
    text = data.decode("utf-8-sig").replace("\r\n", "\n")
    if re.search("[\r\f\v\x1c-\x1e\x85\u2028\u2029]", text):
        raise ValueError("invalid line separator in corner library")
    joined = False
    for line in text.split("\n"):
        card = line.lstrip(" \t").rstrip(whitespace)
        # ngspice 44.2 scans signed bytes through ASCII space when stitching cards.
        stitch_card = re.sub(r"^[\x01-\x20\x80-\U0010ffff]+", "", card)
        # A prefixed directive is never credited as one; '@' ends ngspice's input early.
        if stitch_card.startswith("@") or (card != stitch_card and stitch_card.startswith(".")):
            raise ValueError("unexpected directive in corner library")
        trailing_backslashes = card.endswith("\\\\")
        if joined:
            # ngspice appends this physical line to the previous card, so it cannot be a directive.
            if not re.match("[0-9A-Za-z]", stitch_card):
                raise ValueError("continued directive or comment in corner library")
            joined = trailing_backslashes
            continue
        if previous_lib and stitch_card.startswith(("+", "\\\\")):
            raise ValueError("continued .lib directive in corner library")
        # Exact directive name: ngspice treats .title and .end as comments before joining continuations.
        name = re.split("[ \t]", card.lower(), 1)[0]
        # ngspice decides '*'/'$' continuation suppression on the physical line after space/tab indentation only.
        hard = card.startswith(("*", "$")) or name in (".title", ".end")
        if hard or not stitch_card or stitch_card.startswith(("#", "*", "$")) or card.startswith((";", "//")):
            # Other comments can still give the following card an implicit '+'.
            if trailing_backslashes and not hard:
                if previous_lib:
                    raise ValueError("continued .lib directive in corner library")
                joined = True
            continue
        # Only .lib/.endl sections and plain passive cards are allowed; ngspice sees signed bytes.
        previous_lib = name in (".lib", ".endl")
        if stitch_card.lower().startswith(("m", "x")) or (stitch_card.startswith(".") and not previous_lib):
            raise ValueError("unexpected directive in corner library")
        if not previous_lib:
            joined = trailing_backslashes
            continue
        if trailing_backslashes:
            raise ValueError("continued .lib directive in corner library")
        lexer = shlex.shlex(stitch_card, posix=False)
        lexer.whitespace = whitespace
        lexer.whitespace_split = True
        # Inline comments are not allowed on the legacy .lib directives we verify.
        lexer.commenters = ""
        raw = list(lexer)
        fields = [field.lower() for field in raw]
        if fields[0] == ".endl":
            if open_section is None or len(fields) > 2 or (len(fields) == 2 and fields[1] != open_section):
                raise ValueError("unbalanced .endl in corner library")
            open_section = None
        elif fields[0] == ".lib" and len(fields) == 2 and fields[1] in (*CORNERS, "tt"):
            if open_section is not None:
                raise ValueError("nested .lib section in corner library")
            open_section = fields[1]
        elif len(fields) == 3 and fields[0] == ".lib" and fields[2] == "tt" and open_section is not None:
            _verify_legacy_card(raw[1], search_directory, directory)
            found_include = True
        else:
            raise ValueError("unexpected .lib directive in corner library")
    if open_section is not None:
        raise ValueError("unclosed .lib section in corner library")
    if not found_include:
        raise ValueError("missing tt include or canonical embedded corner library")
    return CARD_SHA256
