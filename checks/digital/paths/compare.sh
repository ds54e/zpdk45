#!/bin/sh
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
# Launch the standalone measurement from the kit root.
set -eu
exec "${PYTHON:-${TOOLS_PREFIX:-build/tools}/bin/python}" -B -c '
from env.python_requirement import require_python
require_python()
from checks.digital.paths.compare import main
raise SystemExit(main())
' "$@"
