# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Regenerate the infrequent full-solver wire-capacitance measurements."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

import argparse
from checks.common import job_budget
from checks.pex.qualification import generate


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work',required=True,type=Path)
    parser.add_argument('--jobs',type=int,default=min(6,job_budget()))
    args=parser.parse_args()
    generate(args.work,args.jobs)
