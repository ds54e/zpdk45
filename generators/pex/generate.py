# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate the extraction tables from technology and admitted formula facts."""
from hashlib import sha256
import json
import shutil
import sys
import tempfile
from pathlib import Path

from generators.klayout import release
from generators.pex import closed_form, corners, rules


CORNER_SOURCE = f'tech/{corners.FILENAME}'


def install_corners(out, *, selected, owner, source=rules.ROOT/CORNER_SOURCE):
    """Install the approved declaration unchanged and its relocatable reader."""
    if owner != corners.RELEASE:
        raise ValueError(f'{source.name}: expected kit ownership at release {corners.RELEASE}')
    out = Path(out)
    declaration = out/corners.INSTALLED
    module = out/'generators/pex/corners.py'
    if not release.reached(owner, selected):
        declaration.unlink(missing_ok=True)
        module.unlink(missing_ok=True)
        return
    data = source.read_bytes()
    corners.parse_corners(data, source)
    declaration.parent.mkdir(parents=True, exist_ok=True)
    module.parent.mkdir(parents=True, exist_ok=True)
    declaration.write_bytes(data)
    module.write_text(release.installed_text('generators/pex/corners.py', selected))


def install_layout_rc(out, *, selected):
    """Install the user extraction module, recipe and qualification sources."""
    source = 'generators/pex/layout_rc.py'
    owners = release.checkout_ownership()
    owner = owners.files[source]
    for name in sorted(owners.required_installed(release.version(owner), source=source)):
        target = Path(out)/name
        if not release.reached(owner, selected):
            target.unlink(missing_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if name == source and selected >= (4, 0):
            target.write_bytes(release.installed_text(name, selected).encode())
        elif name == 'checks/pex/layout_rc/check.py' and (4, 0) <= selected < (5, 5):
            target.write_bytes(_shipped_layout_check(name, selected))
        else:
            shutil.copyfile(rules.ROOT/name, target)


def _project_bytes(source, selected, edits, *, root=rules.ROOT):
    fragments = [dict(path=source, start=start, end=end, replacement=original)
                 for start, end, original in edits]
    return release.installed_text(source, selected, omitted=[{'fragments': fragments}], root=root).encode()


def _shipped_layout_check(name, selected):
    """Keep the original qualification scripts in published kits."""
    checkout_import = {
        'checks/pex/layout_ports/check.py': ('    from generators import pex\n', '    kit = KIT\n', '\n'),
        'checks/pex/layout_rc/check.py': (
            '    from generators.pex.generate import layout_ports_bytes\n', '\n    kit = KIT\n', ''),
    }
    comparison = {
        'checks/pex/layout_ports/check.py': (
            '                installed.read_bytes() != (layout_ports_bytes(', '            raise layout_ports.',
            '                installed.read_bytes() != (ROOT/relative).read_bytes()):\n'),
        'checks/pex/layout_rc/check.py': (
            "    assert (kit/'generators/pex/layout_ports.py').read_bytes() == layout_ports_bytes()",
            '    inputs = Inputs(kit)\n', ''),
    }
    return _project_bytes(name, selected, (checkout_import[name], comparison[name]))


def shipped_layout_ports(source, selected, *, root=rules.ROOT):
    """Recover the layout port reader published before release 5.5."""
    edits = (
        ('from __future__ import annotations\n', 'from collections import defaultdict', ''),
        ('def decode_layer(', '    for name in DRAWING:',
         'def decode_layer(inputs, layer, datatype):\n'
         '    """Select drawing masks and the supported metal text purposes."""\n'),
        ("        purposes = entry['purposes']\n", '                    return name, purpose\n',
         "        if datatype == entry['purposes']['drawing']:\n"
         "            return name, 'drawing'\n"
         '        if name in METALS:\n'
         "            for purpose in ('label', 'pin'):\n"
         "                if datatype == entry['purposes'][purpose]:\n"),
        ('        name, purpose = decode_layer(inputs, info.layer, info.datatype,',
         '                if not shape.is_text():\n',
         '        name, purpose = decode_layer(inputs, info.layer, info.datatype)\n'
         '        for shape in top.shapes(index).each():\n'
         '            if purpose in texts:\n'),
        ("                    detail = ''\n", '                masks[name].append(rect)\n',
         "                    raise LayoutPortError(f'off-grid rectangle on {name}.drawing')\n"),
        ('    def vector(self, x, y):\n', '    def box(self, rect):\n', ''),
        ('            x, y = self.vector(x, y)\n', '            points.append(',
         '            if self.mirror:\n'
         '                y = -y\n'
         '            x, y = ((x, y), (-y, x), (-x, -y), (y, -x))[self.rotation]\n'),
        ('    tap_size: tuple', '\n\ndef _json_object', ''),
        ('    A tap may also specify W and L in nm.', '    """\n',
         '    Tech and schematic supply polarity, dimensions and all terminal nets.\n'),
        ("        tap_record, size = item['tap'], None\n", '    return placements\n',
         "        placements[name] = Placement(_transform(item['mos'], inputs, f'{name}.mos'),\n"
         "                                     _transform(item['tap'], inputs, f'{name}.tap'))\n"),
        ('def _drawn_tap_size(', '    expected = defaultdict(list)\n',
         'def _match_placements(db, inputs, schematic, placements, drawings, masks):\n'
         "    explicit_metal = set(drawings['metal1'])\n"),
        ('        w, length = placement.tap_size', '        body = _validate_template(',
         '        tap_geometry = tap(kind=tap_kind, W=TAP_SIZE_NM, L=TAP_SIZE_NM, root=inputs.root)\n'),
        ("        tap_active, = body['active']\n", '        well_name = ', ''),
    )
    data = _project_bytes(source, selected, edits, root=root)
    if sha256(data).hexdigest() != 'ce5ba9b6dc626791d1fc22cc17a234c5c42b90dca9c6f06eabe5a068cbd57230':
        raise ValueError(f'{source}: projection differs from the shipped file')
    return data


def layout_ports_bytes(selected=None, *, root=rules.ROOT):
    """Return the layout-port reader bytes for the selected kit."""
    source = 'generators/pex/layout_ports.py'
    if selected is None:
        selected = release.kit_version(root/'tech')
    if (4, 0) <= selected < (5, 5):
        return shipped_layout_ports(source, selected, root=root)
    return (root/source).read_bytes()


def install_layout_ports(out, *, selected):
    """Install the saved-layout reader and its qualification sources."""
    source = 'generators/pex/layout_ports.py'
    owners = release.checkout_ownership()
    owner = owners.files[source]
    for name in sorted(owners.required_installed(release.version(owner), source=source)):
        target = Path(out)/name
        if not release.reached(owner, selected):
            target.unlink(missing_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if name == source:
            target.write_bytes(layout_ports_bytes(selected))
        elif name == 'checks/pex/layout_ports/check.py' and (4, 0) <= selected < (5, 5):
            target.write_bytes(_shipped_layout_check(name, selected))
        else:
            shutil.copyfile(rules.ROOT/name, target)


def install_spiral_rc(out, *, selected):
    from models.passive.generate import SPIRAL_RC, render_spiral_rc

    owner = release.checkout_ownership().files.get(SPIRAL_RC)
    if owner != corners.RELEASE:
        raise ValueError(f'{SPIRAL_RC}: expected kit ownership at release {corners.RELEASE}')
    destination = Path(out)/SPIRAL_RC
    if release.reached(owner, selected):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(render_spiral_rc())
    else:
        destination.unlink(missing_ok=True)


def install_thkox(out, *, selected):
    """Install the IO extraction adapter and its qualification sources."""
    source = 'generators/pex/thkox.py'
    owners = release.checkout_ownership()
    owner = owners.files[source]
    for name in sorted(owners.required_installed(release.version(owner), source=source)):
        target = Path(out)/name
        if not release.reached(owner, selected):
            target.unlink(missing_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(rules.ROOT/name, target)


def install_complete(target):
    """Publish the validated snapshot, or remove any earlier opt-in installation."""
    from checks.pex import complete_record as record
    destination = target/record.RECORD.name
    notice = target/'complete-unavailable.txt'
    with tempfile.TemporaryDirectory(dir=target) as folder:
        snapshot = Path(folder)/destination.name
        try:
            snapshot.write_bytes(record.RECORD.read_bytes())
            record.load_record(snapshot)
        except FileNotFoundError:
            reason = f'Complete wire qualification unavailable: missing record. Regenerate with {record.COMMAND}'
        except PermissionError:
            reason = f'Complete wire qualification unavailable: unreadable record. Regenerate with {record.COMMAND}'
        except ValueError as exc:
            reason = str(exc)
        else:
            snapshot.replace(destination)
            notice.unlink(missing_ok=True)
            return
        notice.write_text(reason+'\n')
        destination.unlink(missing_ok=True)
        print(f'Complete wire model not installed: {reason}',file=sys.stderr)


def install(out, *, selected=None):
    if selected is None:
        selected = release.kit_version()
    target = Path(out)/'libs.tech/pex'
    target.mkdir(parents=True, exist_ok=True)
    owner = release.checkout_ownership().files.get(CORNER_SOURCE)
    install_corners(out, selected=selected, owner=owner)
    install_layout_ports(out, selected=selected)
    install_layout_rc(out, selected=selected)
    install_spiral_rc(out, selected=selected)
    install_thkox(out, selected=selected)
    from checks.pex.qualification import load_record, RECORD
    load_record()
    (target/RECORD.name).write_bytes(RECORD.read_bytes())
    install_complete(target)
    stack = rules.load_stack()
    documents = {'rules': rules.build_rule_table(stack),
                 'coupons': rules.build_coupons(stack),
                 'cap_coupons': closed_form.build_coupons(stack)}
    for name, data in documents.items():
        (target/(name+'.json')).write_text(json.dumps(data, indent=2, allow_nan=False)+'\n')
    return target
