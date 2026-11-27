# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reviewed combined categories derived from rule operands, never native output."""

from generators.klayout.release import includes

# Every multi-category set needs an explicit entry and a physical explanation.
OXIDE_COMBINATIONS = {
    ('PRJ.THKOX.2', 'PRJ.VT.1'):
        'An orphan oxide rectangle within the minimum gap also violates spacing to the selected marker.',
    ('PRJ.THKOX.6', 'PRJ.VT.1'):
        'The gate is covered only by an oxide polygon with the wrong shape.',
    ('PRJ.THKOX.6', 'PRJ.VT.1', 'PRJ.VTH.1', 'PRJ.VTH.2'):
        'A triangular oxide intrusion invalidates the core gate and the narrow vth triangle meets vtg.',
    ('PRJ.THKOX.6', 'PRJ.VT.1', 'PRJ.VTH.2'):
        'A triangular oxide intrusion invalidates the HVT gate and its vth marker meets vtg.',
    ('PRJ.VT.1', 'PRJ.VTH.1', 'PRJ.VTH.2'):
        'A narrow vth triangle intrudes into the IO gate and meets the vtg triangle.',
}

COMBINED = {
    ('PRJ.VT.1', 'PRJ.VTH.2'):
        'Abutting split markers or overlapping markers on one gate also violate unlike-marker spacing.',
    ('ACTIVE.3', 'ACTIVE.4'):
        'Active outside the well necessarily also lacks the required positive well enclosure.',
    ('CONTACT.3', 'METAL1.3'):
        'A contact outside every permitted landing is outside metal1 and necessarily lacks its positive metal1 enclosure.',
    ('METAL4.3', 'VIA3.4'):
        'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.',
    ('METAL4.4', 'VIA4.3'):
        'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.',
    ('METAL5.3', 'VIA4.4'):
        'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.',
    ('METAL5.4', 'VIA5.3'):
        'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.',
    ('METAL6.3', 'VIA5.4'):
        'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.',
    ('METAL6.4', 'VIA6.3'):
        'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.',
    ('METAL7.3', 'VIA6.4'):
        'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.',
    ('METAL7.4', 'VIA7.3'):
        'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.',
    ('METAL8.3', 'VIA7.4'):
        'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.',
    ('METAL8.4', 'VIA8.3'):
        'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.',
    ('METAL9.3', 'VIA8.4'):
        'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.',
    ('METAL9.4', 'VIA9.3'):
        'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.',
    ('METAL10.3', 'VIA9.4'):
        'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.',
    ('METAL1.4', 'VIA1.3'):
        'A cut outside this metal cannot satisfy this same metal/cut enclosure, including zero enclosure.',
    ('METAL2.3', 'VIA1.4'):
        'A cut outside this metal cannot satisfy this same metal/cut enclosure, including zero enclosure.',
    ('METAL2.4', 'VIA2.3'):
        'A cut outside this metal cannot satisfy this same metal/cut enclosure, including zero enclosure.',
    ('METAL3.3', 'VIA2.4'):
        'A cut outside this metal cannot satisfy this same metal/cut enclosure, including zero enclosure.',
    ('METAL3.4', 'VIA3.3'):
        'A cut outside this metal cannot satisfy this same metal/cut enclosure, including zero enclosure.',
    ('PRJ.WELL.TAP.1', 'PRJ.WELL.TAP.2'):
        'An island with no own-well tap violates both tap distance and tap presence.',
    ('ACTIVE.3', 'ACTIVE.4', 'VT.1'):
        'Removing the varactor well violates active enclosure, active containment and containment of the retained threshold marker.',
}
if includes('checks/drc/thkox.py'):
    COMBINED.update(OXIDE_COMBINATIONS)


def validate_expected(expected):
    key = tuple(sorted(expected))
    if len(key) > 1 and (key not in COMBINED or not COMBINED[key].strip() or '\n' in COMBINED[key]):
        raise ValueError('Unlisted combined category set: '+str(key))
