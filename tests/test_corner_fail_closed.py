# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Offline binding and exact project-card identity for every shipped section."""
import hashlib
from pathlib import Path
import re
import shutil
import tempfile
import unittest

from models.corner import generate as corner
from models.corner.loader import CARD_SHA256, verify_base
from models.mc import generate as mc

ROOT = Path(__file__).resolve().parents[1]
LIBS = {'zpdk45_corner.lib': ('ff', 'ss', 'fs', 'sf'),
        'zpdk45_mc.lib': ('tt', 'tt_mc', 'ss_mc', 'ff_mc', 'fs_mc', 'sf_mc')}
MODEL = r'(?m)^\.model (\S+) [^\n]+\n(?:\+[^\n]*\n)+'


def section(text, name):
    body, = re.findall(r'(?ims)^\.lib '+re.escape(name)+r'\n(.*?)^\.endl '+re.escape(name)+r'$', text)
    return body


def bindings(body):
    """Collect resolved model links by outer wrapper, including nested devices.

    Only a literal .0 name can bind a global placeholder in SPICE. The kit
    devices reference the private base names, which need local bins.
    """
    scopes = [{}]
    links = {}
    for line in body.splitlines():
        line = line.lower()
        words = line.split()
        if not words:
            continue
        if words[0] == '.lib':
            raise ValueError('section includes public models')
        if words[0] == '.subckt':
            if len(scopes) == 1:
                wrapper = words[1]
                if wrapper in links:
                    raise ValueError(f'duplicate wrapper {wrapper}')
                links[wrapper] = []
            scopes.append({})
        elif words[0] == '.ends':
            scopes.pop()
        elif words[0] == '.model':
            name = re.sub(r'\.\d+$', '', words[1])
            if len(scopes) == 1:
                if line not in (f'.model zpdk45_{p}fet_core.0 {p}mos level=54 version=4.8' for p in 'np'):
                    raise ValueError('public model exposed')
                # Recognises the private base name without supplying its bin.
                continue
            if name in ('nfet_core', 'pfet_core'):
                raise ValueError('public model exposed')
            scopes[-1][name] = words[1]
        elif words[0] in ('m1', 'mc1'):
            name = words[5]
            actual = next((s[name] for s in reversed(scopes) if name in s), None)
            if actual is None:
                raise ValueError('unbound inner model')
            links[wrapper].append((name, actual))
    if len(scopes) != 1 or scopes[0]:
        raise ValueError('unbalanced or public scope')
    return links


class FailClosed(unittest.TestCase):
    def assert_private_bindings(self, body):
        links = bindings(body)
        self.assertEqual(links.keys(), {'nfet_core_x', 'pfet_core_x'})
        for polarity in 'np':
            wrapper = f'{polarity}fet_core_x'
            base = f'zpdk45_{polarity}fet_core'
            self.assertEqual(len(links[wrapper]), 1, f'{wrapper} must have one model link')
            reference, resolved = links[wrapper][0]
            self.assertEqual((reference, resolved), (base, f'{base}.1'),
                             f'{wrapper} references {reference} and resolves to {resolved}')

    def test_all_sections_refuse_public_m_and_bind_private_x_models(self):
        for filename, sections in LIBS.items():
            text = (ROOT/'models/lib'/filename).read_text()
            for name in sections:
                with self.subTest(library=filename, section=name):
                    body = section(text, name)
                    self.assert_private_bindings(body)
                    self.assertIn('.options wnflag=1\n', body)
                    # A global M-form binding, a missing private model, and a
                    # fallback inside a wrapper must all be detected.
                    mutations = [body+'\n.model nfet_core.1 nmos\n',
                                 body.replace('.model zpdk45_nfet_core.1 ', '.model absent.1 ', 1),
                                 body.replace('d g s b zpdk45_nfet_core ', 'd g s b nfet_core ', 1)]
                    if name.endswith('_mc'):
                        for p in 'np':
                            mutations.append(body.replace(f'.model zpdk45_{p}fet_core.0 ',
                                                          f'.model zpdk45_{p}fet_core ', 1))
                    for bad in mutations:
                        with self.assertRaises(ValueError):
                            bindings(bad)
                    if name in ('tt', 'tt_mc'):
                        # Swap only the names on the two wrapper declarations and ends.
                        swapped, count = re.subn(
                            r'(?im)^(\.(?:subckt|ends)[ \t]+)([np])(fet_core_x)(?=\s|$)',
                            lambda m: m[1] + {'n': 'p', 'p': 'n'}[m[2].lower()] + m[3],
                            body)
                        self.assertEqual(count, 4)
                        with self.assertRaisesRegex(
                            AssertionError,
                            r'nfet_core_x references zpdk45_pfet_core and resolves to zpdk45_pfet_core\.1',
                        ):
                            self.assert_private_bindings(swapped)

    def test_embedded_parameters_byte_equal_and_tt_m_form_unchanged(self):
        base = (ROOT/'models/lib/zpdk45.lib').read_bytes()
        self.assertEqual(hashlib.sha256(base).hexdigest(), CARD_SHA256)
        models = re.findall(rb'(?m)^\.model (\S+) [^\n]+\n(?:\+[^\n]*\n)+', base)
        self.assertEqual(models, [b'nfet_core.1', b'pfet_core.1'])
        for filename, sections in LIBS.items():
            text = (ROOT/'models/lib'/filename).read_text()
            self.assertEqual(verify_base(ROOT/'models/lib'/filename), CARD_SHA256)
            for name in sections:
                blocks = list(re.finditer(MODEL, section(text, name)))
                self.assertEqual(len(blocks), 2)
                for block in blocks:
                    public = block[1].removeprefix('zpdk45_')
                    expected, = re.findall(rb'(?m)^\.model '+re.escape(public.encode())+
                                           rb' [^\n]+\n(?:\+[^\n]*\n)+', base)
                    actual = block[0].replace(block[1], public, 1).encode()
                    self.assertEqual(actual, expected)

    def test_parameter_and_header_corruption_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copyfile(ROOT/'models/lib/zpdk45.lib', root/'zpdk45.lib')
            for filename in LIBS:
                original = (ROOT/'models/lib'/filename).read_text()
                path = root/filename
                for bad in (original.replace(CARD_SHA256, '0'*64),
                            original.replace('+ level=54\n', '+ level=53\n', 1)):
                    path.write_text(bad)
                    with self.assertRaisesRegex(ValueError, 'SHA-256'):
                        verify_base(path)

    def test_mc_receipt_identity_rejects_parameter_and_wrapper_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('models/lib/zpdk45.lib', 'models/lib/zpdk45_corner.lib',
                         'models/mc/sensitivity.json', mc.SOURCE, 'devices/nfet_core.json',
                         'devices/pfet_core.json', 'tech/rules.json', 'tech/layers.json', 'tech/stack.json'):
                destination = root/name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT/name, destination)
            data = mc.load(root)
            mc.verify_source(data, root)
            path = root/'models/lib/zpdk45_corner.lib'
            original = path.read_text()
            for bad in (original.replace('+ level=54\n', '+ level=53\n', 1),
                        original.replace('delvto=', 'delvto=1+', 1),
                        original.replace('*(1-1e-12)', '*(1-1e-9)', 1),
                        original.replace('*(1+1e-12)', '*(1+1e-9)', 1),
                        original.replace('d g s b zpdk45_nfet_core ', 'd g s b nfet_core ', 1),
                        original.replace('1e-9*max(abs(nint(nf)),1)', '1e-8*max(abs(nint(nf)),1)', 1),
                        original.replace('nf={nf_count}', 'nf={nf}', 1)):
                path.write_text(bad)
                with self.assertRaisesRegex(ValueError, 'cross_source_identity'):
                    mc.verify_source(data, root)

    def test_generators_reproduce_libraries_and_tt_embeds_private_models(self):
        self.assertEqual(corner.render(ROOT), (ROOT/'models/lib/zpdk45_corner.lib').read_text())
        self.assertEqual(mc.render(), (ROOT/'models/lib/zpdk45_mc.lib').read_text())
        mc.verify_source(mc.load())
        tt = section((ROOT/'models/lib/zpdk45_mc.lib').read_text(), 'tt')
        self.assertNotIn('.lib zpdk45.lib tt\n', tt)
        for p in 'np':
            self.assertIn('M1 d g s b zpdk45_'+p+'fet_core ', tt)
