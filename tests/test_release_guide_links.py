# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that user links and instructions match the selected kit."""
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
from shutil import copytree
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from docs.guide import generate_reference
from docs.guide.links import unavailable_links
from generators.klayout import release
from generators.klayout.set_version import checkout_files, copy_checkout
from models.fit import limits
from tests.test_user_guide import anchors, broken_links

ROOT = Path(__file__).resolve().parents[1]
GUIDE = Path('docs/guide')
IO_SOURCE = 'generators/io/README.md'
IO_NOTES = '`libs.ref/zpdk45_io/README.md`'
MODEL_TABLE = '`docs/guide/reference/models.md`'
EXCLUSION_LINK = '](../limits.md#thick-oxide-transistors)'
THICK_OXIDE_TARGETS = 'The thick-oxide pair has 13 rows per polarity'
RELEASE_20_LIMITS = '### Single-die assembly and supply-grid limits in release 2.0'
RELEASE_20_LIMITS_LINK = 'limits.md#single-die-assembly-and-supply-grid-limits-in-release-20'
RELEASE_21_LIMITS = '## Version 2.1 typical-corner temperature models'
RELEASE_21_LIMITS_LINK = 'limits.md#version-21-typical-corner-temperature-models'
RELEASE_22_LIMITS = '## Version 2.2 standalone OpenRCX rules limits'
RELEASE_22_LIMITS_LINK = 'limits.md#version-22-standalone-openrcx-rules-limits'

# Hash the map of generated paths to file digests from the prior releases
# projected at each historical version.
HISTORICAL_PAGE_DIGESTS = {
    '1.1': '3c1825d4891d324e2b24a20be7e1b5c73b206f24f4119936cc392d2db41de69a',
    '1.2': 'a95829f5f2aa55f67ab8ed1774fef1803641e53b1b7a5e45519514a7e2fc09a3',
    '1.3': 'bff261d2fcb0842ab7ba57b4e0f2852e504f0a995c67ec50146f2468695f47ac',
    '1.4': '4d3c24bae9e05cd47f3b950344dcbf0397fc631025c5bcdc0b0b973422a45d71',
    '1.5': 'eb183996a55bd0388f5be97fc5060ba21b97b1876a5ed82ec5cd8c04873e1e1c',
    '1.6': 'aa0fdc70df0efa1a964b16c023cd16c7c3ab53d870123f0d3ad6990416b9a668',
    '1.7': '94944a3303637fdf657f8bb02325e883a2b03d7d3f0e0a03999650f179bff3e0',
    '2.0': '6c2d814d211a4aa185a588b12f99564a7a3146116ea90709bf2fa4c05f76f468',
    '2.1': '9a12cd9f571abbdd0097f50dcb0aa44597c6329dc2a7e089b48559a8c2f50798',
    '2.2': '4c6bfcf91056d89d744cf59a421e09b2cf8245098bfb3fa32d96321b4cc1a709',
}


def guide_pages(root):
    return [root/'README.md', root/'docs/roadmap.md', root/'docs/release-notes.md', root/'docs/limits.md',
            *sorted((root/GUIDE).rglob('*.md'))]


def stale_pages(root, rendered):
    return [str(path) for path, text in rendered.items()
            if not (root/path).is_file() or (root/path).read_bytes() != text.encode('utf-8')]


def select_version(root, version):
    return subprocess.run(
        [sys.executable, '-m', 'generators.klayout.set_version', '--', version],
        cwd=root, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'},
        capture_output=True, text=True,
    )


class ReleaseGuideLinks(unittest.TestCase):
    def assert_routes(self, root):
        selection = release.Projection(root/'tech')
        for page in guide_pages(root):
            if not selection.includes(page.relative_to(root)):
                continue
            with self.subTest(page=page.relative_to(root)):
                self.assertEqual(broken_links(page), [])
                self.assertEqual(unavailable_links(root, page, page.read_text(encoding='utf-8'), selection), [])

    def test_user_routes_match_selection(self):
        self.assert_routes(ROOT)

    def test_unavailable_link_controls(self):
        older = release.Projection(ROOT/'tech', selected=(1, 1))
        newer = release.Projection(ROOT/'tech', selected=(1, 2))
        page = ROOT/GUIDE/'README.md'
        good = '[Limits](../limits.md#thick-oxide-transistors) · [Compare the inverters](hvt-inverter.md)'
        self.assertIn('thick-oxide-transistors', anchors(ROOT/'docs/limits.md'))
        self.assertEqual(unavailable_links(ROOT, page, good, older), [])
        for url in ('../../examples/inductor/tank/README.md', 'thick-oxide.md', '../../devices/',
                    '../../generators/io/README.md#supply-path-resistance'):
            with self.subTest(url=url):
                self.assertTrue((page.parent/url.split('#')[0]).exists())
                planted = good + f' · [Exercise or notes]({url})'
                self.assertEqual(unavailable_links(ROOT, page, planted, older), [url])
                self.assertEqual(unavailable_links(ROOT, page, planted, newer), [])

    def test_installed_io_notes_follow_spiral_selection(self):
        source = (ROOT/IO_SOURCE).read_text(encoding='utf-8')
        newer = release.Projection(ROOT/'tech', selected=(1, 2))
        older = release.Projection(ROOT/'tech', selected=(1, 1))
        self.assertEqual(release.installed_text(IO_SOURCE, omitted=newer.omitted), source)
        projected = release.installed_text(IO_SOURCE, omitted=older.omitted)
        self.assertIn(MODEL_TABLE, projected)
        self.assertNotIn('zpdk45_inductor.lib', projected)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            notes = root/IO_SOURCE
            notes.parent.mkdir(parents=True)
            notes.write_text(source.replace('If the attached circuit includes', 'If you use'), encoding='utf-8')
            with patch.object(release, 'ROOT', root), self.assertRaises(ValueError):
                release.installed_text(IO_SOURCE, omitted=older.omitted)

    def test_generated_pages_are_current(self):
        rendered = generate_reference.render(include_user_pages=True)
        self.assertEqual(stale_pages(ROOT, rendered), [])
        path = GUIDE/'io-ring.md'
        with TemporaryDirectory() as directory:
            root = Path(directory)
            copy = root/path
            copy.parent.mkdir(parents=True)
            copy.write_bytes((ROOT/path).read_bytes() + b'Hand-edited paragraph.\n')
            self.assertEqual(stale_pages(root, {path: rendered[path]}), [str(path)])

    def test_release_12_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(1, 2))
        pages = generate_reference.user_pages(ROOT, selection)
        readme = pages[Path('README.md')]
        self.assertIn('Release 1.2, predictive only', readme)
        self.assertNotIn('Release 1.0', readme)

        notes = pages[Path('docs/release-notes.md')]
        self.assertIn('## 1.1\n', notes)
        self.assertIn('## 1.2\n', notes)
        self.assertNotIn('(in preparation)', notes)
        self.assertNotRegex(' '.join(notes.split()), r'\]\(status\.md\) lists 49 checks')
        self.assertIn('The published 1.0 check inventory lists 49 checks', notes)
        closing = notes.split('### Roadmap\n', 1)[1]
        self.assertNotRegex(closing, r'planned for (?:a )?later')

        roadmap = pages[Path('docs/roadmap.md')]
        self.assertIn('| 1.1 |', roadmap)
        self.assertIn('| 1.2 |', roadmap)
        later, = (line for line in roadmap.splitlines() if line.startswith('| Later |'))
        self.assertNotRegex(later.lower(), r'high-threshold|librelane|four-word|spiral inductor|'
                                         r'thick-oxide (?:io )?transistors|unlimited|no time limit')

        versions = pages[GUIDE/'versions.md']
        self.assertIn('## Which release am I using?\n', versions)
        self.assertIn('cat "$PDK_ROOT/$PDK/tech/kit.json"', versions)
        self.assertIn('Release 1.2', versions)

    def test_release_13_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(1, 3))
        pages = generate_reference.user_pages(ROOT, selection)
        readme = pages[Path('README.md')]
        self.assertIn('**Release 1.3, predictive only.**', readme)
        self.assertNotIn('**Release 1.2, predictive only.**', readme)
        self.assertIn('[Release notes](docs/release-notes.md#13)', readme)

        notes = pages[Path('docs/release-notes.md')]
        summary = notes.split('## 1.3\n', 1)[1].split('## 1.2\n', 1)[0]
        self.assertIn('pinned tools covers 51 checks', summary)
        self.assertIn('limits.md#thick-oxide-loaded-ac-in-release-13', summary)

        roadmap = pages[Path('docs/roadmap.md')]
        row, = (line for line in roadmap.splitlines() if line.startswith('| 1.3 |'))
        self.assertIn('[checked thick-oxide limits][thick-oxide-ac]', row)
        self.assertIn('[1.3 release notes](release-notes.md#13)', row)

        index = pages[GUIDE/'README.md']
        versions = pages[GUIDE/'versions.md']
        self.assertIn('[release 1.3](../release-notes.md#13)', index)
        self.assertIn('If the version field reads `1.3`, you are using Release 1.3.', versions)
        for page in (readme, summary, roadmap, index, versions):
            self.assertNotIn('in development', page)

    def test_release_14_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(1, 4))
        pages = generate_reference.user_pages(ROOT, selection)
        self.assertIn('**Release 1.4, predictive only.**', pages[Path('README.md')])
        notes = pages[Path('docs/release-notes.md')]
        summary = notes.split('## 1.4\n', 1)[1].split('## 1.3\n', 1)[0]
        self.assertIn('The 1.4 suite with the pinned tools covers 60 checks.', summary)
        self.assertIn('57 passed and three passed with known failures', summary)
        self.assertIn('| 1.4 |', pages[Path('docs/roadmap.md')])
        self.assertIn('[release 1.4](../release-notes.md#14)', pages[GUIDE/'README.md'])
        self.assertIn('If the version field reads `1.4`, you are using Release 1.4.', pages[GUIDE/'versions.md'])
        for path, page in pages.items():
            with self.subTest(path=path):
                self.assertNotRegex(page.lower(), r'in development|development kit')

    def test_release_15_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(1, 5))
        pages = generate_reference.user_pages(ROOT, selection)
        readme = ' '.join(pages[Path('README.md')].split())
        self.assertIn('**Release 1.5, predictive only.**', readme)
        self.assertIn('`make pdk` installs the same base kit as in 1.4', readme)
        summary = pages[Path('docs/release-notes.md')].split('## 1.5\n', 1)[1].split('## 1.4\n', 1)[0]
        self.assertIn('same base 650-file kit', summary)
        self.assertIn('timing libraries omit internal power', summary)
        self.assertIn('standalone verification scripts outside `make check`', summary)
        self.assertIn('separate copies of the timing libraries with power data added', summary)
        self.assertIn('The default `make pdk` timing libraries include cell leakage but omit internal power.',
                      ' '.join(summary.split()))
        roadmap = pages[Path('docs/roadmap.md')]
        self.assertIn('| 1.5 |', roadmap)
        self.assertIn('[1.5 release notes](release-notes.md#15)', roadmap)
        self.assertIn('[release 1.5](../release-notes.md#15)', pages[GUIDE/'README.md'])
        self.assertIn('If the version field reads `1.5`, you are using Release 1.5.', pages[GUIDE/'versions.md'])
        for path, page in pages.items():
            with self.subTest(path=path):
                self.assertNotRegex(page.lower(), r'in development|development kit')

    def test_release_16_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(1, 6))
        pages = generate_reference.user_pages(ROOT, selection)
        readme = ' '.join(pages[Path('README.md')].split())
        self.assertIn('**Release 1.6, predictive only.**', readme)
        self.assertIn('`make pdk` installs the same base kit as in 1.5', readme)
        self.assertIn('No banked IO Liberty file is checked into Git or installed by default.', readme)
        summary = pages[Path('docs/release-notes.md')].split('## 1.6\n', 1)[1].split('## 1.5\n', 1)[0]
        summary = ' '.join(summary.split())
        self.assertIn('`make pdk` installs the same base 650-file kit', summary)
        self.assertIn('the 60 checks in `make check` cover that base kit', summary)
        self.assertIn('the base 1.0 V IO pads and runs the base banked-cell checks', summary)
        self.assertIn('standalone verification scripts outside `make check`', summary)
        self.assertIn('At 25 °C, the source-tree tools characterize predictive IO Liberty timing '
                      'tables from routed extraction netlists', summary)
        self.assertIn('a 27 °C extraction reference', summary)
        self.assertIn('use the loaded-AC thick-oxide model only at 25 °C and the `tt` corner. '
                      'This predictive use does not qualify the model for transients.', summary)
        self.assertIn('`tt:typ`, `tt:min` and `tt:max`', summary)
        for inventory in (
            '`IO_IN_IO`, `IO_OUT_IO`, `IO_BIDIR_IO`, `IO_UP`, `IO_DOWN` | GDS, LEF, CDL, SPICE, Verilog, Xschem',
            '`IO_IN_C`, `IO_OUT_C`, `IO_BIDIR_C` | GDS, LEF, CDL, Verilog, Xschem',
            '`IO_VDDC`, `IO_VSSC`, `IO_VDDIO`, `IO_VSSIO`, `IO_ANA_C`, `IO_ANA_IO` | GDS, LEF, CDL, Xschem',
            'Corners, fillers, breakers and rail clamps | GDS, LEF, CDL',
        ):
            self.assertIn(f'| {inventory} |', summary)
        self.assertIn('No banked IO Liberty (`.lib`) file is checked into Git or installed by default', summary)
        self.assertIn('`generators/io/liberty_v16.py` and `tools/io_v16_pex_plan.py`', summary)
        self.assertIn('`tools/v16_banked_io_closure.py`. The default mode uses synthetic analytic timing.', summary)
        self.assertIn('Real extracted/STA timing requires all four inputs '
                      '(`--liberty`, `--characterization`, `--extracted` and `--sta`)', summary)
        self.assertIn('`checks/io/dual_domain_switching.py` script is an early schematic switching '
                      'prototype outside Release 1.6 verification.', summary)
        self.assertIn('It expects the 1.2 DC-only thick-oxide model and does not run against a '
                      '1.3-or-later installed kit.', summary)
        self.assertIn('In the recorded 27 °C DC-only run, the prototype failed its thin-oxide '
                      'voltage-peak and `IO_BIDIR_IO` pull-down drive checks.', summary)
        self.assertIn('1.206 V on `IO_DOWN` and 1.200 V on `IO_IN_IO`, above the 1.1 V limit.', summary)
        self.assertIn('With the installed loaded-AC model, `IO_IN_IO` still exceeded the 1.1 V limit, '
                      'reaching 1.101 V at both 25 °C and 27 °C.', summary)
        self.assertIn("The prototype's transient figures are unqualified for timing sign-off.", summary)
        roadmap = pages[Path('docs/roadmap.md')]
        self.assertIn('| 1.6 |', roadmap)
        self.assertNotIn('| 1.6 (planned) |', roadmap)
        self.assertIn('[1.6 release notes](release-notes.md#16)', roadmap)
        self.assertIn('[release 1.6](../release-notes.md#16)', pages[GUIDE/'README.md'])
        self.assertIn('If the version field reads `1.6`, you are using Release 1.6.', pages[GUIDE/'versions.md'])
        for path, page in pages.items():
            with self.subTest(path=path):
                self.assertNotRegex(page.lower(), r'in development|development kit')

    def test_release_17_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(1, 7))
        pages = generate_reference.user_pages(ROOT, selection)
        readme = ' '.join(pages[Path('README.md')].split())
        self.assertIn('**Release 1.7, predictive only.**', readme)
        self.assertNotIn('**Release 1.6, predictive only.**', readme)
        self.assertIn('`make pdk` installs the same base 650-file kit as in 1.6', readme)
        notes = pages[Path('docs/release-notes.md')]
        summary = ' '.join(notes.split('## 1.7\n', 1)[1].split('## 1.6\n', 1)[0].split())
        for phrase in (
                'the 60 checks in `make check` cover that base kit',
                'standalone verification scripts outside `make check`',
                '`tools/v17_converter_closure.py`', 'compact two-row extracted comparator',
                'converter-private conditioned copies of `IO_UP`, `IO_OUT_IO` and `IO_IN_IO`',
                '`IO_UP` level shifter includes kickback and slew conditioning',
                'propagated-clock static timing analysis', 'dual-domain die LVS',
                'closed-loop post-extraction transient simulation',
                '0.550 V and 0.625 V', '(`tt`), with `typ` wire RC, 25 °C',
                '1.0 V on `VDDC` and 1.8 V on `VDDIO`',
                '[0.1 mV terminal comparison allowance](decisions.md#dual-domain-converter-terminal-comparison)',
                'Only 0.550 V and 0.625 V passed, returning codes 7 and 9, respectively',
                'pre-layout single-supply converter simulations, both slow and fast corners returned '
                'codes 3 and 5 at the same inputs',
                'passing slice used `--vin-slice 0/5 --pex-corners typ`',
                'other eight inputs failed in the full sweep (`--vin-slice 0/1 --pex-corners typ`), '
                'which exited with status 1',
                'At 0.70 V and 0.775 V the core reached codes 11 and 14, respectively, '
                'but `pad_done` had an unsettled logic level at 65.5 ns',
                'At 0.93 V and 0.95 V the core reached code 15 and `pad_done` failed the same '
                'logic-level check at 65.5 ns',
                'ramp enable reached 0.9 V at the pad 26,062.67 ps into the run',
                '10.6 ns (four clocks) after the start edge',
                'delay put ramp equality after the last '
                'countable clock edge at 0.85, 0.8577, 0.875 and 0.91 V',
                'simulation timed out at code 15 at all four inputs, failing the timeout criterion '
                'for inputs below 0.92 V',
                'output pad series resistor was lengthened from 40 µm to 46 µm to move the comparator '
                'transition off the sampling edge at 0.550 V',
                '24 ns rise and 19 ns fall times into 2 pF',
                '1.98 mA', '0.21–0.28 V DC', 'omitted substrate capacitance for 42.9 mm',
                'Local `VDDIO` was 1.67–1.70 V and the `IO_UP` output-low level was 0.24–0.31 V',
                'a conductive substrate path between the IO and core ground domains',
                'core clock peaked at 0.86–0.96 V', '654–884 ps', '80 ps',
                '8 fF load at each controller output',
                'wire capacitance touching each controller output is 32–41 fF, including mutual capacitance',
                'limits.md#dual-domain-converter-limits-in-release-17'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, summary)
        roadmap = pages[Path('docs/roadmap.md')]
        self.assertIn('| 1.7 |', roadmap)
        self.assertNotIn('| 1.7 (planned) |', roadmap)
        self.assertIn('[1.7 release notes](release-notes.md#17)', roadmap)
        self.assertIn('[release 1.7](../release-notes.md#17)', pages[GUIDE/'README.md'])
        self.assertIn('If the version field reads `1.7`, you are using Release 1.7.', pages[GUIDE/'versions.md'])
        for path, page in pages.items():
            with self.subTest(path=path):
                self.assertNotRegex(page.lower(), r'in development|development kit')

    def test_release_20_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(2, 0))
        pages = generate_reference.user_pages(ROOT, selection)
        readme = ' '.join(pages[Path('README.md')].split())
        self.assertIn('**Release 2.0, predictive only.**', readme)
        self.assertNotIn('**Release 1.7, predictive only.**', readme)
        self.assertIn('`make pdk` installs the same base 650-file kit as in 1.7', readme)
        self.assertIn('[Release notes](docs/release-notes.md#20)', readme)
        notes = pages[Path('docs/release-notes.md')]
        summary = ' '.join(notes.split('## 2.0\n', 1)[1].split('## 1.7\n', 1)[0].split())
        for phrase in (
                '60 checks in `make check` cover that base kit',
                'standalone verification scripts outside `make check`',
                '`tools/v20_single_die_closure.py`', 'runs four stages',
                '480 × 480 µm banked IO floorplan with placeholder block outlines',
                'assembled 1200 × 600 µm die with DRC',
                'zero non-density DRC violations', 'density warnings',
                'dual-domain layout against both the generated and independent mixed netlists in LVS',
                'separate representative 480 × 255 µm wide-trunk supply grid',
                '`low`, `typ` and `high` wire resistance corners',
                'project-assumed peak currents of 5 mA core, 10 mA IO and 0.5 mA analog',
                'stand-alone extracted low-dropout regulator layout',
                'high wire RC corner', 'constant 5 mA core background load', 'nine cases',
                '200 pF external output capacitor and 100 ns load ramps between 5 and 50 µA',
                'phase margin was at least 66.0° (measured minimum 66.09°)',
                'supply pin relative to local `VSS` stayed within 8.35 mV of 0.750 V',
                'maximum deviation and its static component were both 8.343 mV',
                '0.14 µm minimum-width metal5/metal6 for top-level supply wires, with single-cut vias',
                'illustrative 1 mA core load',
                'No IR-drop or coupled-regulator result applies to the routed die',
                'python -m tools.v20_single_die_closure run --pdk build/pdk --out build/v20-closure',
                'python -m tools.v20_single_die_closure verify --closure build/v20-closure',
                '--run-controls', 'predictive checks',
                'Silicon validation, manufacturing sign-off and electromigration sign-off are outside their scope'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, summary)
        roadmap = pages[Path('docs/roadmap.md')]
        self.assertIn('| 2.0 |', roadmap)
        self.assertNotIn('| 2.0 (planned) |', roadmap)
        self.assertIn('[2.0 release notes](release-notes.md#20)', roadmap)
        self.assertIn(f']({RELEASE_20_LIMITS_LINK})', roadmap)
        self.assertIn('[release 2.0](../release-notes.md#20)', pages[GUIDE/'README.md'])
        self.assertIn('If the version field reads `2.0`, you are using Release 2.0.', pages[GUIDE/'versions.md'])
        for path, page in pages.items():
            with self.subTest(path=path):
                self.assertNotRegex(page.lower(), r'in development|development kit')

    def test_release_21_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(2, 1))
        pages = generate_reference.user_pages(ROOT, selection)
        readme = ' '.join(pages[Path('README.md')].split())
        self.assertIn('**Release 2.1, predictive only.**', readme)
        self.assertNotIn('**Release 2.0, predictive only.**', readme)
        self.assertIn('`make pdk` installs the same base 650-file kit as in 2.0', readme)
        self.assertIn('[Release notes](docs/release-notes.md#21)', readme)
        notes = pages[Path('docs/release-notes.md')]
        summary = ' '.join(notes.split('## 2.1\n', 1)[1].split('## 2.0\n', 1)[0].split())
        for phrase in (
                '60 core checks remain in `make check`', '[check results](status.md)',
                'artifact dependency ledger', 'batched cell DRC and LVS', 'device qualification matrix',
                'wire-capacitance correlation', 'multidomain power electrical rules',
                'four-terminal Kelvin interconnect coupon', '`models/fit/v21_temp/`',
                '−40 °C to 125 °C for one nominal geometry per family at the typical corner',
                'libraries shipped in 1.2–1.6 are preserved byte-for-byte',
                'At 27 °C, the published devices reproduce the shipped DC results exactly',
                'reproduces its shipped inverter switching voltage', '`gmin = 1e-12 S`',
                'sets the off-current floor for the thick-oxide pair',
                f'[measured limits]({RELEASE_21_LIMITS_LINK})', '[product decisions](decisions.md)'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, summary)
        roadmap = pages[Path('docs/roadmap.md')]
        self.assertIn('| 2.1 |', roadmap)
        self.assertNotIn('| 2.1 (planned) |', roadmap)
        self.assertIn('| 2.2 (planned) |', roadmap)
        self.assertIn('| 3.0 (planned) |', roadmap)
        self.assertIn(f']({RELEASE_21_LIMITS_LINK})', roadmap)
        self.assertIn('[2.1 release notes](release-notes.md#21)', roadmap)
        self.assertIn('[release 2.1](../release-notes.md#21)', pages[GUIDE/'README.md'])
        self.assertIn('If the version field reads `2.1`, you are using Release 2.1.', pages[GUIDE/'versions.md'])
        for path, page in pages.items():
            with self.subTest(path=path):
                self.assertNotRegex(page.lower(), r'in development|development kit')

    def test_release_22_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(2, 2))
        pages = generate_reference.user_pages(ROOT, selection)
        readme = ' '.join(pages[Path('README.md')].split())
        self.assertIn('**Release 2.2, predictive only.**', readme)
        self.assertNotIn('**Release 2.1, predictive only.**', readme)
        self.assertIn('`make pdk` installs the same base 650-file kit as in 2.1', readme)
        self.assertIn('[Release notes](docs/release-notes.md#22)', readme)
        notes = pages[Path('docs/release-notes.md')]
        summary = ' '.join(notes.split('## 2.2\n', 1)[1].split('## 2.1\n', 1)[0].split())
        for phrase in (
                '`make check` runs the 60 core checks', '[check results](status.md)',
                'Mirrored standard-cell rows', 'diagonal abutment', 'voltage drop and electromigration',
                'integrated clock-gating cells, antenna diodes, decoupling capacitors and hold-delay cells',
                'tool-driven insertion', 'shorter transient windows', 'starting the timing search from nearby results',
                'different kinds of cells, timing paths and corners', 'setup and hold at all three corners',
                'netlists and interface definitions for the SRAM tiles stay unchanged', 'a separate SPEF file',
                '[Utility cells and scan insertion](../tools/v22_utility_cells.py)',
                '`DIAGMODEL OFF` and is qualified only for isolated minimum-width wires and 1×/1× minimum-width via routes',
                'up to 56% low on adjacent layers and 14% to 31% low two layers apart against native extraction',
                'reads 8.5% to 44% low against the field-solver reference', 'up to 22.5% low in capacitance',
                'wider wires use the minimum-width resistance table', 'Use native extraction for these cases',
                f'[standalone OpenRCX limits]({RELEASE_22_LIMITS_LINK})',
                '`DIAGMODEL ON` investigation', 'failed qualification',
                'mutual capacitance 12.96% low against the field-solver reference',
                'multi-finger MOS transistors, poly resistors, MOM capacitors and interconnect from metal1 through metal6'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, summary)
        self.assertNotIn('share the field-solver results and verify them before reuse', summary)
        roadmap = pages[Path('docs/roadmap.md')]
        self.assertIn('| 2.2 |', roadmap)
        self.assertNotIn('| 2.2 (planned) |', roadmap)
        self.assertIn('| 3.0 (planned) |', roadmap)
        self.assertIn(f'[Standalone OpenRCX limits]({RELEASE_22_LIMITS_LINK})', roadmap)
        self.assertIn('[2.2 release notes](release-notes.md#22)', roadmap)
        self.assertIn('[release 2.2](../release-notes.md#22)', pages[GUIDE/'README.md'])
        self.assertIn('If the version field reads `2.2`, you are using Release 2.2.', pages[GUIDE/'versions.md'])
        for path, page in pages.items():
            with self.subTest(path=path):
                self.assertNotRegex(page.lower(), r'in development|development kit')

    def test_release_30_pages_describe_the_published_kit(self):
        selection = release.Projection(ROOT/'tech', selected=(3, 0))
        pages = generate_reference.user_pages(ROOT, selection)
        readme = ' '.join(pages[Path('README.md')].split())
        self.assertIn('**Release 3.0, predictive only.**', readme)
        self.assertNotIn('**Release 2.2, predictive only.**', readme)
        self.assertIn('`make pdk` installs the same base 650-file kit as in 2.2', readme)
        self.assertIn('`make check` runs 60 core checks', readme)
        self.assertIn('[Release notes](docs/release-notes.md#30)', readme)

        notes = pages[Path('docs/release-notes.md')]
        summary = ' '.join(notes.split('## 3.0\n', 1)[1].split('## 2.2\n', 1)[0].split())
        for phrase in (
                '`make check` runs the 60 core checks', 'run separately from the installed kit and the core checks',
                'full extracted 8×2 and 8×4 SRAM circuits', 'skewed fast-nMOS/slow-pMOS and slow-nMOS/fast-pMOS',
                'sparse two-dimensional field solver', 'built-in 100 µm, three-wire test structure',
                'no arbitrary layout reader', 'omits 3D end effects', 'floating fill', '16×4 through 32×8',
                'physical, SPICE and Verilog views', 'A characterized Liberty timing library is deferred',
                'Pelgrom local mismatch and global process variation', 'vertical PNP layouts',
                'bandgap voltage reference', 'unfitted stand-alone vertical PNP model',
                'behavioral amplifier', 'noise models in ngspice', 'transient voltage drop on multiple rails'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, summary)
        roadmap = pages[Path('docs/roadmap.md')]
        row, = (line for line in roadmap.splitlines() if line.startswith('| 3.0 |'))
        self.assertIn('](decisions.md)', row)
        self.assertIn('](release-notes.md#30)', row)
        self.assertIn('built-in 100 µm, three-wire test structure using 2D slices', row)
        self.assertIn('behavioral amplifier', row)
        self.assertIn('physical, SPICE and behavioral views', row)
        self.assertIn('A characterized timing library and other planned items that did not ship in 3.0 remain deferred', row)
        self.assertNotIn('| 3.0 (planned) |', roadmap)
        self.assertIn('[release 3.0](../release-notes.md#30)', pages[GUIDE/'README.md'])
        self.assertIn('If the version field reads `3.0`, you are using Release 3.0.', pages[GUIDE/'versions.md'])
        for path, page in pages.items():
            with self.subTest(path=path):
                self.assertNotRegex(page, r'(?i)in development|development kit|v3\.0[ab]\b')

    def test_22_projection_refuses_release_links_in_21(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            templates = generate_reference.TEMPLATE_DIRECTORY
            copytree(ROOT/templates, root/templates)
            template = root/templates/'README.toml'
            original = template.read_text(encoding='utf-8')
            template.write_text(original.replace('when = "release_22_only"\n', '', 1), encoding='utf-8')
            selection = release.Projection(ROOT/'tech', selected=(2, 1))
            with self.assertRaisesRegex(ValueError, "later release reference '2\\.2'"):
                generate_reference.user_pages(root, selection)

    def test_invalid_template_blocks_refuse_the_switch_and_restore_the_pages(self):
        with TemporaryDirectory() as directory:
            root = copy_checkout(ROOT, Path(directory))
            marker = root/'tech/kit.json'
            config = release.read(marker)
            other, = (version for version in release.selectable_versions(config) if version != config['version'])
            paths = [marker, root/'docs/status.md', root/'docs/status.inputs.toml', *guide_pages(root)]
            originals = {path: path.read_bytes() for path in paths}
            template = generate_reference.TEMPLATE_DIRECTORY/'README.toml'
            archive = root/'build/release-status'
            # On 1.2 the invalid otherwise and the non-string text are inactive.
            selection = release.Projection(root/'tech', selected=(1, 2))
            cases = (
                ('blocks = "abc"', 'blocks must be a list'),
                ('', 'blocks must be a list'),
                ('blocks = [{text = "x"}, 5]', 'block 2: expected a table'),
                ('[[blocks]]\ntext = "x"\nwhn = "spiral"', "block 1: unknown key(s) 'whn'"),
                ('[[blocks]]\ntext = "x"\nwhen = "missing"', "block 1: unknown when condition 'missing'"),
                ('[[blocks]]\ntext = "x"\nwhen = ["spiral"]', "block 1: unknown when condition ['spiral']"),
                ('[[blocks]]\ntext = "x"\notherwise = "y"', 'block 1: otherwise requires when'),
                ('[[blocks]]\ntext = "x"\nwhen = "release_12"\notherwise = 5',
                 'block 1: otherwise must be a string'),
                ('[[blocks]]\nwhen = "release_12"', 'block 1: text must be a string'),
                ('[[blocks]]\nwhen = "release_11"\ntext = 5', 'block 1: text must be a string'),
            )
            for source, error in cases:
                with self.subTest(source=source):
                    (root/template).write_text(source + '\n', encoding='utf-8')
                    message = f'{template}: {error}'
                    with self.assertRaises(ValueError) as failure:
                        generate_reference.user_pages(root, selection)
                    self.assertEqual(str(failure.exception), message)
                    result = select_version(root, other)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn(f'error: {message}\n', result.stderr)
                    self.assertNotIn('Traceback', result.stderr)
                    for path, original in originals.items():
                        self.assertEqual(path.read_bytes(), original, str(path.relative_to(root)))
                    self.assertEqual(set(archive.glob('*')) - {archive/'lock'}, set())

    def test_leaked_development_terms_and_links_refuse_the_published_selection(self):
        for older, newer, leaks in (
                ('1.3', '1.4', (
                    ('1.4', 'Release 1.4 appears outside its block.'),
                    ('spiral-rc.lib', 'See spiral-rc.lib for wire corners.'),
                    ('extraction_corners.json', 'See extraction_corners.json for the wire factors.'),
                    ('ldo.md', '[Regulator](docs/guide/ldo.md)'),
                )),
                ('1.4', '1.5', (
                    ('1.5', 'Release 1.5 appears outside its block.'),
                    ('release-notes.md#15', '[New features](docs/release-notes.md#15)'),
                )),
                ('2.0', '2.1', (
                    ('2.1', 'Release 2.1 appears outside its block.'),
                    ('v2.1.0', 'Version v2.1.0 appears outside its block.'),
                    ('release-notes.md#21', '[New features](docs/release-notes.md#21)'),
                    ('version-21-typical-corner-temperature-models',
                     f'[Temperature models](docs/{RELEASE_21_LIMITS_LINK})'),
                    ('v21_temp', 'Read models/fit/v21_temp/zpdk45_hvt.lib.'),
                )),
                ('2.2', '3.0', (
                    ('3.0', 'Release 3.0 appears outside its block.'),
                    ('release-notes.md#30', '[New features](docs/release-notes.md#30)'),
                    ('v30_pnp_bandgap', 'Read tools/v30_pnp_bandgap.py.'),
                ))):
            with self.subTest(older=older, newer=newer), TemporaryDirectory() as directory:
                root = copy_checkout(ROOT, Path(directory))
                marker = root/'tech/kit.json'
                marker.write_text(json.dumps(dict(release.read(marker), version=newer,
                                                  selectable_versions=[older, newer])))
                first = select_version(root, newer)
                self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
                archive = root/'build/release-status'
                paths = [marker, root/'docs/status.md', root/'docs/status.inputs.toml', *guide_pages(root),
                         *archive.glob('*.md'), *archive.glob('*.toml')]
                originals = {path: path.read_bytes() for path in paths}
                template = root/generate_reference.TEMPLATE_DIRECTORY/'README.toml'
                original = template.read_text()
                for token, line in leaks:
                    with self.subTest(line=line):
                        template.write_text(original + '\n[[blocks]]\ntext = ' + repr(line) + '\n')
                        result = select_version(root, older)
                        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                        self.assertIn(f"README.md: later release reference {token!r}", result.stderr)
                        self.assertEqual({path: path.read_bytes() for path in originals}, originals)
                template.write_text(original)
                restored = select_version(root, older)
                self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)

    def test_select_version_rejects_unconditional_16_release_notes_link(self):
        with TemporaryDirectory() as directory:
            root = copy_checkout(ROOT, Path(directory))
            marker = root/'tech/kit.json'
            marker.write_text(json.dumps(dict(release.read(marker), version='1.6',
                                              selectable_versions=['1.5', '1.6'])))
            template = root/generate_reference.TEMPLATE_DIRECTORY/'README.toml'
            link = '[1.6 release notes](docs/release-notes.md#16)'
            template.write_text(template.read_text() + '\n[[blocks]]\ntext = ' + repr(link) + '\n')
            result = select_version(root, '1.5')
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("README.md: later release reference '1.6'", result.stderr)

    def test_planned_16_roadmap_row_only_exempts_its_release_cell(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            templates = generate_reference.TEMPLATE_DIRECTORY
            copytree(ROOT/templates, root/templates)
            path = Path('docs/roadmap.md')
            template = root/templates/path.with_suffix('.toml')
            original = template.read_text()
            planned = '| 1.6 (planned) |'
            published = release.Projection(ROOT/'tech', selected=(1, 5))
            self.assertIn(planned, generate_reference.user_pages(root, published)[path])
            for token, reference in (
                    ('release-notes.md#16', '[Notes](release-notes.md#16)'),
                    ('#16', '[Notes](#16)'),
                    ('#16', 'See anchor #16.'),
                    ('#16', 'For the release notes, see anchor #16.'),
                    ('v1.6.0', 'Tag `v1.6.0`'),
                    ('1.6', '\n## 1.6'),
                    ('1.6', 'Release 1.6'),
                    ('1.6', 'release 1.6'),
                    ('1.6', '[1.6 release notes]'),
                    ('1.6', '`1.6`')):
                with self.subTest(reference=reference):
                    template.write_text(original.replace(planned, f'{planned} {reference}', 1))
                    with self.assertRaisesRegex(ValueError, 'later release reference') as failure:
                        generate_reference.user_pages(root, published)
                    self.assertEqual(str(failure.exception), f'{path}: later release reference {token!r}')

            template.write_text(original.replace('when = "release_15_only"\n', '', 1))
            older = release.Projection(ROOT/'tech', selected=(1, 4))
            with self.assertRaisesRegex(ValueError, "later release reference '1\\.6'"):
                generate_reference.user_pages(root, older)

    def test_select_version_rejects_unconditional_17_references_and_preserves_checkout(self):
        def make_version(root, version):
            return subprocess.run(
                ['make', 'kit-version', f'VERSION={version}', f'PYTHON={sys.executable}'],
                cwd=root, capture_output=True, text=True,
            )

        with TemporaryDirectory() as directory:
            root = copy_checkout(ROOT, Path(directory))
            marker = root/'tech/kit.json'
            marker.write_text(json.dumps(dict(release.read(marker), version='1.7',
                                              selectable_versions=['1.6', '1.7'])))
            first = select_version(root, '1.7')
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            archive = root/'build/release-status'
            entries = set(archive.iterdir())
            paths = [root/'tech/kit.json', root/'docs/status.md', root/'docs/status.inputs.toml',
                     *guide_pages(root), *entries]
            originals = {path: path.read_bytes() for path in paths}
            selection = release.Projection(root/'tech', selected=(1, 6))
            for path, token, reference in (
                    (Path('README.md'), 'release-notes.md#17', '[Notes](docs/release-notes.md#17)'),
                    (Path('README.md'), '#17', 'See anchor #17'),
                    (Path('README.md'), '#17', 'See anchor #17.'),
                    (Path('README.md'), '#17', 'For the release notes, see anchor #17.'),
                    (Path('docs/roadmap.md'), 'limits.md#dual-domain-converter-limits-in-release-17',
                     '[Converter limits](limits.md#dual-domain-converter-limits-in-release-17)'),
                    (GUIDE/'versions.md', 'v17_converter_closure', 'Run `tools/v17_converter_closure.py`.'),
                    (GUIDE/'README.md', '1.7', 'Release 1.7'),
                    (GUIDE/'versions.md', 'v1.7.0', 'Tag `v1.7.0`'),
                    (Path('docs/release-notes.md'), '#17', '[Notes](#17)')):
                with self.subTest(path=path, reference=reference):
                    template = root/generate_reference.TEMPLATE_DIRECTORY/path.with_suffix('.toml')
                    original = template.read_text(encoding='utf-8')
                    block = json.dumps(f'\n{reference}\n')
                    template.write_text(original + f'\n[[blocks]]\ntext = {block}\n', encoding='utf-8')
                    try:
                        message = f'{path}: later release reference {token!r}'
                        with self.assertRaises(ValueError) as failure:
                            generate_reference.user_pages(root, selection)
                        self.assertEqual(str(failure.exception), message)
                        for switch in (make_version, select_version):
                            result = switch(root, '1.6')
                            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                            self.assertIn(f'error: {message}\n', result.stderr)
                            self.assertEqual({path: path.read_bytes() for path in originals}, originals)
                            self.assertEqual(set(archive.iterdir()), entries)
                    finally:
                        template.write_text(original, encoding='utf-8')

    def test_planned_17_roadmap_row_only_exempts_its_release_cell(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            templates = generate_reference.TEMPLATE_DIRECTORY
            copytree(ROOT/templates, root/templates)
            path = Path('docs/roadmap.md')
            template = root/templates/path.with_suffix('.toml')
            original = template.read_text()
            planned = '| 1.7 (planned) |'
            for version in ((1, 5), (1, 6)):
                selection = release.Projection(ROOT/'tech', selected=version)
                template.write_text(original)
                self.assertIn(planned, generate_reference.user_pages(root, selection)[path])
                for reference in ('## 1.7', 'release 1.7', '`1.7`', '[1.7 release notes]', planned):
                    with self.subTest(version=version, reference=reference):
                        template.write_text(original.replace(planned, f'{planned} {reference}', 1))
                        with self.assertRaisesRegex(ValueError, "later release reference '1\\.7'"):
                            generate_reference.user_pages(root, selection)

            template.write_text(original.replace('when = "release_15_to_16"\n', '', 1))
            older = release.Projection(ROOT/'tech', selected=(1, 4))
            with self.assertRaisesRegex(ValueError, "later release reference '1\\.7'"):
                generate_reference.user_pages(root, older)

    def test_make_kit_version_rejects_unconditional_20_references(self):
        with TemporaryDirectory() as directory:
            root = copy_checkout(ROOT, Path(directory))
            marker = root/'tech/kit.json'
            marker.write_text(json.dumps(dict(release.read(marker), version='2.0',
                                              selectable_versions=['1.7', '2.0'])))
            first = select_version(root, '2.0')
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            archive = root/'build/release-status'
            entries = set(archive.iterdir())
            paths = [root/'tech/kit.json', root/'docs/status.md', root/'docs/status.inputs.toml',
                     *guide_pages(root), *entries]
            originals = {path: path.read_bytes() for path in paths}
            for path, token, reference in (
                    (Path('README.md'), 'release-notes.md#20', '[Notes](docs/release-notes.md#20)'),
                    (Path('README.md'), '#20', 'See anchor #20'),
                    (Path('README.md'), '#20', 'For the release notes, see anchor #20.'),
                    (GUIDE/'README.md', '2.0', 'Release 2.0'),
                    (GUIDE/'versions.md', 'v2.0.0', 'Tag `v2.0.0`'),
                    (Path('docs/roadmap.md'), RELEASE_20_LIMITS_LINK, f'[Limits]({RELEASE_20_LIMITS_LINK})'),
                    (Path('README.md'), 'v20_single_die_closure', 'Run `python -m tools.v20_single_die_closure`.'),
                    (Path('docs/release-notes.md'), '#20', '[Notes](#20)')):
                with self.subTest(path=path, reference=reference):
                    template = root/generate_reference.TEMPLATE_DIRECTORY/path.with_suffix('.toml')
                    original = template.read_text(encoding='utf-8')
                    block = json.dumps(f'\n{reference}\n')
                    template.write_text(original + f'\n[[blocks]]\ntext = {block}\n', encoding='utf-8')
                    try:
                        result = subprocess.run(
                            ['make', 'kit-version', 'VERSION=1.7', f'PYTHON={sys.executable}'],
                            cwd=root, capture_output=True, text=True,
                        )
                        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                        self.assertIn(f"error: {path}: later release reference {token!r}\n", result.stderr)
                        self.assertEqual({path: path.read_bytes() for path in originals}, originals)
                        self.assertEqual(set(archive.iterdir()), entries)
                    finally:
                        template.write_text(original, encoding='utf-8')

    def test_planned_21_roadmap_row_only_exempts_its_release_cell(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            templates = generate_reference.TEMPLATE_DIRECTORY
            copytree(ROOT/templates, root/templates)
            path = Path('docs/roadmap.md')
            template = root/templates/path.with_suffix('.toml')
            original = template.read_text()
            planned = '| 2.1 (planned) |'
            selection = release.Projection(ROOT/'tech', selected=(2, 0))
            self.assertIn(planned, generate_reference.user_pages(root, selection)[path])
            for reference in ('Release 2.1', '`2.1`', '[Notes](#21)', 'See anchor #21.', planned):
                with self.subTest(reference=reference):
                    template.write_text(original.replace(planned, f'{planned} {reference}', 1))
                    with self.assertRaisesRegex(ValueError, 'later release reference'):
                        generate_reference.user_pages(root, selection)

    def test_planned_20_roadmap_row_only_exempts_its_release_cell(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            templates = generate_reference.TEMPLATE_DIRECTORY
            copytree(ROOT/templates, root/templates)
            path = Path('docs/roadmap.md')
            template = root/templates/path.with_suffix('.toml')
            original = template.read_text()
            planned = '| 2.0 (planned) |'
            for version in ((1, 5), (1, 6), (1, 7)):
                selection = release.Projection(ROOT/'tech', selected=version)
                template.write_text(original)
                self.assertIn(planned, generate_reference.user_pages(root, selection)[path])
                for reference in ('\n## 2.0', 'release 2.0', '`2.0`', '[2.0 release notes]', planned):
                    with self.subTest(version=version, reference=reference):
                        template.write_text(original.replace(planned, f'{planned} {reference}', 1))
                        with self.assertRaisesRegex(ValueError, "later release reference '2\\.0'"):
                            generate_reference.user_pages(root, selection)

            template.write_text(original.replace('when = "release_15_to_17"\n', '', 1))
            older = release.Projection(ROOT/'tech', selected=(1, 4))
            with self.assertRaisesRegex(ValueError, "later release reference '2\\.0'"):
                generate_reference.user_pages(root, older)

    def test_make_kit_version_rejects_routed_io_link_in_13(self):
        with TemporaryDirectory() as directory:
            root = copy_checkout(ROOT, Path(directory))
            marker = root/'tech/kit.json'
            marker.write_text(json.dumps(dict(release.read(marker), version='1.4',
                                              selectable_versions=['1.3', '1.4'])))
            link = '[Run the routed IO comparison](checks/lvs/io_routed/check.py)'
            template = root/generate_reference.TEMPLATE_DIRECTORY/'README.toml'
            template.write_text(template.read_text() + '\n[[blocks]]\ntext = ' + repr(link) + '\n')

            def switch(version):
                return subprocess.run(['make', 'kit-version', f'VERSION={version}', f'PYTHON={sys.executable}'],
                                      cwd=root, capture_output=True, text=True)

            newer = switch('1.4')
            self.assertEqual(newer.returncode, 0, newer.stdout + newer.stderr)
            self.assertIn(link, (root/'README.md').read_text())
            pages = [root/'tech/kit.json', root/'docs/status.md', root/'docs/status.inputs.toml', *guide_pages(root)]
            archive = root/'build/release-status'
            entries = set(archive.iterdir())
            pages.extend(entries - {archive/'lock'})
            before = {path: path.read_bytes() for path in pages if path.is_file()}
            older = switch('1.3')
            self.assertEqual(older.returncode, 2, older.stdout + older.stderr)
            self.assertIn("README.md: unavailable release link 'checks/lvs/io_routed/check.py'", older.stderr)
            self.assertEqual({path: path.read_bytes() for path in before}, before)
            self.assertEqual(set(archive.iterdir()), entries)

    def test_liberty_lines_use_selected_release_unless_overridden(self):
        heading = '### State-dependent digital power'
        with TemporaryDirectory() as directory:
            root = copy_checkout(ROOT, Path(directory))
            marker = root/'tech/kit.json'
            config = release.read(marker)
            for version, include_power in (('1.4', False), ('1.5', True)):
                marker.write_text(json.dumps(dict(config, version=version, selectable_versions=['1.4', '1.5'])), encoding='utf-8')
                for checkout in (root, None):
                    root_context = patch.object(limits, 'ROOT', root) if checkout is None else nullcontext()
                    with self.subTest(version=version, checkout=checkout), root_context:
                        self.assertEqual(limits.liberty_lines(checkout).count(heading), int(include_power))
                        override = not include_power
                        lines = limits.liberty_lines(checkout, release_15=override)
                        self.assertEqual(lines.count(heading), int(override))

    def test_switching_releases_projects_and_restores_the_pages(self):
        with TemporaryDirectory() as directory:
            root = copy_checkout(ROOT, Path(directory))
            converter = root/'examples/mixed/converter/README.md'
            pair = release.selectable_versions(release.read(root/'tech/kit.json'))
            self.assertEqual(tuple(pair), ('2.2', '3.0'))
            first = select_version(root, pair[-1])
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            originals = {path: sha256((root/path).read_bytes()).digest() for path in checkout_files(root)}
            limits = root/'docs/limits.md'
            heading = '### State-dependent digital power\n'
            self.assertEqual(limits.read_text(encoding='utf-8').count(heading), 1)
            for version in pair:
                result = select_version(root, version)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_projected_pages(root, version)
                with self.subTest(version=version):
                    banked_readme = root/'generators/io/README.banked.md'
                    self.assertEqual(broken_links(converter), [], f'Converter README under {version}')
                    self.assertEqual(broken_links(banked_readme), [])
                    self.assertNotRegex(banked_readme.read_text(encoding='utf-8'), r'(?i)release\s+1\.6\b|#16\b')
                    self.assertEqual(broken_links(root/'docs/decisions.md'), [])

            self.assertEqual(set(checkout_files(root)), originals.keys())
            for path, original in originals.items():
                with self.subTest(path=path):
                    self.assertEqual(sha256((root/path).read_bytes()).digest(), original)

            # The templates also serve previously published source snapshots.
            marker = root/'tech/kit.json'
            for version in ('1.1', '1.2', '1.3', '1.4', '1.5', '1.6', '1.7', '2.0', '2.1'):
                marker.write_text(json.dumps(dict(release.read(marker), version=pair[-1],
                                                  selectable_versions=[version, pair[-1]])))
                result = select_version(root, version)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_projected_pages(root, version)
                if version == '1.1':
                    self.assert_11_paths(root)
                if version == '1.4':
                    text_14 = limits.read_text(encoding='utf-8')
                    self.assertEqual(text_14.count('State-dependent digital power'), 0)
                    # The limits also contain measurements with the value 1.5.
                    self.assertNotRegex(text_14, r'(?i)(?<![\w.])v1\.5\b|(?<![\w.^])1\.5'
                                                 r'(?!\w|\.\d| (?:(?:and|to) \d+(?:\.\d+)? )?'
                                                 r'(?:µm|nm|ns|ps|V)\b)')

    def assert_projected_pages(self, root, version):
        selection = release.Projection(root/'tech')
        self.assertEqual(selection.version, release.version(version))
        self.assert_routes(root)
        guide = root/GUIDE
        index = (guide/'README.md').read_text(encoding='utf-8')
        notes = (root/'docs/release-notes.md').read_text(encoding='utf-8')
        models = (guide/'reference/models.md').read_text(encoding='utf-8')
        release_14 = selection.version >= (1, 4)
        release_15 = selection.version >= (1, 5)
        release_16 = selection.version >= (1, 6)
        release_17 = selection.version >= (1, 7)
        release_20 = selection.version >= (2, 0)
        release_21 = selection.version >= (2, 1)
        release_22 = selection.version >= (2, 2)
        release_30 = selection.version >= (3, 0)
        roadmap = (root/'docs/roadmap.md').read_text(encoding='utf-8')
        self.assertEqual('## 3.0\n' in notes, release_30)
        self.assertEqual('](../release-notes.md#30)' in index, version == '3.0')
        self.assertEqual('| 3.0 |' in roadmap, release_30)
        self.assertEqual('## 2.2\n' in notes, release_22)
        self.assertEqual('](../release-notes.md#22)' in index, version == '2.2')
        self.assertEqual('## 2.1\n' in notes, release_21)
        self.assertEqual('](../release-notes.md#21)' in index, version == '2.1')
        self.assertEqual('## 2.0\n' in notes, release_20)
        self.assertEqual('](../release-notes.md#20)' in index, version == '2.0')
        self.assertEqual('## 1.7\n' in notes, release_17)
        self.assertEqual('](../release-notes.md#17)' in index, version == '1.7')
        self.assertEqual('## 1.6\n' in notes, release_16)
        self.assertEqual('](../release-notes.md#16)' in index, version == '1.6')
        limits = (root/'docs/limits.md').read_text(encoding='utf-8')
        self.assertEqual(RELEASE_22_LIMITS in limits, release_22)
        self.assertEqual(RELEASE_22_LIMITS_LINK in notes, release_22)
        if release_22:
            section = ' '.join(limits.split(RELEASE_22_LIMITS + '\n', 1)[1].split('\n## ', 1)[0].split())
            for phrase in ('`DIAGMODEL OFF`', 'isolated minimum-width wires', '1×/1× minimum-width via routes',
                           'up to 56% low', '14% to 31% low', '8.5% to 44% low', 'up to 22.5% low',
                           'minimum-width resistance table', 'Use native extraction',
                           '`DIAGMODEL ON`', '12.96% low'):
                with self.subTest(phrase=phrase):
                    self.assertIn(phrase, section)
        else:
            self.assertNotRegex(limits, generate_reference.RELEASE_22_REFERENCE)
        self.assertEqual(RELEASE_21_LIMITS in limits, release_21)
        if not release_21:
            self.assertNotRegex(limits, generate_reference.RELEASE_21_REFERENCE)
            self.assertNotIn('gmin = 1e-12 S', limits)
        self.assertEqual('## Dual-domain converter limits in release 1.7' in limits, release_17)
        self.assertEqual('Release 1.6 banked-IO switching checks' in limits, release_16)
        if release_20:
            section = limits.split(f'\n{RELEASE_20_LIMITS}\n', 1)[1].split('\n## ', 1)[0]
            section = ' '.join(section.split())
            for phrase in (
                    'bus connectivity on a separate abstract 480 × 480 µm banked IO floorplan',
                    'assembled 1200 × 600 µm die with DRC and LVS',
                    'representative 480 × 255 µm supply grid', 'stand-alone extracted regulator layout',
                    '| `VDD_ANALOG` from regulator output to comparator supply | ≈537 | 0.66 |',
                    '| `VDDC` core supply | 1,159–2,418 at block supply pins and 805–2,709 at level-shifter pins | 4.17 |',
                    '| `VSSC` core return | 1,047–2,310 at block supply pins and 791–2,599 at level-shifter pins | 3.07 |',
                    '| `VDDIO` IO supply | 936–2,110 at level-shifter pins | 2.87 |',
                    '| `VSSIO` IO return | 1,016–2,000 at level-shifter pins | 2.84 |',
                    'including the 18 level-shifter pins on each core rail', 'about 0.5 to 2.7 kΩ',
                    'controller has the lowest-resistance block supply and return paths',
                    'No IR-drop or coupled-regulator result applies to the routed die',
                    'peak currents are 5 mA core, 10 mA IO and 0.5 mA analog', 'illustrative 1 mA core load',
                    '50 mV, 90 mV and 10 mV', '20 mV DC error limit', '200 pF external output capacitor floor'):
                self.assertIn(phrase, section)
            notes_20 = ' '.join(notes.split('## 2.0\n', 1)[1].split('\n## ', 1)[0].split())
            for phrase in (
                    'At block supply pins, paths span 1,159–2,418 Ω on `VDDC` and 1,047–2,310 Ω on `VSSC`.',
                    'Across the 18 level-shifter pins on each core rail, the ranges are '
                    '805–2,709 Ω on `VDDC` and 791–2,599 Ω on `VSSC`.',
                    'about 0.5 to 2.7 kΩ',
                    'controller has the lowest-resistance block supply and return paths, '
                    'which give more than 2 V of calculated drop at an illustrative 1 mA core load'):
                self.assertIn(phrase, notes_20)
        else:
            self.assertNotIn(RELEASE_20_LIMITS, limits)
            self.assertNotIn('representative 480 × 255 µm supply grid', limits)
            self.assertNotRegex(limits, generate_reference.RELEASE_20_REFERENCE)
            self.assertNotRegex(limits, r'\bv20_\w+')
        self.assertEqual('## 1.5\n' in notes, release_15)
        self.assertEqual('](../release-notes.md#15)' in index, version == '1.5')
        self.assertEqual('## 1.4\n' in notes, release_14)
        self.assertEqual('](../release-notes.md#14)' in index, version == '1.4')
        self.assertEqual('](ldo.md)' in index, release_14)
        self.assertEqual('## 1.3\n' in notes, selection.version >= (1, 3))
        self.assertEqual('](../release-notes.md#13)' in index, version == '1.3')
        if not release_17:
            self.assertNotRegex(limits, r'(?i)release 1\.7\b|dual-domain-converter-limits-in-release-17')
        rendered = generate_reference.render(root, include_user_pages=True)
        if version in HISTORICAL_PAGE_DIGESTS:
            paths = [*rendered, Path('docs/limits.md')]
            checksums = {path.as_posix(): sha256((root/path).read_bytes()).hexdigest() for path in paths}
            actual = sha256(json.dumps(checksums, sort_keys=True).encode()).hexdigest()
            self.assertEqual(actual, HISTORICAL_PAGE_DIGESTS[version], version)
        for path, text in rendered.items():
            if not release_30:
                if path == Path('docs/roadmap.md') and release_15:
                    self.assertEqual(text.count('| 3.0 (planned) |'), 1)
                    text = text.replace('| 3.0 (planned) |', '| (planned) |', 1)
                self.assertNotRegex(text, generate_reference.RELEASE_30_REFERENCE, str(path))
            if not release_22:
                if path == Path('docs/roadmap.md') and release_15:
                    self.assertEqual(text.count('| 2.2 (planned) |'), 1)
                    text = text.replace('| 2.2 (planned) |', '| (planned) |', 1)
                self.assertNotRegex(text, generate_reference.RELEASE_22_REFERENCE, str(path))
            if not release_21:
                if path == Path('docs/roadmap.md') and release_15:
                    self.assertEqual(text.count('| 2.1 (planned) |'), 1)
                    text = text.replace('| 2.1 (planned) |', '| (planned) |', 1)
                self.assertNotRegex(text, generate_reference.RELEASE_21_REFERENCE, str(path))
            if not release_20:
                if path == Path('docs/roadmap.md') and release_15:
                    self.assertRegex(text, r'\| 2\.0 \(planned\) \| [^\n|]* and a finished guide \|')
                    text = text.replace('| 2.0 (planned) |', '| (planned) |', 1)
                self.assertNotRegex(text, r'(?i)(?<![\w.])(?<!Apache-)v?2\.0(?:\.0)?(?![\w]|\.\d)'
                                    r'|release-notes\.md#20|(?<![\w./-])#20(?![\w-]|\.\w)'
                                    r'|limits\.md#[\w-]+-release-20\b|\bv20_\w+',
                                    str(path))
            if not release_17:
                # The 1.5 and 1.6 roadmaps already announced 1.7 as a planned release.
                if path == Path('docs/roadmap.md') and release_15:
                    self.assertIn('| 1.7 (planned) |', text)
                    text = text.replace('| 1.7 (planned) |', '| (planned) |', 1)
                self.assertNotRegex(text, r'(?i)(?<![\w.])v?1\.7(?![\w]|\.\d)|release-notes\.md#17'
                                    r'|dual-domain-converter-limits-in-release-17|v17_converter_closure\.py',
                                    str(path))
            if not release_16:
                # The 1.5 roadmap already announced 1.6 as a planned release.
                if path == Path('docs/roadmap.md') and version == '1.5':
                    text = text.replace('| 1.6 (planned) |', '| (planned) |', 1)
                self.assertNotRegex(text, r'(?i)(?<![\w.])v?1\.6(?![\w]|\.\d)|release-notes\.md#16',
                                    str(path))
                self.assertNotRegex(text, r'README\.banked\.md|liberty_v16\.py|io_v16_pex_plan\.py'
                                           r'|v16_banked_io_closure\.py|synthetic analytic timing', str(path))
            if not release_15:
                self.assertNotRegex(text, r'(?i)(?<![\w.])v?1\.5(?![\w]|\.\d| V\b)|release-notes\.md#15',
                                    str(path))
            if not release_14:
                self.assertNotRegex(text, r'(?i)(?<![\w.])v?1\.4(?![\w]|\.\d| µm)|ldo\.md|spiral-rc\.lib',
                                    str(path))
        if selection.version < (1, 3):
            for page in guide_pages(root):
                with self.subTest(published_page=page.relative_to(root)):
                    self.assertNotRegex(page.read_text(), r'(?i)(?<![\w.])v?1\.3(?![\w]|\.\d)'
                                        r'|release-notes\.md#13|thkox_ac13|ac_range\.json')
        spiral = selection.includes('devices/ind_spiral.json')
        release_12 = selection.version >= (1, 2)
        self.assertEqual('## 1.2\n' in notes, release_12)
        for text in (index, (root/'README.md').read_text(encoding='utf-8')):
            self.assertEqual(THICK_OXIDE_TARGETS in text, release_12)
        self.assertEqual('zpdk45_inductor.lib' in models, spiral)
        self.assertEqual('zpdk45_thkox.lib' in models, selection.oxide)
        for exercise, included in (('spiral-inductor.md', spiral), ('thick-oxide.md', selection.oxide)):
            self.assertEqual(f']({exercise})' in index, included)
            text = (guide/exercise).read_text(encoding='utf-8')
            if included:
                self.assertIn('```spice', text)
            else:
                self.assertIn(EXCLUSION_LINK, text)
                self.assertNotIn('```', text)
        for available in ('hvt-inverter.md', 'librelane.md', 'sram-views.md'):
            self.assertIn(f']({available})', index)
        if release_12:
            layers = (guide/'reference/layers.md').read_text(encoding='utf-8')
            for marker, tag in (('vth', 'v1.1'), ('thkox', 'v1.2')):
                row, = (line for line in layers.splitlines() if line.startswith(f'| `{marker}` |'))
                self.assertEqual(row.split('|')[-3].strip(), tag)
                self.assertNotIn('v1.x', row)

    def assert_11_paths(self, root):
        guide = root/GUIDE
        for page in (root/'README.md', guide/'io-ring.md', guide/'reference/io-cells.md',
                     root/'docs/release-notes.md', root/'docs/limits.md'):
            with self.subTest(page=page.relative_to(root)):
                self.assertIn(IO_NOTES, page.read_text(encoding='utf-8'))
        self.assertIn('cat "$PDK_ROOT/$PDK/tech/kit.json"', (guide/'versions.md').read_text(encoding='utf-8'))
        notes = (root/'docs/release-notes.md').read_text(encoding='utf-8')
        for manifest in ('macro.json', 'views.json', 'liberty/record.json'):
            self.assertIn(f'`libs.ref/zpdk45_sram/{manifest}`', notes)

        reference = guide/'reference'
        policy = release.read(root/'tech/hvt.json')
        marker = policy['markers']['hvt']
        row, = (line for line in (reference/'layers.md').read_text(encoding='utf-8').splitlines()
                if line.startswith(f'| `{marker}` |'))
        self.assertEqual(row.split('|')[-3].strip(), policy['release'])
        self.assertNotIn('v1.x', row)
        for table, paths in {
            'layers': ['tech/layers.json'],
            'rules': ['tech/rules.json', 'tech/hvt.json'],
            'devices': ['devices/'],
            'models': ['libs.tech/ngspice/zpdk45_hvt_x.lib',
                       'libs.tech/xschem/zpdk45/model_selector_mixed_tt.sym'],
        }.items():
            text = (reference/f'{table}.md').read_text(encoding='utf-8')
            for path in paths:
                with self.subTest(table=table, path=path):
                    self.assertIn(f'`{path}`', text)
