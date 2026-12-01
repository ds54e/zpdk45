# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Application entry point used by the extraction command."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def run(request):
    import pya
    from generators.pex.extract import application_version
    from generators.pex.spice_writer import write
    application_version(pya.Application.instance().version())
    job = json.loads(Path(request).read_text())
    try:
        if job.get('mode') == 'layout_rc':
            from generators.pex.layout_rc import write_layout_rc
            capacitance_report = write_layout_rc(job)
        else:
            design = json.loads(Path(job['design']).read_text())
            result=write(design, job['layout'], job['output'], section_limit=job.get('section_limit',5000),
                         section_store=job.get('section_store'))
            capacitance_report = result['capacitance_report']
        if job.get('report'):
            Path(job['report']).write_text(json.dumps(capacitance_report, allow_nan=False))
    except Exception as exc:
        Path(job['error']).write_text(json.dumps({'error': str(exc)}))
        raise


if __name__ == '__main__':
    run(request)
