# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate the extraction tables from technology and admitted formula facts."""
import json
import sys
import tempfile
from pathlib import Path

from generators.pex import closed_form, rules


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
