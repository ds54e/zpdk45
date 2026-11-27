# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the guide's kit build with a recording Make stand-in."""
import os
from pathlib import Path
import subprocess
import unittest

from checks.guide.pages import blocks


ROOT = Path(__file__).resolve().parents[1]


class InstallBlockFailureTests(unittest.TestCase):
    def test_install_gates_the_build_and_kit_selection(self):
        page = ROOT/'docs/guide/install.md'
        install = dict(blocks(page.read_text(encoding='utf-8'), page.name))['install']
        script = r'''
tools_status=$1
build_status=$2
make() {
    printf 'make %s\n' "$*"
    case "$*" in
        tools-check) return "$tools_status" ;;
        pdk) return "$build_status" ;;
        *) return 2 ;;
    esac
}
''' + install + r'''
block_status=$?
printf 'block status=%s\n' "$block_status"
printf 'caller%s%s\n' "${PDK_ROOT+ PDK_ROOT=$PDK_ROOT}" "${PDK+ PDK=$PDK}"
"$BASH" --noprofile --norc -c '
    printf "child%s%s\n" "${PDK_ROOT+ PDK_ROOT=$PDK_ROOT}" "${PDK+ PDK=$PDK}"
'
'''
        cases = (
            (0, 0, ['make tools-check', 'make pdk'], 0),
            (17, 0, ['make tools-check'], 17),
            (0, 23, ['make tools-check', 'make pdk'], 23),
        )
        for tools_status, build_status, calls, status in cases:
            with self.subTest(tools_status=tools_status, build_status=build_status):
                result = subprocess.run(
                    ['bash', '--noprofile', '--norc', '+e', '-c', script,
                     'install-guide', str(tools_status), str(build_status)],
                    cwd=ROOT, env={'PATH': os.defpath},
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                selectors = f' PDK_ROOT={ROOT/"build"} PDK=pdk' if status == 0 else ''
                self.assertEqual(result.stdout.splitlines(), [
                    *calls, f'block status={status}', 'caller'+selectors, 'child'+selectors,
                ])
