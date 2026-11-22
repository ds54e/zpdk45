# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Cost split for pure-Python tests; full mode retains every original point."""
import os


def fast():
    return os.environ.get('ZPDK45_TEST_MODE') == 'fast'


def points(corners, grid, randoms, extra=()):
    return list(corners) + (list(randoms)[:3] if fast() else list(grid)+list(randoms)+list(extra))


def shard(values):
    index = int(os.environ.get('ZPDK45_TEST_SHARD', '0'))
    count = int(os.environ.get('ZPDK45_TEST_SHARDS', '1'))
    return list(values)[index::count]
