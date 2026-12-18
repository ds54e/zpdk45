# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise selected runtime extraction with small synthetic OCI layers."""
import io
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'env'))
try:
    import digital_tools
finally:
    sys.path.pop(0)

TCL = 'usr/share/tcltk'
LIB = 'usr/lib/x86_64-linux-gnu'
SYMLINK = tarfile.SYMTYPE
HARDLINK = tarfile.LNKTYPE


class DigitalToolsLayerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def apply(self, files=(), links=()):
        layer = io.BytesIO()
        with tarfile.open(fileobj=layer, mode='w') as archive:
            for name, data in files:
                member = tarfile.TarInfo(name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
            for name, target, kind in links:
                member = tarfile.TarInfo(name)
                member.type = kind
                member.linkname = target
                archive.addfile(member)
        layer.seek(0)
        with tarfile.open(fileobj=layer) as archive:
            digital_tools.apply_layer(archive, self.root)

    def test_whiteouts_reject_direct_and_intermediate_symlink_parents(self):
        self.apply(files=((f'{TCL}/real/item', b'direct'),
                          (f'{TCL}/real/nested/item', b'intermediate')),
                   links=((f'{TCL}/alias', 'real', SYMLINK),))
        for directory in ('alias', 'alias/nested'):
            for marker in ('.wh..wh..opq', '.wh.item'):
                with self.subTest(directory=directory, marker=marker):
                    with self.assertRaisesRegex(ValueError, 'archive path traverses symlink'):
                        self.apply(files=((f'{TCL}/{directory}/{marker}', b''),))
                    self.assertEqual((self.root / TCL / 'real/item').read_bytes(), b'direct')
                    self.assertEqual((self.root / TCL / 'real/nested/item').read_bytes(),
                                     b'intermediate')

    def test_whiteouts_unlink_final_symlinks(self):
        self.apply(files=((f'{TCL}/real/item', b'keep'), (f'{TCL}/opaque/old', b'old')),
                   links=((f'{TCL}/alias', 'real', SYMLINK),
                          (f'{TCL}/opaque/alias', '../real', SYMLINK)))
        self.apply(files=((f'{TCL}/.wh.alias', b''), (f'{TCL}/opaque/.wh..wh..opq', b'')))
        self.assertFalse((self.root / TCL / 'alias').is_symlink())
        self.assertFalse((self.root / TCL / 'opaque/alias').is_symlink())
        self.assertEqual((self.root / TCL / 'real/item').read_bytes(), b'keep')

    def test_whiteouts_clear_lower_layers_and_keep_same_layer_additions(self):
        self.apply(files=((f'{TCL}/opaque/nested/old', b'old'), (f'{TCL}/opaque/replace', b'old'),
                          (f'{TCL}/remove/item', b'old'), (f'{TCL}/replace', b'old'),
                          (f'{TCL}/keep', b'keep')))
        self.apply(files=((f'{TCL}/opaque/replace', b'new'), (f'{TCL}/replace', b'new'),
                          (f'{TCL}/opaque/.wh..wh..opq', b''), (f'{TCL}/.wh.remove', b''),
                          (f'{TCL}/.wh.replace', b'')))
        self.assertFalse((self.root / TCL / 'opaque/nested').exists())
        self.assertFalse((self.root / TCL / 'remove').exists())
        self.assertEqual((self.root / TCL / 'opaque/replace').read_bytes(), b'new')
        self.assertEqual((self.root / TCL / 'replace').read_bytes(), b'new')
        self.assertEqual((self.root / TCL / 'keep').read_bytes(), b'keep')

    def test_link_targets_use_their_archive_anchors(self):
        self.apply(files=((f'{TCL}/packages/data', b'runtime'),),
                   links=((f'{TCL}/aliases/relative', '../packages/./data', SYMLINK),
                          (f'{TCL}/aliases/absolute', f'//lib/../{TCL}/packages/data', SYMLINK),
                          (f'{TCL}/aliases/hard', f'./{TCL}/unused/../packages/data', HARDLINK),
                          (f'{TCL}/aliases/hard-absolute', f'/{TCL}/packages/data', HARDLINK),
                          (f'{TCL}/aliases/chain', 'relative', SYMLINK)))
        aliases = self.root / TCL / 'aliases'
        for name in ('relative', 'absolute', 'hard', 'hard-absolute', 'chain'):
            with self.subTest(name=name):
                self.assertEqual((aliases / name).read_bytes(), b'runtime')
        self.assertEqual((aliases / 'relative').readlink(), Path('../packages/data'))
        self.assertEqual((aliases / 'absolute').readlink(), Path('../packages/data'))
        self.assertEqual((aliases / 'chain').readlink(), Path('relative'))
        self.assertFalse((aliases / 'hard').is_symlink())
        self.assertFalse((aliases / 'hard-absolute').is_symlink())

    def test_usrmerge_maps_normalized_targets(self):
        self.apply(files=((f'{LIB}/libtest.so.1', b'library'),),
                   links=((f'{LIB}/libabsolute.so', '/./lib/x86_64-linux-gnu/libtest.so.1', SYMLINK),
                          (f'{LIB}/librelative.so', '../../../lib/x86_64-linux-gnu/libtest.so.1',
                           SYMLINK),
                          (f'{LIB}/libhard.so', 'unused/../lib/x86_64-linux-gnu/libtest.so.1',
                           HARDLINK)))
        for name in ('libabsolute.so', 'librelative.so', 'libhard.so'):
            with self.subTest(name=name):
                self.assertEqual((self.root / LIB / name).read_bytes(), b'library')

    def test_links_reject_upward_escapes(self):
        for kind, relative_escape in ((SYMLINK, '../../../..'), (HARDLINK, '..')):
            for target in (f'{relative_escape}/{TCL}/data', f'/../{TCL}/data',
                           f'/lib/../../{TCL}/data'):
                with self.subTest(kind=kind, target=target):
                    with self.assertRaisesRegex(ValueError, 'unsafe archive member'):
                        self.apply(links=((f'{TCL}/alias', target, kind),))
                    self.assertFalse((self.root / TCL / 'alias').is_symlink())

    def test_links_reject_targets_outside_selected_runtime(self):
        for kind, relative_target in ((SYMLINK, '../unselected/data'),
                                      (HARDLINK, 'usr/share/unselected/data')):
            for target in (relative_target, '/lib/../share/tcltk/data', f'/{LIB}/libomp.so.5'):
                with self.subTest(kind=kind, target=target):
                    with self.assertRaisesRegex(ValueError, 'link leaves selected runtime'):
                        self.apply(links=((f'{TCL}/alias', target, kind),))
                    self.assertFalse((self.root / TCL / 'alias').is_symlink())

    def test_links_reject_empty_targets(self):
        for kind in (SYMLINK, HARDLINK):
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(ValueError, 'empty archive link target'):
                    self.apply(links=((f'{TCL}/alias', '', kind),))

    def test_links_reject_symlinked_target_directories(self):
        self.apply(files=((f'{TCL}/real/nested/data', b'runtime'),),
                   links=((f'{TCL}/directory', 'real', SYMLINK),))
        for kind, target in ((SYMLINK, 'directory/nested/data'),
                             (HARDLINK, f'{TCL}/directory/nested/data')):
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(ValueError, 'archive path traverses symlink'):
                    self.apply(links=((f'{TCL}/alias', target, kind),))
                self.assertFalse((self.root / TCL / 'alias').is_symlink())

    def test_hardlink_rejects_symlink_source(self):
        self.apply(files=((f'{TCL}/data', b'keep'),), links=((f'{TCL}/alias', 'data', SYMLINK),))
        with self.assertRaisesRegex(ValueError, 'archive path traverses symlink'):
            self.apply(links=((f'{TCL}/copy', f'{TCL}/alias', HARDLINK),))
        self.assertFalse((self.root / TCL / 'copy').exists())

    def test_deferred_hardlink_rejects_symlink_destination(self):
        with self.assertRaisesRegex(ValueError, 'archive path traverses symlink'):
            self.apply(files=((f'{TCL}/source', b'source'), (f'{TCL}/other', b'keep')),
                       links=((f'{TCL}/alias', f'{TCL}/source', HARDLINK),
                              (f'{TCL}/alias', 'other', SYMLINK)))
        self.assertEqual((self.root / TCL / 'other').read_bytes(), b'keep')

    def test_cyclic_symlink_fails_cleanly(self):
        self.apply(links=((f'{TCL}/first', 'second', SYMLINK),))
        with self.assertRaisesRegex(ValueError, 'cyclic runtime link'):
            self.apply(links=((f'{TCL}/second', 'first', SYMLINK),))
        self.assertFalse((self.root / TCL / 'second').is_symlink())
