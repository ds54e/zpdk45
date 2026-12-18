# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Audit the ideal elements in mixed-signal SPICE text against the LVS boundary."""
from collections import defaultdict
from hashlib import sha256
import math
import re
from generators.zprobe.schema import validate_receipt
from tools.strict_io import canonical_json
SUPPLY, CLOCK, STIMULUS = 'supply_and_ref_sources', 'single_root_clk_source', 'external_stimulus_and_load'
DC_BIAS, PROBE = 'dc_convergence_high_r', 'zero_current_obs_probe'
EXTERNAL_BOUNDARIES = frozenset((SUPPLY, CLOCK, STIMULUS, DC_BIAS, PROBE))
DUT, EXTRACTED_RC = 'dut_ideal_substitute', 'extracted_layout_rc'
SCALES = dict(t=1e12, g=1e9, meg=1e6, k=1e3, mil=25.4e-6, m=1e-3, u=1e-6, n=1e-9, p=1e-12, f=1e-15, a=1e-18)
NUMBER = re.compile(r'([+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[ed][+-]?[0-9]+)?)((?![ed])[a-z]*)')
CONTROL = frozenset('ac let linearize meas op print quit run tran write'.split())
DIRECTIVES = frozenset('.ac .end .four .func .ic .meas .measure .model .nodeset .noise .op .options .param .plot .print .probe .pz .save .sens .temp .tf .title .tran'.split())
def _number(text):
    if not (match := NUMBER.fullmatch(text)): return math.nan
    suffix = match[2]
    value = float(match[1].replace('d', 'e')) * SCALES.get(suffix[:3], SCALES.get(suffix[:1], 1))
    return value if math.isfinite(value) else math.nan
def _cards(text):
    cards = []
    for line in text.replace('\r\n', '\n').split('\n'):
        line = line.strip(' \t')
        if line.startswith(('#', '$ ')) or line.startswith('*') and not line.startswith('*#'): continue
        if line.endswith('\\\\') or re.search(r'[\x00-\x08\x0b-\x1f]', line):
            raise ValueError('unsupported SPICE continuation or control character')
        quote = ''
        for index, char in enumerate(line):
            if not quote and (char == ';' or line.startswith('//', index)):
                line = line[:index].rstrip()
                break
            if char in "\"'" and (not quote or line[index - 1] != '\\'):
                quote = '' if quote == char else quote or char
        if quote or line.startswith('+') and (not line[1:].strip() or not cards):
            raise ValueError('unterminated SPICE string or orphan or empty continuation')
        if line.startswith('+'): cards[-1] += ' ' + line[1:].strip()
        elif line: cards.append(line)
    return cards
def _valid_external(category, kind, value, proof):
    if category == DC_BIAS:
        return kind == 'r' and _number(value) >= 1e10 and type(proof) in (int, float) and 0 <= proof < 0.01 and math.isfinite(proof)
    dc = re.sub(r'^dc\s+', '', value)
    if category == SUPPLY: return kind == 'v' and math.isfinite(_number(dc))
    if category == PROBE: return kind == 'i' and _number(dc) == 0
    if category == STIMULUS and (kind == 'c' or math.isfinite(_number(dc))):
        return kind in 'vi' or (kind == 'c' and _number(value) > 0)
    wave = re.fullmatch(r'(pulse|pwl|sin|exp|sffm|am|trnoise|trrandom)\s*(?:\(([^()]*)\)|\s+([^()]+))', value)
    if not wave or kind not in 'vi': return False
    values = [_number(word) for word in re.split(r'[\s,]+', (wave[2] or wave[3] or '').strip())]
    finite = all(map(math.isfinite, values)) and (wave[1] != 'pwl' or len(values) % 2 == 0)
    if category == STIMULUS or kind != 'v' or not finite: return category == STIMULUS and finite
    if wave[1] == 'pulse' and len(values) in (7, 8) and min(values[3:7]) > 0 and values[0] != values[1]:
        delay, rise, fall, width, period, count = (values[2:] + [0])[:6]
        duration, last_cycle = sum((rise, fall, width)), math.ceil(count) - 1
        return (duration - period <= period * (2 * math.ulp(1.0)) and (count <= 0 or
                (last_cycle + duration / period / (1 + 2 * math.ulp(1.0)) <= count and delay + last_cycle * period > -rise)))
    times, levels = values[::2], values[1::2]
    edges = [b - a for end, a, b in zip(times[1:], levels, levels[1:]) if end > 0]
    return wave[1] == 'pwl' and min(edges, default=0) < 0 < max(edges, default=0) and all(a < b for a, b in zip(times, times[1:]))

def _series(cards, pins, declarations):
    rails, links, touching = {}, {}, defaultdict(set)
    node_tokens = re.compile(r"""[\s,()\[\]{}%'"]+""")
    for _, name, nodes, value in cards:
        key, kind = name.lower(), name[0].lower()
        terminals = node_tokens.split(' '.join(nodes))
        if declarations.get(key, (None,))[0] == SUPPLY and len(set(nodes)) == 2 and list(nodes) == terminals:
            if _valid_external(SUPPLY, kind, value, None): rails[key] = nodes
            if kind in 'rl' and _number(value) > 0: links[key] = nodes
        tokens = terminals if key in rails or key in links else terminals + node_tokens.split(value)
        for node in tokens:
            touching['0' if node == 'gnd' else node].add(key)
    series = set()
    for rail, terminals in rails.items():
        ends, path = [], {rail}
        for node in terminals:
            edge = rail
            while node not in pins and '.' not in node and len(touching[node]) == 2:
                edge, = touching[node] - {edge}
                if edge in path or edge not in links or node not in links[edge]: break
                path.add(edge)
                left, right = links[edge]
                node = right if node == left else left
            ends.append(node)
        if len(set(ends)) == 2 and pins.issuperset(ends): series.update(path)
    return series

def classify_netlist(netlist_text, top_pins, declared_boundaries, *, require_zero_dut_substitutes=False):
    """Audit expanded SPICE with a * or .title card. Reserve / for scope separators."""
    declarations = {name.lower(): [value.get('category'), value.get('lsb_sensitivity_100x')]
                    if isinstance(value, dict) else [value, None] for name, value in declared_boundaries.items()}
    if len(declarations) != len(declared_boundaries): raise ValueError('duplicate boundary declaration')
    pins = {pin.lower() for pin in top_pins} | {'0'}
    substitutes, unlisted, invalid, exempt = [], [], [], []
    cards, scopes, defined, guards, control = [], [], set(), {}, False
    for index, card in enumerate(_cards(netlist_text), 1):
        name, *words = re.split(r'[\s,]+', card, maxsplit=3)
        tag = name.lower()
        if tag in ('.control', '.endc'):
            if control == (tag == '.control') or words: unlisted.append(card)
            control = tag == '.control'
        elif control or tag.startswith('*#'):
            if (tag not in CONTROL and card.lower() != 'set filetype=binary') or '`' in card: unlisted.append(card)
        elif tag == '.subckt' and words:
            scopes.append(words[0])
            scope = '/'.join(scopes).lower()
            if '/' in words[0] or scope in defined: raise ValueError('ambiguous SPICE subcircuit name')
            defined.add(scope)
        elif tag == '.ends' and scopes and (not words or words[0].lower() == scopes[-1].lower()): scopes.pop()
        elif tag == '.if' and words: guards[index] = index
        elif tag == '.endif' and guards and not words: guards.popitem()
        elif tag in ('.elseif', '.else') and bool(words) == (tag == '.elseif') and guards and guards[group := next(reversed(guards))] > 0:
            guards[group] = index if words else -index
        elif tag.startswith('.'):
            if tag not in DIRECTIVES or tag == '.options' and re.search(r'\b(rshunt|cshunt|rseries)\b', card, re.I): unlisted.append(card)
        else:
            nodes = tuple('0' if node.lower() == 'gnd' else node.lower() for node in words[:2])
            cards.append(('/'.join(scopes), name, nodes, words[2].lower() if len(words) == 3 else '', guards.copy()))
    if control or scopes or guards or not cards: unlisted.append('unclosed SPICE block' if control or scopes or guards else 'no SPICE element cards')
    series = _series((card[:4] for card in cards if not card[0]), pins, declarations)
    externals, seen = {}, defaultdict(list)
    for scope, name, nodes, value, branches in cards:
        element = f'{scope}/{name}' if scope else name
        key, kind = element.lower(), name[0].lower()
        category, proof = declarations.get(key, (None, None))
        direct_supply = not scope and kind == 'v' and len(set(nodes)) == 2 and pins.issuperset(nodes)
        if '/' in name or any(category is None or category == SUPPLY and (not direct_supply or nodes != terminals)
                              or all(old.get(g, a) == a for g, a in branches.items()) for old, terminals in seen[key]): unlisted.append(element)
        seen[key].append((branches, nodes))
        if kind in 'mxdqj': continue
        if (scope and declarations.get(scope.lower(), (None,))[0] == EXTRACTED_RC and key not in declarations
                and kind in 'rc' and _number(value) > 0):
            exempt.append(element)
            continue
        external = isinstance(category, str) and category in EXTERNAL_BOUNDARIES
        if (category != DUT and not external) or (kind in 'vircl' and not value): unlisted.append(element)
        package = category == SUPPLY and kind in 'rl'
        internal = bool(scope) or (key not in series and (package or not pins.issuperset(nodes)))
        if internal or kind not in 'vircl' or category == DUT: substitutes.append(element)
        if external and (not internal or category == DC_BIAS or package and not scope):
            valid = (not internal) if package else _valid_external(category, kind, value, proof)
            if not valid or category == CLOCK and key not in externals and CLOCK in externals.values(): invalid.append(element)
            elif not internal: externals[key] = category
    verdict = 'FAIL' if unlisted or invalid or (require_zero_dut_substitutes and substitutes) else 'PASS'
    receipt = dict(schema_version=1, domain='mixed_signal', case_id='ms-external-5boundary-audit',
                   consumer_gate='v60-ms-external-5boundary-freeze', verdict=verdict,
                   limit_ids=['limit.mixed-signal-top-assembly', 'limit.parasitic-extraction'],
                   summary=f'Ledger {verdict} with dut_ideal_substitute_count={len(substitutes)}.',
                   metrics=dict(waveform_bytes_retained=0, external_boundary_count=len(externals),
                                dut_ideal_substitute_count=len(substitutes), unlisted_element_count=len(unlisted)),
                   dut_substitutes=substitutes, unlisted_elements=unlisted, invalid_boundaries=invalid,
                   require_zero_dut_substitutes=require_zero_dut_substitutes, top_pins=sorted(pins - {'0'}),
                   declared_boundaries={key: [repr(v) if type(v) is float and not math.isfinite(v) else v for v in pair]
                                        for key, pair in declarations.items()}, extracted_exempt_elements=exempt,
                   netlist_sha256=sha256(netlist_text.encode()).hexdigest(), levers=['Correct the audit inputs.'] if verdict == 'FAIL' else [],
                   indistinguishable_candidates=[], next_best_probe=None, negative_controls=[])
    return validate_receipt(dict(receipt, sha256=sha256(canonical_json(receipt)[:-1]).hexdigest()))
