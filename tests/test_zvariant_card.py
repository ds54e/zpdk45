# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay synthetic ledgers through the Z-variant card, with deliberate failures."""
import functools, gzip, hashlib, json, math, operator, os, stat, tempfile, unittest
from pathlib import Path
from unittest import mock

from checks.digital import zvariant_card as card
from checks.evidence_schema import validate_receipt
from generators.digital import zvariant_grid as grid
from tools.strict_io import canonical_json

SEED_OBSERVED = dict(zip(grid.TIERB_CONTROLS, (True, True, 0.0, 0.5, 2.0, 2e-11)))
PEX_OBSERVED = dict(zip((*grid.PEX_CONTROLS, grid.PITCH_CONTROL), (2.0, True, 3, 0.8)))
# Seed 41 of batch() as sealed by the batch producer's own code: over the stand-alone record, not the stored entry.
PRODUCER_SHA256 = '0c002a24c68f78b84d17cd953c689a986366993b2c0f40e632a007cc94c5d9c2'


def edited(record, *changes):
    """Copy a record, set each space-separated path to a value and seal the copy."""
    record = json.loads(canonical_json({key: value for key, value in record.items() if key != 'sha256'}))
    for path, value in changes:
        *keys, last = (int(key) if key.isdigit() else key for key in path.split())
        functools.reduce(operator.getitem, keys, record)[last] = value
    return dict(record, sha256=hashlib.sha256(canonical_json(record)[:-1]).hexdigest())


def receipt(case_id, observed, metrics, **extra):
    controls = [dict(control_id=key, expected='x', observed=value, passed=True) for key, value in observed.items()]
    return edited(dict(
        schema_version=1, case_id=case_id, domain='digital', verdict='PASS', summary='fixture', limit_ids=[], levers=[],
        metrics=dict(metrics, waveform_bytes_retained=0), next_best_probe=None, indistinguishable_candidates=[],
        consumer_gate='fixture', vt_flavor='svt', corner='tt', **extra, negative_controls=controls))


def seed(index, rows='beol_rows', cells='cell_rows', model='svt'):
    recipe = grid.generate_tierb_recipe(index)
    scale, pivot = {0.95: (1.08, 140), 1.0: (1.04, 160), 1.05: (1.0, 160)}[recipe['beol_dh']]  # Per height.
    eps = recipe['beol_deps'] / scale  # Follows eps; 1.0 at seed 41.
    coup = (1e-10 - 1e-12 * (recipe['beol_pitch_nm'] - pivot)) * eps  # Falls: +20 nm of spacing is pitch + 20 nm.
    corners = {n: dict(c_self=2e-10 * c * eps, c_coup=coup * c) for n, (c, _) in grid.load_multipliers().items()}
    solved = [dict(layer=layer, w_nm=(w := grid.MIN_METAL_RULES[layer][0] + recipe['beol_dw_nm']), by_corner=corners,
                   s_nm=recipe['beol_pitch_nm'] - w, pitch_nm=recipe['beol_pitch_nm'], eps_2x_ratio=2.0,
                   pitch_plus20nm_cc_delta_F_per_m=2e-11 * eps) for layer in grid.TIERB_LAYERS]
    cell = dict(cell='INV_X1', drawn_l_nm=50.0, delay_mean_ps=9.0, delay_sigma_ps=1.0, n_samples=16, zero_sig=0.0,
                dmu_ps=0.5)
    return receipt('single', {**SEED_OBSERVED, grid.PITCH_CONTROL: 2e-11 * eps}, dict(n_anchor_cells=1), recipe=recipe,
                   seed_idx=index, **{rows: solved, cells: [cell]}, mc_formula=grid.FLAVOUR_MODELS[model][0])


def batch():
    """Twelve seeds in the producer's shape: some fields of each seed record, with its rows under both names."""
    kept = ('seed_idx', 'verdict', 'recipe', 'metrics', 'negative_controls', 'beol_rows', 'cell_rows')
    entries = [edited(dict({key: one[key] for key in kept}, beol_m1m3=one['beol_rows'], anchor_cells=one['cell_rows']))
               for one in map(seed, range(41, 53))]
    entries[0]['sha256'] = PRODUCER_SHA256
    return receipt('b', {'all_12_seeds_passed_inner_controls': 12}, dict(n_seeds=12, n_passed=12), seeds=entries,
                   archive_sha='0')


def extraction(nominal=True):
    rows = [dict(grid.reference_pex_row(layer), neg_ctrl_2x_eps=2.0, neg_ctrl_pitch_wide_ratio=0.8, w_mult=1.0,
                 s_mult=1.0, thickness_nm=t, var_bottom_nm=round(h * 0.95, 3), var_eps_r=round(e * 1.08, 6), conv=dict(
                     mesh_self_rel=0.01, mesh_coup_rel=0.01, dom_self_rel=0.001))
            for layer, (t, h, e) in grid.STACK_SECTION.items()]
    for row in rows if nominal else ():  # A one-recipe ledger records the nominal solve too; the batch form does not.
        blocks = {key: dict(b, nom=b['variant']) for key, b in row['by_corner'].items()}
        row.update(by_corner=blocks, nom_typ=blocks['typ:27c']['nom'])
    return receipt('pex', PEX_OBSERVED, dict(n_tasks=10, n_layers=10), rows=rows,
                   recipe=dict(dw_nm=0.0, ds_nm=0.0, dh_sc=0.95, deps_sc=1.08))


def solved_as(ledger, *factors):  # In every row, the variant is the nominal solve times (self, coupling) factors.
    return edited(ledger, ('rows', [dict(row, by_corner={c: dict(b, variant={k: b['nom'][k] * f for k, f in zip(
        ('c_self', 'c_coup'), factors)}) for c, b in row['by_corner'].items()}) for row in ledger['rows']]))


class ZVariantCardTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.out = self.base / 'out/card.json'

    def run_card(self, files, directory=None):
        root = Path(tempfile.mkdtemp(dir=self.base))
        for name, record in (files or {}).items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            data = record if isinstance(record, bytes) else canonical_json(record)
            (root / name).write_bytes(gzip.compress(data) if name.endswith('.gz') else data)
        self.out.unlink(missing_ok=True)
        code = card.main([*(['--receipts-dir', directory or str(root)] if files is not None else []),
                          '--out', str(self.out)])
        return code, validate_receipt(json.loads(self.out.read_text())) if self.out.exists() else None

    def test_receipt_recipe_range_ledger_replay_and_refusals(self):
        code, record = self.run_card(None)
        self.assertEqual((code, record['verdict'], record['metrics']['waveform_bytes_retained']), (0, 'PASS', 0))
        self.assertEqual([control['passed'] for control in record['negative_controls']], [True] * 4)
        self.assertEqual((self.out.stat().st_mode & 0o777, self.out.parent.stat().st_mode & 0o777), (0o600, 0o700))
        list(map(grid.validate_tierb_recipe, map(grid.generate_tierb_recipe, range(1, 200))))
        for change in (dict(dw_nm=2.5), dict(beol_pitch_nm=145.0), dict(drawn_l_nm=55.0), dict(dl_nm=5.0),
                       dict(dw_nm=25.0), dict(wafer_origin_mm=[0.0, float('nan')]), dict(wafer_origin_mm=None),
                       dict(beol_pitch_nm=10**400)):
            self.assertRaises(ValueError, grid.validate_tierb_recipe, {**grid.generate_tierb_recipe(1), **change})
        values = (-5, 65.0, 10**400, 100000000000000001, 10**400 + 1, math.nextafter(65.0, math.inf), True, math.nan)
        self.assertEqual(list(map(grid.is_on_5nm_grid, values)), [True] * 3 + [False] * 5)
        many, pex, one = batch(), extraction(), seed(1)
        good, run = dict(pex['rows'][0], rc_corner='typ:27c'), grid.validate_beol_pex_rows
        good = edited(good, ('by_corner typ:27c rc_corner', 'typ'), ('conv dom_coup_rel', 0.005))
        self.assertEqual(run([good]), {'metal1'})  # The public validator takes no multiplier table of the caller.
        self.assertRaises(TypeError, run, [good], grid.load_multipliers())
        low = edited(good, ('by_corner low:27c variant c_self', 1.8e-10))
        self.assertRaisesRegex(ValueError, 'approved capacitance multiplier', run, [low])
        self.assertRaisesRegex(ValueError, 'finite', run, [dict(good, conv=dict(good['conv'], dom_coup_rel=math.inf))])
        placed = edited(pex, *((f'rows 0 by_corner {c} variant c_coup', 1.1 * b['variant']['c_coup'])  # 65 nm: more
                               for c, b in pex['rows'][0]['by_corner'].items()))  # than the seeds at 75 nm spacing.
        code, record = self.run_card({'one.json.gz': seed(1, 'beol_m1m3', 'anchor_cells'), 'w04/a/pex.json.gz': placed,
                                      'w07/a/pex.json': placed, 'many.json.gz': many})
        self.assertEqual((code, record['verdict']), (0, 'PASS'), record['summary'])
        counts = ('n_receipts', 'n_duplicate_copies', 'n_seeds_verified', 'n_pex_rows_verified', 'n_layers_covered')
        self.assertEqual([record['metrics'][key] for key in counts], [3, 1, 13, 10, 10])
        names = ('beol_rows', 'cell_rows', 'beol_m1m3', 'anchor_cells')  # A ledger without rows or origin is undecided.
        rowless = edited(many, *((f'seeds {i} {name}', None) for i in range(12) for name in names))
        unplaced = edited(one, ('recipe', {k: v for k, v in one['recipe'].items() if k != 'wafer_origin_mm'}))
        for ledger, key, count in ((rowless, 'n_seeds_without_rows', 12), (unplaced, 'n_seeds_without_origin', 1)):
            code, record = self.run_card({'a.json': ledger})
            self.assertEqual((code, record['verdict'], record['metrics'][key]), (2, 'INCONCLUSIVE', count))
        def inner(*changes):  # Change seed 42 of the batch and seal that seed again.
            return edited(many, ('seeds 1', edited(many['seeds'][1], *changes)))
        def cases(base, *table):  # Per (expected, path, value): the base ledger with that one value changed.
            return [(why, edited(base, (path, value))) for why, path, value in table]
        row, typ, cc = 'rows 0 ', 'rows 0 by_corner typ:27c ', 'negative_controls 5 observed'
        scaled = dict(recipe_id=7, dw_frac=0.1, ds_frac=-0.1, dh_sc=0.95, deps_sc=1.08)  # Batch form: rule fractions.
        form = {k: v for k, v in pex.items() if k != 'recipe'} | {'rows': extraction(nominal=False)['rows']}
        shifted = [(w + round(w * 0.1 / 5) * 5, s - round(s * 0.1 / 5) * 5) for w, s in grid.MIN_METAL_RULES.values()]
        wide = edited(dict(form, recipes=[scaled]), *((f'rows {i} {name}', value) for i, (w, s) in enumerate(shifted)
            for name, value in dict(recipe_id=7, var_w_nm=w, var_s_nm=s, var_pitch_nm=w + s).items()))
        moved = ((row + 'var_s_nm', 85.0), (row + 'var_pitch_nm', 150.0))  # Spacing and pitch still add up.
        zsig, dmu, aliased = 'anchor_cells 0 zero_sig', 'anchor_cells 0 dmu_ps', seed(1, 'beol_m1m3', 'anchor_cells')
        # Metal1 to metal3 alone may omit the solved geometry. Its recipe and solves are still checked.
        low3, bare = ([{k: v for k, v in r.items() if k[:4] != 'var_'} for r in x['rows'][:3]] for x in (pex, form))
        flat = edited(pex, ('rows', low3), ('metrics n_tasks', 3), ('metrics n_layers', 3))
        floor = edited(flat, ('recipe dw_nm', -45.0), ('rows 0 var_eps_r', 2.5 * 1.08))  # 20 nm wide; unrounded eps.
        nand = dict(one['cell_rows'][0], cell='NAND2_X1')  # A seed with two different cells.
        two = edited(one, ('cell_rows', [*one['cell_rows'], nand]), ('metrics n_anchor_cells', 2))
        pair = edited(wide, ('recipes', [scaled, dict(scaled, recipe_id=8)]), ('metrics n_tasks', 20),
                      ('rows', wide['rows'] + [dict(r, recipe_id=8) for r in wide['rows']]))  # 7's rows again.
        copied = edited(pair, ('recipes 1 deps_sc', 1.0), *(
            (f'rows {i} var_eps_r', round(e, 6)) for i, (_, _, e) in enumerate(grid.STACK_SECTION.values(), 10)))
        fitted = edited(copied, *((f'rows {i} by_corner {c} variant', {k: v / 1.08 for k, v in b['variant'].items()})
                                  for i in range(10, 20) for c, b in copied['rows'][i]['by_corner'].items()))
        part, nine = (edited(wide, ('rows', wide['rows'][:n]), ('metrics n_tasks', n), ('metrics n_layers', n))
                      for n in (3, 9))  # The batch spelling alone does not excuse a missing nominal solve.
        named, stand = inner(('case_id', 'tierb-svt-s42-tt')), edited(seed(42), ('case_id', 'tierb-svt-s42-tt'))
        ground = dict(c_self=2e-10, c_coup=1e-10, c_gnd=1e-10)  # Both typical copies, with the ground capacitance.
        grounded = edited(flat, ('rows 0 by_corner typ:27c nom', ground), ('rows 0 nom_typ', ground), *(
            (f'rows 0 by_corner {c}:27c nom', {k: v * m for k, v in ground.items()})
            for c, m in (('low', 0.95), ('high', 1.05))), (typ + 'variant c_gnd', 1e-10), (row + 'variant_typ', ground))
        ff, ss = (edited(seed(3, model='hvt'), ('vt_flavor', 'hvt'), ('corner', c), ('case_id', f'tierb-hvt-s03-{c}'))
                  for c in ('ff', 'ss'))
        copy = edited(ff, ('case_id', 'copy-' + ff['case_id']), ('vt_flavor', 'svt'))  # One run, relabelled.
        equal = edited(flat, ('recipe dh_sc', 1.0), ('recipe deps_sc', 1.0))  # No input changes: one solve.
        thin = edited(form, ('recipes', [dict(scaled, dw_frac=-0.615)]), ('metrics n_tasks', 3),  # At 25 nm.
                      ('rows', [dict(r, recipe_id=7) for r in low3]), ('metrics n_layers', 3))
        legacy = edited(thin, ('rows', [dict(r, recipe_id=7) for r in bare]))
        m4, m35 = (edited(pex, ('rows', [dict(pex['rows'][3], var_w_nm=w, var_pitch_nm=w + 140)]),
                          ('metrics n_tasks', 1), ('metrics n_layers', 1), ('recipe dw_nm', w - 140)) for w in (40, 35))
        ends = (edited(flat, ('recipe dh_sc', h), ('recipe deps_sc', e)) for h, e in ((0.94, 0.92), (1.06, 1.08)))
        unit = edited(flat, ('recipe dh_sc', 1.0))  # Unchanged conductors, 1.08 times the permittivity.
        cut, wire = one['recipe'], one['beol_rows'][1]  # Below: the metal2 wire of seed 1 as an extraction row.
        metal2 = solved_as(edited(flat, ('rows', low3[1:2]), ('metrics n_tasks', 1), ('metrics n_layers', 1), (
            'recipe', dict(dw_nm=wire['w_nm'] - 70, ds_nm=wire['s_nm'] - 70, dh_sc=cut['beol_dh'], deps_sc=cut[
                'beol_deps']))), *(wire['by_corner']['typ'][k] / v for k, v in (('c_self', 2e-10), ('c_coup', 1e-10))))
        own = dict(vt_flavor='svt', corner='tt', case_id='tierb-svt-s42-tt', mc_formula=grid.FLAVOUR_MODELS['svt'][0])
        untyped = edited(pex, ('rows 0', {k: v for k, v in pex['rows'][0].items() if k != 'nom_typ'}))
        far = dict(wide['rows'][0], s_mult=2.0, var_s_nm=125.0, var_pitch_nm=195.0, neg_ctrl_pitch_wide_ratio=None)
        half = {c: dict(b, variant={k: v / 2 for k, v in b['variant'].items()}) for c, b in far['by_corner'].items()}
        spaced = edited(wide, ('rows', [*wide['rows'], dict(far, by_corner=half)]), ('metrics n_tasks', 11))
        passing = (wide, flat, floor, two, pair, fitted, grounded, m4, thin, equal, *ends, metal2, untyped, spaced,
                   solved_as(unit, 1.08, 1.08), solved_as(metal2, 1.1, 1.1), inner(*own.items()))
        warm = edited(one, ((m2r := 'beol_rows 1 by_corner typ ') + 'temperature_c', 27.0))  # Metal2, 75 nm wide.
        ohms = edited(warm, (m2r + 'r_sq_ohm', 0.25), (m2r + 'r_per_um_ohm', 3.333333))
        self.assertEqual([self.run_card({'a.json': x})[0] for x in (*passing, ohms)], [0] * 19)
        other = edited(one, ('case_id', 'other'), ('corner', 'ss'), ('beol_rows 1 by_corner', {
            key: {n: v * 1.1 for n, v in block.items()} for key, block in one['beol_rows'][1]['by_corner'].items()}))
        for expected, bad in (
                *cases(warm, *((why, m2r + name, value) for name, high, fault in (
                    ('r_sq_ohm', 0.3235, 'sheet resistance'), ('r_per_um_ohm', 4.313333, 'per length'))
                    for value, why in ((high, fault), (True, 'finite'), ('0.25', 'finite')))),
                *cases(one, ('Unknown flavour or corner', 'corner', 'no-such-corner'), ('Seed index', 'seed_idx', 2),
                       ('model', 'limit_ids', [grid.HVT_LIMIT]), ('not linear', 'beol_rows 1 eps_2x_ratio', 1.5),
                       ('metal1 row', cc, 1e-20), ('from its control', 'metrics zero_var_sigma_ps', 1.0),
                       ('not below', 'beol_rows 2 pitch_plus20nm_cc_delta_F_per_m', 1e-20)),
                *cases(aliased, ('fails zero_variation', zsig, 1.0), ('mobility delay change', dmu, None),
                       ('fails mulu0', dmu, -0.5), ('inverter row', dmu, 0.7),
                       ('n_samples', 'anchor_cells 0 n_samples', 0)),
                *cases(pex, ('exceeds', row + 'conv dom_self_rel', 0.006), ('decoupled', row + 'var_w_nm', 70),
                       ('monotonic', row + 'by_corner low:27c variant c_self', 3e-10), ('TCR', row + 'tc1', 0.003),
                       ('waveform', row + 'waveform_bytes_retained', 7), ('rc_corner', typ + 'rc_corner', 'typ:125c'),
                       ('degC', typ + 'temperature_c', 125.0), ('rc_corner', row + 'rc_corner', 'typ:125c'),
                       ('residual', typ + 'variant res', 1.0), ('contradicts', 'negative_controls 2 observed', 0),
                       ('resistance', row + 'by_corner high:27c r_sq_ohm', 9.0),
                       ('grid', row + 'var_w_nm', math.nextafter(65.0, math.inf)),
                       ('rc_corner', typ + 'variant rc_corner', 'high:27c'),
                       ('typ corner', row + 'variant_typ', dict(c_self=3e-10, c_coup=1e-10)),
                       ('from the rows', 'negative_controls 0 observed', 2.0000001),
                       ('metrics.max_mesh_rel', 'metrics max_mesh_rel', 0.5)),
                ('names corner ff', edited(ff, ('corner', 'ss'))), ('names corner ss', edited(ss, ('corner', 'ff'))),
                *(('is outside', edited(flat, ('recipe ' + name, value)))  # The solver refuses some large scales.
                  for name in ('dh_sc', 'deps_sc') for value in (1e6, 1.0801, 0.9199, 0.0, 5e-324, 1e308)),
                *(('largest producer shift', edited(flat, ('recipe ' + name, 10.0))) for name in ('dw_nm', 'ds_nm')),
                ('at least 40', m35), ('identical solver', solved_as(equal, 0.92, 0.92)), ('names a flavour', copy),
                ('model', edited(copy, ('case_id', 'x'))), ('at least 25', edited(thin, ('recipes 0 dw_frac', -0.69))),
                *(('no positive width', edited(flat, ('recipe ' + name, -70.0))) for name in ('dw_nm', 'ds_nm')),
                ('off the 5 nm grid', edited(flat, ('recipe dw_nm', 2.5))),
                *(('must be one of', edited(flat, (row + 'w_mult', value))) for value in (1.01, 8.0, 1e18)),
                ('exactly one', edited({k: v for k, v in flat.items() if k != 'recipe'})),
                *(('c_gnd differs', edited(grounded, (f'{row}{name} c_gnd', value)))
                  for name in ('variant_typ', 'nom_typ') for value in (-3.88e-11, 2e-10)),
                ('KeyError', edited(grounded, (row + 'variant_typ', dict(c_self=2e-10, c_coup=1e-10)))),
                ('Repeated solve', edited(pair, ('rows', wide['rows'] * 2))),
                ('Every declared recipe', edited(pair, ('rows', wide['rows']), ('metrics n_tasks', 10))),
                ('Every declared recipe', edited(pair, ('rows', pair['rows'][:-1]), ('metrics n_tasks', 19))),
                ('n_recipes', edited(pair, ('metrics n_recipes', 3))),
                ('sha256', dict(pex, summary='edited after sealing')), ('differs from the recipe', edited(pex, *moved)),
                *(('approved table', edited(pex, (typ + name, 1.2)))
                  for name in ('c_mult', 'r_mult', 'cap_corner_mult', 'r_corner_mult')),
                ('n_layers', edited(pex, ('rows', pex['rows'][:-1]), ('metrics n_tasks', 9))),
                ('positive', edited(pex, (row + 'w_mult', -1), (row + 'nom_w_nm', -65))),
                ('all three', edited(pex, (row + 'by_corner high:27c', form['rows'][0]['by_corner']['high:27c']))),
                ('ambiguous', edited(pex, ('seeds', []), ('metrics n_seeds', 12), ('metrics n_passed', 12))),
                ('sha256', edited(many, *((f'seeds 0 {n} 0 delay_mean_ps', 17.0) for n in names[1::2]))),
                ('differ', edited(many, ('seeds 0 anchor_cells 0 drawn_l_nm', 55.0))),
                ('contradicts expected', inner(('negative_controls 0 expected', 'FAIL'),
                                               ('negative_controls 0 observed', 'PASS'))),
                ('contradicts a pass', inner(('negative_controls 0 observed', False))),
                ('not below', edited(one, ('beol_rows 0 pitch_plus20nm_cc_delta_F_per_m', 1e-20), (cc, 1e-20))),
                ('metrics.n_anchor_cells', inner(('metrics n_anchor_cells', True))),
                ('be an integer', inner(('metrics n_anchor_cells', 1.0))),
                ('metrics.delay_ps', inner(('metrics delay_ps', 'unmeasured'))),
                *(('dom_coup_rel', edited(pex, (row + 'conv dom_coup_rel', value))) for value in (0.06, -0.001)),
                *(('must be positive', edited(pex, (row + name, value)))
                  for name, value in (('var_eps_r', -2.7), ('var_bottom_nm', -1.0), ('thickness_nm', 0.0))),
                *(('metal stack', edited(base, (row + name, 5.4)))
                  for base in (pex, flat) for name in ('var_eps_r', 'var_bottom_nm', 'thickness_nm')),
                *(('at least 20', edited(flat, ('recipe ' + name, -50.0))) for name in ('dw_nm', 'ds_nm')),
                *(('different', edited(two, ('cell_rows', [*two['cell_rows'], extra]), ('metrics n_anchor_cells', 3)))
                  for extra in (nand, dict(nand, cell=None))),
                ('exactly one', edited(form)), ('KeyError', edited(wide, (row + 'recipe_id', 8))),
                ('differs from the recipe', edited(wide, ('recipes 0 ds_frac', 0.1))),
                *(('permittivity', solved_as(unit, *factors)) for factors in (  # In the last one only c_gnd is off.
                    (1.0, 1.0), (1.08, 1.081), (1.081, 1.08), (1.08 * 1.00009, 1.08 * 0.99991))),
                *(('nominal solve', x) for x in (part, nine, legacy, edited(equal, ('rows', bare)))),  # None kept.
                ('different pitch ratios', edited(fitted, ('rows 10 neg_ctrl_pitch_wide_ratio', 0.1))),
                *(('fall with the spacing', edited(spaced, x))
                  for x in ((row + 'neg_ctrl_pitch_wide_ratio', 0.1), ('rows 10', far))),
                ('permittivity', copied), ('names another seed', inner(('case_id', 'tierb-svt-s43-tt'))),
                ('Conflicting duplicate of case_id', inner(('case_id', 'b'))),
                ('Conflicting duplicate of case_id', edited(many, *(
                    (f'seeds {i}', edited(many['seeds'][i], ('case_id', 'x'))) for i in (1, 2)))),
                ('vt_flavor or', inner(('vt_flavor', 'hvt'))), ('or corner is not', inner(('corner', 'ss'))),
                ('names a flavour', inner(('case_id', 'tierb-hvt-s42-tt'))),
                ('names corner', inner(('case_id', 'x-ss'))), ('model', inner(('limit_ids', [grid.HVT_LIMIT]))),
                *(('model', inner(x)) for x in zip(('mc_formula', 'mc_provenance'), grid.FLAVOUR_MODELS['hvt']))):
            code, record = self.run_card({'b.json': bad})
            self.assertEqual((code, record['verdict'], expected in record['summary']), (1, 'FAIL', True), expected)
        wider = ss['beol_rows'][0]['pitch_plus20nm_cc_delta_F_per_m'] * 1.19  # Only the wider solve differs.
        apart = edited(ss, ('beol_rows 0 pitch_plus20nm_cc_delta_F_per_m', wider), (cc, wider))
        fourth = edited(seed(4, model='hvt'), ('vt_flavor', 'hvt'), ('corner', 'ff'), ('case_id', 'tierb-hvt-s04-ff'))
        swapped = (edited(ff, ('case_id', fourth['case_id'])), edited(fourth, ('case_id', ff['case_id'])))
        claim = edited(seed(42), ('case_id', 'v60-tierb-5nm-v2-svt-s42-tt'), ('cell_rows 0 delay_mean_ps', 11.0))
        posed = edited(one, ('case_id', claim['case_id']))  # Seed 1 under the producer name of batch seed 42.
        wire = edited(pex, ('rows', pex['rows'][3:4]), ('metrics n_tasks', 1), ('metrics n_layers', 1))  # 140 nm solve.
        near4 = edited(wire, ('case_id', 'near'), ('recipe ds_nm', -20.0), ('rows 0 var_s_nm', 120.0), (
            'rows 0 var_pitch_nm', 260.0))  # Its one probe is at 140 nm.
        tierb = seed(24)  # Its metal2: 75 nm wide at 85 nm spacing, 0.95 times as high, 1.0 times the permittivity.
        c85, scales = tierb['beol_rows'][1]['by_corner']['typ']['c_coup'], dict(dh_sc=0.95, deps_sc=1.0)
        m2 = edited(form, ('rows', low3[1:2]), ('rows 0 recipe_id', 7), ('metrics n_tasks', 1), ('metrics n_layers', 1))
        far = solved_as(edited(m2, ('recipe', dict(scales, dw_nm=-65.0, ds_nm=-50.0)), ('rows 0 w_mult', 2.0), (
            'rows 0 s_mult', 2.0), ('case_id', 'far')), 1.0, 0.9 * c85 / 1e-10)  # The same wire at 90 nm spacing.
        batch85 = edited(m2, ('recipes', [dict(scales, recipe_id=7, dw_frac=0.08, ds_frac=0.0)]))  # Probes 85 nm.
        single = edited(m2, ('recipe', dict(scales, dw_nm=5.0, ds_nm=0.0)))  # Probes between 85 and 90 nm.
        met, off, per = [], 'permittivity', c85 / 0.84651e-10
        for solves, probe, factor, table in (
                ((wire,), near4, 1 / 0.88573, ((0.88573, ''), (0.75, off), (0.83, off), (0.98, off))),
                ((tierb,), batch85, per, ((0.84651, ''), (0.75, off), (0.98, off))),
                ((tierb, far), single, per, (  # Both candidate spacings solved: one of the two values, nothing between.
                    (0.84651, ''), (0.761859, ''), (0.804185, 'neither'), (0.9, 'fall with'), (0.75, 'fall with'))),
                ((tierb,), single, per, ((0.804185, ''),)),  # One solved: a bound. Next: against 85 and 105 (wider) nm.
                ((tierb,), edited(batch85, ('recipes 0 ds_frac', -0.1)), per, ((0.92, ''), (0.8, 'fall with'))),
                ((tierb,), edited(single, ('recipe ds_nm', 5.0)), per, ((0.7, ''), (0.6, 'fall with')))):
            for ratio, why in table:
                x = edited(probe, ('rows 0 neg_ctrl_pitch_wide_ratio', ratio), ('negative_controls 3 observed', ratio))
                files = (*solves, solved_as(x, 1.0, factor)); met += (why, files), (why, files[::-1])
        for why, both in (*met, ('Conflicting', (pex, edited(pex, ('summary', 'x')))), ('', (ff, ss)),
                          ('identical solver', (one, other)), ('identical solver', (one, solved_as(metal2, 1.1, 1.1))),
                          *(('Conflicting duplicate of case_id', x) for x in ((named, stand), (stand, named))),
                          ('identical solver', (ff, apart)), ('names another seed', swapped), ('', (one, metal2)),
                          ('names another seed', (posed, many)), ('Conflicting duplicate of case_id', (many, posed)),
                          *(('Conflicting duplicate of case_id', x) for x in ((claim, many), (many, claim)))):
            code, record = self.run_card({f'{i}.json': ledger for i, ledger in enumerate(both)})
            self.assertEqual((code, why in record['summary']), (bool(why), True), record['summary'])
        (self.base / 'link').symlink_to(self.base); bomb = {'bomb.json.gz': b' ' * (grid.RECEIPT_BYTE_CAP + 1)}
        for files, directory in (({}, None), (bomb, None), ({}, str(self.base / 'link')), ({}, f'{self.base}/out/..')):
            self.assertEqual(self.run_card(files, directory), (2, None), directory)

    def test_publication_and_traversal_hold_directory_descriptors(self):
        folder, target, arguments = self.out.parent, self.base / 'target', ['--out', str(self.out)]
        folder.mkdir(mode=0o700); os.mkfifo(self.out)
        self.assertEqual((card.main(arguments), stat.S_ISFIFO(self.out.lstat().st_mode)), (2, True))
        self.out.unlink(); self.out.symlink_to(target)
        self.assertEqual((card.main(arguments), self.out.is_symlink(), target.exists()), (2, True, False))
        self.out.unlink()
        for mode in (0o755, 0o775, 0o1777):
            folder.chmod(mode); self.assertEqual((card.main(arguments), list(folder.iterdir())), (2, []), oct(mode))
        folder.chmod(0o700); moved, fsync, listdir = self.base / 'moved', os.fsync, os.listdir
        def swap(descriptor):  # The output directory is renamed while the file is staged.
            folder.rename(moved); folder.mkdir(mode=0o700); fsync(descriptor)
        self.assertEqual(mock.patch.object(os, 'fsync', swap)(card.main)(arguments), 0)
        self.assertEqual((list(folder.iterdir()), [path.name for path in moved.iterdir()]), ([], ['card.json']))
        root, held = self.base / 'in', self.base / 'held'; (root / 'w').mkdir(parents=True)
        (root / 'w/pex.json').write_bytes(canonical_json(extraction()))
        def move(descriptor):  # The input directory is renamed after its first listing.
            names = listdir(descriptor)
            if not held.exists(): root.rename(held); root.mkdir()
            return names
        with mock.patch.object(os, 'listdir', move):
            self.assertEqual((grid.collect_zvariant_receipts(root)['n_receipts'], held.exists()), (1, True))
