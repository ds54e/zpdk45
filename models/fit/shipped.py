# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reproduce the shipped card from pinned checkpoints and explicit post-fit rules."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import hashlib
import json
from pathlib import Path
import re

from models.fit.config import model
from models.fit import junction_geometry
from models.fit.physical_oxide import validate_card

ROOT = Path(__file__).resolve().parents[2]
PAIRS = (('cgso', 'cgdo'), ('cjs', 'cjd'), ('cjsws', 'cjswd'), ('cjswgs', 'cjswgd'))
RULE = 'symmetric_channel_capacitances'
REASON = ('The drawn channel terminals are interchangeable. Per-edge targets were '
          'measured at the drain; copy each drain-side value to the source side.')


def symmetric_channel_capacitances(parameters):
    result = dict(parameters)
    changes = []
    for source, drain in PAIRS:
        changes.append(dict(parameter=source, copied_from=drain,
                            old_value=result[source], new_value=result[drain], reason=REASON))
        result[source] = result[drain]
    return result, changes


def selected(root=ROOT):
    log = Path(root)/'models/fit/log/shipped'
    ledger = json.loads((log/'provenance.json').read_text())
    vectors = {}
    for polarity in 'np':
        name = polarity+'-S2.json'
        blob = (log/name).read_bytes()
        if hashlib.sha256(blob).hexdigest() != ledger['selected_logs'][name]['sha256']:
            raise ValueError('selected checkpoint content differs')
        fit = json.loads(blob)
        if fit['status'] != 'COMPLETED' or fit['start'] != 'S2':
            raise ValueError('selected checkpoint is not completed S2')
        validate_card(fit['parameters'])
        vectors[polarity] = fit['parameters']
    return vectors


def render(root=ROOT):
    vectors, changes = {}, {}
    for polarity, parameters in selected(root).items():
        vectors[polarity], changes[polarity] = symmetric_channel_capacitances(parameters)
        vectors[polarity] = junction_geometry.apply(vectors[polarity], root)
    text = ('* Project-authored predictive BSIM4 models; physical oxide fit.\n'
            '.lib tt\n.options wnflag=1\n' + ''.join(
                model(p, dict(sorted(vectors[p].items()))) for p in 'np') + '.endl tt\n')
    return text, [dict(name=RULE, reason=REASON, changes=changes), junction_geometry.record(root)]


def previous_source_values(text, root=ROOT):
    """Native negative control: restore only the four source fields in each copy."""
    vectors = selected(root)
    def restore(match):
        block = match[0]
        polarity = match['polarity'].lower()
        for source, _ in PAIRS:
            block, count = re.subn(r'(?im)^(\+\s*'+source+r'=)\S+',
                lambda m: m[1]+format(vectors[polarity][source], '.17g'), block)
            if count != 1:
                raise ValueError('missing source parameter in control')
        return block
    pattern = r'(?im)^\.model\s+\S+\s+(?P<polarity>[np])mos\s*\([^)]*\)'
    changed, count = re.subn(pattern, restore, text)
    if not count:
        raise ValueError('no transistor models in control')
    return changed


def main():
    text, step = render()
    path = ROOT/'models/fit/log/shipped/provenance.json'
    ledger = json.loads(path.read_text())
    ledger['post_fit_steps'] = step
    path.write_text(json.dumps(ledger, indent=2)+'\n')
    (ROOT/'models/lib/zpdk45.lib').write_text(text)


if __name__ == '__main__':
    main()
