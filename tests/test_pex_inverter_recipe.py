# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the printed inverter recipe and live saved-layout extraction."""
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

from checks.guide.pages import OWN_LAYOUT, SHELL, blocks
from tests.hvt_fit_fixture import guarded_run

README = Path(__file__).resolve().parents[1] / 'generators/pex/README.md'
LAYOUT = 'build/pex/inv.gds'
MAKE_CALL = ['make', 'pdk']
LAYOUT_CALL = ['-m', 'examples.analog.layout.build', 'inv', LAYOUT]
EXTRACT_CALL = ['tools/zpdk45_pex.py', '--layout', LAYOUT, '--design', 'examples/analog/design/inv.json',
                '--output', 'build/pex/inv.spice']
FRESH_LAYOUT, OLD_LAYOUT = 'fresh inverter layout', 'old inverter layout'
REPLAY_SECONDS = 2  # Loaded extraction recipes and failure stubs took up to 0.554 s.

class PexInverterRecipeTests(unittest.TestCase):
    def setUp(self):
        block = SHELL.search(README.read_text(encoding='utf-8'))
        self.assertIsNotNone(block, 'Expected an opening inverter shell block')
        self.recipe = block[1]
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.layout = self.work / LAYOUT
        self.layout.parent.mkdir(parents=True)
        self.layout.write_text(OLD_LAYOUT + '\n', encoding='utf-8')
        self.log = self.work / 'calls'
        self.log.touch()
        self.write_stub('bin/make', r'''{ printf '%s\0' make "$@"; printf '\n'; } >> "$CALL_LOG"
exit "$KIT_STATUS"
''')
        self.write_stub('selected tools/bin/python', r'''{ printf '%s\0' "$@"; printf '\n'; } >> "$CALL_LOG"
case "$1" in
    -m)
        [ "$LAYOUT_STATUS" -eq 0 ] || exit "$LAYOUT_STATUS"
        printf '%s\n' "$FRESH_LAYOUT" > "$4"
        ;;
    tools/zpdk45_pex.py)
        if [ "$#" -ne 7 ] || [ "$2" != --layout ] || [ "$3" != build/pex/inv.gds ] ||
           [ "$4" != --design ] || [ "$5" != examples/analog/design/inv.json ] ||
           [ "$6" != --output ] || [ "$7" != build/pex/inv.spice ]; then
            printf '%s\n' 'Unexpected extraction arguments' >&2
            exit 2
        fi
        IFS= read -r token < "$3" || exit 2
        printf '%s\n' "$token"
        [ "$token" = "$FRESH_LAYOUT" ]
        ;;
    *) exit 127 ;;
esac
''')

    def write_stub(self, name, body):
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!/bin/sh\n' + body, encoding='utf-8')
        path.chmod(0o755)

    def replay(self, recipe, *, kit=0, layout=0):
        result = guarded_run(['/bin/sh', '+e', '-c', recipe], cwd=self.work, capture_output=True,
                             env={'PATH': str(self.work / 'bin'),
                                  'TOOLS_PREFIX': str(self.work / 'selected tools'),
                                  'CALL_LOG': str(self.log), 'FRESH_LAYOUT': FRESH_LAYOUT,
                                  'KIT_STATUS': str(kit), 'LAYOUT_STATUS': str(layout)},
                             encoding='utf-8', timeout=REPLAY_SECONDS, operation='inverter extraction recipe')
        return result, [line.removesuffix('\0').split('\0')
                        for line in self.log.read_text(encoding='utf-8').splitlines()]

    def assert_replay(self, replay, calls, status, token=None):
        result, recorded = replay
        self.assertEqual(recorded, calls, 'Unexpected command calls')
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [] if token is None else [token])

    def test_success_extracts_the_fresh_layout(self):
        self.assert_replay(self.replay(self.recipe), [MAKE_CALL, LAYOUT_CALL, EXTRACT_CALL], 0, FRESH_LAYOUT)

    def test_kit_failure_stops_before_layout_and_extraction(self):
        self.assert_replay(self.replay(self.recipe, kit=23), [MAKE_CALL], 23)

    def test_layout_failure_stops_before_extraction(self):
        self.assert_replay(self.replay(self.recipe, layout=17), [MAKE_CALL, LAYOUT_CALL], 17)

    def test_removed_layout_guard_allows_extraction_of_the_old_layout(self):
        guard = ' &&\n"$TOOLS_PREFIX/bin/python" tools/zpdk45_pex.py'
        self.assertEqual(self.recipe.count(guard), 1)
        broken = self.recipe.replace(guard, guard.removeprefix(' &&'), 1)
        replay = self.replay(broken, layout=17)
        self.assert_replay(replay, [MAKE_CALL, LAYOUT_CALL, EXTRACT_CALL], 1, OLD_LAYOUT)
        with self.assertRaisesRegex(AssertionError, 'Unexpected command calls'):
            self.assert_replay(replay, [MAKE_CALL, LAYOUT_CALL], 17)


class SavedInverterPexTests(unittest.TestCase):
    def test_tap_sizes_and_fill(self):
        from klayout import db
        from checks.pex.layout_ports.fixtures import guide
        from generators.klayout.pdk import install_inputs
        from generators.pex import generate
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        kit, output = work/'pdk', work/'rc.spice'
        install_inputs(kit)
        generate.install(kit)
        case = guide(work, kit)
        env = ['env', f'PDK_ROOT={work}', f'PDK={kit.name}', 'QT_QPA_PLATFORM=offscreen']

        def run(*argv, status=0):
            result = guarded_run([*env, sys.executable, *map(str, argv)], cwd=work,
                                 capture_output=True, text=True, timeout=60, operation='saved inverter PEX')
            self.assertEqual(result.returncode, status, result.stderr)
            return result

        cli = [README.parents[2]/'tools/zpdk45_pex.py', '--layout', case.gds, '--cell', case.cell,
               '--netlist', case.schematic, '--output', output, '--placements']
        run(*cli, case.placements)
        reference, baseline = output.read_bytes(), case.gds.read_bytes()
        page = README.parents[2]/'docs/guide'/OWN_LAYOUT
        block = dict(blocks(page.read_text(), page.name))['own-layout-draw']
        draw = block.split("python - <<'PYTHON'\n", 1)[1].rsplit('PYTHON\n', 1)[0]
        for w, length in ((350, 350), (400, 300)):
            run('-c', draw.replace('W=300, L=300', f'W={w}, L={length}'))
            run(*cli, case.placements)
            if w == 350:  # VDD-to-substrate coupling uses the drawn active outline.
                decks = [[line for line in deck.splitlines() if line.split()[1:3] != [b'VDD', b'VSS']]
                         for deck in (output.read_bytes(), reference)]
                self.assertEqual(len(decks[0]), len(decks[1]))
                for new, old in zip(*decks):
                    if new == old:
                        continue
                    # Summation order across the widened tap may move a capacitor by one ULP.
                    one, two = new.split(), old.split()
                    self.assertEqual(one[0][:1], b'C', (new, old))
                    self.assertEqual(one[:-1], two[:-1], (new, old))
                    self.assertTrue(math.isclose(float(one[-1]), float(two[-1]), rel_tol=1e-12, abs_tol=0.0),
                                    (new, old))
        explicit = work/'explicit.json'
        merged_active = 'bad landing for XN.B: tap active must be a separate rectangle'
        for name, size, origin, diagnostic in (
            ('XP', 400, None, ''), ('XP', 2005, None, 'tap size W=2005'),
            ('XN', None, (-300, 100), merged_active), ('XN', 400, (-400, 0), merged_active)):
            placements = json.loads(case.placements.read_text())
            tap = placements['instances'][name]['tap']
            if origin is not None:
                x, y = origin
                drawing = draw.replace('W=300, L=300', f'W={-x}, L=300')
                run('-c', drawing.replace('-0.65, 0, False', f'{x/1000:g}, {y/1000:g}, False'))
                tap['origin_nm'] = origin
            if size is not None:
                tap.update(W=size, L=300)
            explicit.write_text(json.dumps(placements))
            self.assertIn(diagnostic, run(*cli, explicit, status=2 if diagnostic else 0).stderr)
        for layers, diagnostic in ((((13, 3),), ''), (((1, 0), (5, 0)), 'unmatched device or tap geometry on active'),
                                   (((13, 99),), 'unsupported GDS purpose 13/99'),
                                   (((1, 3),), 'unsupported GDS purpose 1/3')):
            with self.subTest(layers=layers):
                case.gds.write_bytes(baseline)
                layout = db.Layout()
                layout.read(str(case.gds))
                for layer in layers:
                    layout.top_cell().shapes(layout.layer(*layer)).insert(db.Box(-630, 500, -530, 600))
                layout.write(str(case.gds))
                self.assertIn(diagnostic, run(*cli, case.placements, status=2 if diagnostic else 0).stderr)
                self.assertEqual(output.read_bytes(), reference)
