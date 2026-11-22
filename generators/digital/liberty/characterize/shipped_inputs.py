# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Source compatibility for reproducing the existing shipped record."""

# A source gets its original record identity only for the exact bytes
# whose shipped decks and writer output were shown to be equivalent.
# All piece and final-release identities always use actual source bytes.
COMPATIBLE = {
    'generators/digital/liberty/bench.py': (
        '0db1b2a9d8dcbf3454392beda640106ed16d15c3d5bb27650749a864424e8273',
        'dbf00830d16f1a6c57326ac7d0ffdbc17565091e78de037731013bac02b4d463',
    ),
    'generators/digital/liberty/config.py': (
        'f7879ec5a596bef2ea48cee4a7db6a5c9b88e6ffceebd8cd0bb614d04fc80417',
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
        '3f0dbd2fc07715f4ffc1e7f7cc56a13b2433612b0a3fdba96603cc3496337759',
        '070e4b20de613af08853a193e06de5b35b163a765bf5d8a6eca3c39b6542b451',
    ),
}


def source_digest(name, actual):
    current, historical = COMPATIBLE.get(name, (None, None))
    return historical if actual == current else actual
