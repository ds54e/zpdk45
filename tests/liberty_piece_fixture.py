# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build synthetic Liberty pieces and small final-grid workspaces."""
from dataclasses import asdict
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.digital.liberty import config, writer
from generators.digital.liberty.characterize import __main__ as cli, history, pieces
from generators.digital.liberty.characterize.config import CELL_SETS, GRIDS
from generators.digital.liberty.characterize.identity import json_bytes, write


def stub_piece(work, cell, corner, *, seconds=1, jobs=1, offset=0):
    """Synthesize complete tables, including repeatable per-history measurements."""
    values, points = [], []
    scale = {'ff': 1, 'tt': 2, 'ss': 3}[corner]

    @cache
    def readings(starts):
        # At a fixed corner the synthetic readings depend on the history
        # states alone. Each slew/load point still records its own key.
        dc = dict(start=None, delay=scale*.1+offset, transition=.3)
        samples = [dc, *(dict(start=asdict(start), delay=dc['delay']-.01, transition=.32,
                              dwell_ps=500, dc_output_v=.0006, launch_error_v=.0002,
                              settling_retries=[])
                         for start in starts)]
        return samples, history.extremes(samples)

    for case in work.cases[cell]:
        arc, edge = case.get('arc'), case['edge']
        if arc:
            info = (cell, arc['source'], arc['target'], arc['timing'])
            if pieces.propagation(case):
                key = pieces.point_key(case)
                starts = work.selected.get(key[:4], ())
                samples, extremes = readings(starts)
                point = dict(point=list(key), extremes=extremes)
                if starts:
                    point['samples'] = samples
                points.append(point)
                measurements = {'cell_'+edge: samples[0]['delay'], edge+'_transition': samples[0]['transition']}
            else:
                measurements = {edge+'_constraint': .0315}
        else:
            info = (cell, case['source'], case['target'], case['timing'])
            measurements = {edge+'_capacitance' if edge != 'static' else 'leakage_power': .01}
        for kind, value in measurements.items():
            values.append(dict(zip(writer.FIELDS, (*info, kind, case['x'], case['y'],
                                                   (arc or case)['when'])), value=value))
    counts = work.counts[cell]
    receipt = dict(planned=counts, issued=counts['total'], difference=0,
                   retry_count=0, history_retry_count=0, retries=[],
                   table_entries_with_retries=0, seconds=seconds, processes=jobs, logs=f'run-{seconds}')
    content = dict(values=values, propagation=points, receipt=receipt)
    write(work.path(cell, corner), json_bytes(dict(schema=pieces.PIECE_SCHEMA,
        inputs=work.inputs(cell, corner), measurements_sha256=pieces.measurements_sha256(content),
        content=content)))


class FinalFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.out = self.root/'build'
        self.names = ('INV_X8', 'SDFF_X1')
        self.enterContext(patch.object(cli, 'ROOT', self.root))
        self.enterContext(patch.dict(CELL_SETS, final=self.names))
        self.enterContext(patch.dict(GRIDS, final=config.Grid((2, 20), (.25, 4))))

    def work(self, label, names=None, corners=tuple(config.CORNERS)):
        out = self.out/label
        report, sha = history.complete(out/'selection.json', 'final')
        return pieces.Work(out, 'final', names or self.names, corners,
                           report['selected'], sha)
