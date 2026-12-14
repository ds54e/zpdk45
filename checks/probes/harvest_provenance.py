# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Merge harvested HVT LVF records and quarantine conflicting identities."""
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory

from tools.strict_io import _open_directory, atomic_write_file, canonical_json, parse_strict_json, private_parent, safe_path

PROVENANCE_KEYS = ("producer_id", "model_card_sha256", "cdl_sha256", "mc_formula_id", "pvt_corner", "rng_seed", "n_mc")
CANDIDATE_FORMULA, REFERENCE_FORMULA = "F1_local_variation_kv_kb_c_r", "F2_direct_pelgrom_mix0"
FORMULAS = (CANDIDATE_FORMULA, REFERENCE_FORMULA)
REPRESENTATIVE_CORNER = "tt_1p00V_27C"
RELEASE_POLICY = "v5.5=0_rows; v6.0=predictive_TT_project_value_only"

def is_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{64}", value) is not None

def extract_key(record: dict) -> tuple:
    get = record.get if isinstance(record, dict) else {}.get
    producer, model, cdl, formula, corner, seed, samples = map(get, PROVENANCE_KEYS)
    if not (all(isinstance(value, str) and value.strip() for value in (producer, corner))
            and all(map(is_digest, (model, cdl)))):
        raise ValueError("Invalid producer_id, pvt_corner, model_card_sha256 or cdl_sha256")
    if formula not in FORMULAS or type(seed) is not int or type(samples) is not int or samples <= 0:
        raise ValueError("Invalid mc_formula_id, rng_seed or n_mc")
    return producer, model.lower(), cdl.lower(), formula, corner, seed, samples

def build_provenance_ledger(records: list[dict], *, allow_mixed_formulas: bool = False) -> dict:
    """Deduplicate canonical records and exclude conflicting keys from the merge."""
    groups = {}
    for record in records:
        key = extract_key(record)
        body = canonical_json(record)
        groups.setdefault(key, set()).add((sha256(body).digest(), body))
    merged, conflicts, ineligible = [], [], []
    for key, group in sorted(groups.items()):
        distinct = [parse_strict_json(body, "provenance record") for _, body in sorted(group)]
        (conflicts if len(distinct) > 1 else merged).extend(distinct)
        if key[4] != REPRESENTATIVE_CORNER or key[3] != CANDIDATE_FORMULA:
            ineligible.extend(distinct)
    mixed = len({key[3] for key in groups}) > 1
    non_tt = any(key[4] != REPRESENTATIVE_CORNER for key in groups)
    refused = mixed and allow_mixed_formulas is not True
    verdict = "FAIL" if refused or conflicts else "UNSUPPORTED" if non_tt else "PASS"
    return dict(verdict=verdict, records=[] if refused else merged, conflicts=conflicts, ineligible=ineligible,
                mixed_formulas=mixed, release_policy=RELEASE_POLICY)

def check_candidate_ledger(records, runs):
    """Match the merged local-variation records to the evaluated runs and their result digests."""
    ledger = build_provenance_ledger(records)
    if ledger["verdict"] != "PASS":
        return ledger["verdict"]
    expected = {extract_key(dict(run, model_card_sha256=run["expanded_model_sha256"], cdl_sha256=run["hvt_cdl_sha256"])):
                run["result_sha256"] for run in runs.values()}
    found = {extract_key(row): row.get("result_sha256") for row in ledger["records"]}
    return "PASS" if not ledger["ineligible"] and expected and all(map(is_digest, found.values())) and found == expected else "FAIL"

def publish_ledger(out, ledger):
    """Create a JSON file in an existing 0700 directory without replacing an entry."""
    out = safe_path(out, allow_missing=True)
    with _open_directory(out.parent) as parent:
        private_parent(parent)
        if stat.S_IMODE(os.fstat(parent).st_mode) != 0o700:
            raise ValueError("Publication parent must be mode 0700")
        with TemporaryDirectory(dir=out.parent) as directory:
            staged = Path(directory) / "record.json"
            atomic_write_file(staged, canonical_json(ledger))
            with _open_directory(staged.parent) as source:
                os.link(staged.name, out.name, src_dir_fd=source, dst_dir_fd=parent, follow_symlinks=False)
        os.fsync(parent)
