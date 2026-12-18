# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exact source compatibility for the shipped Liberty records."""
from hashlib import sha256

TIMING_BENCH = 'generators/digital/liberty/bench.py'
TIMING_BENCH_BEFORE_GUARDS = '0db1b2a9d8dcbf3454392beda640106ed16d15c3d5bb27650749a864424e8273'

# A source gets its original record identity only for the exact bytes
# whose shipped decks and writer output were shown to be equivalent.
# Timing piece identities always use actual source bytes.
COMPATIBLE = {
    TIMING_BENCH: (
        'a7f032c1312b8ce0a01d788cdd7f9fd9afbdf341dc9a88a325334f575fb8dc6e',
        'dbf00830d16f1a6c57326ac7d0ffdbc17565091e78de037731013bac02b4d463',
    ),
    'generators/digital/liberty/config.py': (
        '786410060b6415e19fda2dfa84f69d9a306f6493a430da1189f5fdf3c1fa5617',
        '1920996a3967e2cb2ab04374dd99aead6e41599e602c9873f0a557cf8bbc5dbb',
    ),
    'generators/digital/liberty/record.py': (
        'a8b3ceccb8eb55e911582b75578c72a3ccadfabda631b7d4bf48b1aa44f68be9',
        '118c3e86e1e75d3ad6f97551c3ee8cff46cb00acf9a5f8ccc508515bae75c4de',
    ),
    'generators/digital/liberty/run.py': (
        'd6766e61a5cb3ddfc614ecb4df1f4464305b69e99305ac32c146166222f4eaaa',
        '1a93e87895ef4f8b5c8af597b3f09e330de49df5ec24e1c53db0bddf84fc7e26',
    ),
    'generators/digital/liberty/writer.py': (
        '6b74f5c9361a93f57339c33c118ffd69e6390786fed9e136039f20c1be3ef8e7',
        '070e4b20de613af08853a193e06de5b35b163a765bf5d8a6eca3c39b6542b451',
    ),
}

# Historical and compatible power source hashes for releases before 6.0.
# Power bindings include the producer modules. The frozen timing verifier
# also checks the table assembly source.
SHIPPED_POWER_SOURCES = {
    'generators/digital/power/bench.py': (
        '54eb22181d2e5b59666ba3a3a6f9caa5308d3a46495e6e63367a654018e4b9fd',
        'b09d93a2d440b83df91a1468f2affe307bd4957a51d572297ec50b09a8ce8a2d',
    ),
    'generators/digital/power/liberty/tables.py': (
        'cbd045f24fc66794bc39f3c1941fe96f330e9e4b5425eb7daae6dbc2ad33e42e',
        '70a50b8341762a32062439a24d7781fee6049f026bc4efa2bb5e8a64415d93e8',
        '5d7bc2b55fd151bc64897c851b64102b37a7ab206ef5f2e5c51553f6c634fd6c',
        '9eae0678d139f28a82d2da00fda0bed25b67ced93b2f84be6f5b454d8037e506',
    ),
    'generators/digital/power/record.py': (
        '3449541c831e48c5c752dcc34e2440668626f244d421d0f7d1012afee76f5145',
        'a352561a3c7f696aaeea316feb1e3dfc8d3cad5b91bae42d37f50d36c80c07df',
    ),
}


def matches_shipped_power_sources(root):
    return all(sha256((root/name).read_bytes()).hexdigest() in known
               for name, known in SHIPPED_POWER_SOURCES.items())


def source_digest(name, actual):
    if name in SHIPPED_POWER_SOURCES:
        known = SHIPPED_POWER_SOURCES[name]
        if actual not in known:
            raise ValueError(f'Unrecognized shipped power source: {name}')
        return known[0]
    current, historical = COMPATIBLE.get(name, (None, None))
    return historical if actual == current else actual


def matches_timing_bench(actual, recorded):
    return actual == recorded or (actual == COMPATIBLE[TIMING_BENCH][0]
                                  and recorded == TIMING_BENCH_BEFORE_GUARDS)
