# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Emit the DC, fastest-delay and slowest-delay Liberty views."""
from .. import writer

VIEWS = ('default', 'min', 'max')


def emit(data, view):
    if view not in VIEWS:
        raise ValueError(f'Unknown Liberty view {view}')
    suffix = '' if view == 'default' else f'__{view}'
    text = writer.emit(data, library_suffix=suffix)
    writer.round_trip(data, text, library_suffix=suffix)
    return text
