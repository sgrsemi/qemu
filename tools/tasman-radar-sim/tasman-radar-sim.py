#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Run the Tasman FMCW radar ambience simulator from a source checkout."""

import sys

from tasman_radar_sim.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
