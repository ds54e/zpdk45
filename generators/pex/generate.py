# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate the extraction tables from technology and admitted formula facts."""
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
    shutil.copyfile(corners.__file__, module)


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
        shutil.copyfile(rules.ROOT/name, target)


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


def install(out):
    target = Path(out)/'libs.tech/pex'
    target.mkdir(parents=True, exist_ok=True)
    owner = release.checkout_ownership().files.get(CORNER_SOURCE)
    install_corners(out, selected=release.kit_version(), owner=owner)
    install_layout_ports(out, selected=release.kit_version())
    install_layout_rc(out, selected=release.kit_version())
    install_spiral_rc(out, selected=release.kit_version())
    install_thkox(out, selected=release.kit_version())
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
