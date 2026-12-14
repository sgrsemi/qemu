# SPDX-License-Identifier: GPL-2.0-or-later
"""External FMCW radar ambience simulator for the Tasman SoC emulator.

The package implements the two socket protocols exported by the emulated
Tasman SoC:

* the RFPLL fractional-divider stream (``TRFP``/``TRFA``), and
* the ADC1 external stimulus protocol (``TADC``/``TADR``).

Using those streams it synthesises a physically motivated radar environment:
a phase-continuous local oscillator driven by the RFPLL divider sequence,
an extensible antenna array (1T1R by default), point clutter and moving
targets, and a radar-equation-scaled RX mixer/IF signal delivered to the ADC
sampling times.  All timing is expressed in the QEMU virtual-clock
nanoseconds carried by the two protocols; host wall-clock time is never
used by the signal model.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
