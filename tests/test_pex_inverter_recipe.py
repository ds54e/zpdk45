# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the printed inverter extraction recipe with recording stand-ins."""
from pathlib import Path
import tempfile
import unittest

from checks.guide.pages import SHELL
from tests.hvt_fit_fixture import guarded_run


README = Path(__file__).resolve().parents[1] / 'generators/pex/README.md'
LAYOUT = 'build/pex/inv.gds'
MAKE_CALL = ['make', 'pdk']
LAYOUT_CALL = ['-m', 'examples.analog.layout.build', 'inv', LAYOUT]
EXTRACT_CALL = ['tools/zpdk45_pex.py', '--layout', LAYOUT,
                '--design', 'examples/analog/design/inv.json',
                '--output', 'build/pex/inv.spice']
FRESH_LAYOUT = 'fresh inverter layout'
OLD_LAYOUT = 'old inverter layout'


# Loaded extraction recipes and failure stubs took up to 0.554 s. Use the 2 s floor.
REPLAY_SECONDS = 2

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
        self.write_stub('bin/make', r'''
{ printf '%s\0' make "$@"; printf '\n'; } >> "$CALL_LOG"
exit "$KIT_STATUS"
''')
        self.write_stub('selected tools/bin/python', r'''
{ printf '%s\0' "$@"; printf '\n'; } >> "$CALL_LOG"
case "$1" in
    -m)
        if [ "$LAYOUT_STATUS" -ne 0 ]; then
            exit "$LAYOUT_STATUS"
        fi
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
        result = guarded_run(
            ['/bin/sh', '+e', '-c', recipe], cwd=self.work,
            env={'PATH': str(self.work / 'bin'),
                 'TOOLS_PREFIX': str(self.work / 'selected tools'),
                 'CALL_LOG': str(self.log), 'FRESH_LAYOUT': FRESH_LAYOUT,
                 'KIT_STATUS': str(kit), 'LAYOUT_STATUS': str(layout)},
            capture_output=True, encoding='utf-8', timeout=REPLAY_SECONDS, operation='inverter extraction recipe',
        )
        calls = [line.removesuffix('\0').split('\0')
                 for line in self.log.read_text(encoding='utf-8').splitlines()]
        return result, calls

    def assert_replay(self, replay, calls, status, token=None):
        result, recorded = replay
        self.assertEqual(recorded, calls, 'Unexpected command calls')
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [] if token is None else [token])

    def test_success_extracts_the_fresh_layout(self):
        self.assert_replay(self.replay(self.recipe), [MAKE_CALL, LAYOUT_CALL, EXTRACT_CALL],
                           0, FRESH_LAYOUT)

    def test_kit_failure_stops_before_layout_and_extraction(self):
        self.assert_replay(self.replay(self.recipe, kit=23), [MAKE_CALL], 23)

    def test_layout_failure_stops_before_extraction(self):
        self.assert_replay(self.replay(self.recipe, layout=17), [MAKE_CALL, LAYOUT_CALL], 17)

    def test_removed_layout_guard_allows_extraction_of_the_old_layout(self):
        extraction = '\n"$TOOLS_PREFIX/bin/python" tools/zpdk45_pex.py'
        guard = ' &&' + extraction
        self.assertEqual(self.recipe.count(guard), 1)
        broken = self.recipe.replace(guard, extraction, 1)
        replay = self.replay(broken, layout=17)
        self.assert_replay(replay, [MAKE_CALL, LAYOUT_CALL, EXTRACT_CALL], 1, OLD_LAYOUT)
        with self.assertRaisesRegex(AssertionError, 'Unexpected command calls'):
            self.assert_replay(replay, [MAKE_CALL, LAYOUT_CALL], 17)
