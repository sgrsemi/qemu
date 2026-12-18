Tasman RFPLL model
===================

The ``tasman-rfpll`` device at ``0x40005000`` models the Tasman RF PLL's
register interface and the fractional-divider sequence used for frequency
ramps.  It does not model the analog charge pump, loop filter, VCO or lock
detector; instead, every reference cycle it emits the complete fractional
divider to an external model, which can integrate it into the synthesized
RF frequency.

The reference/PFD clock is 40 MHz by default.  With ``INT_VALUE`` and
``FRAC_VALUE`` the target RF VCO frequency is

.. math::

   f_{out} = \left(INT\_VALUE + \frac{FRAC\_VALUE}{2^{25}}\right) f_{ref}

For example, 24 GHz with a 40 MHz reference is exactly 600.0, so
``INT_VALUE = 600`` and ``FRAC_VALUE = 0``.  24.001 GHz is
``INT_VALUE = 600`` and ``FRAC_VALUE = 838861``.

Register map
------------

All registers are 32-bit, little-endian and must be accessed as aligned
32-bit words.  Bits not listed are reserved; configuration registers keep
the value that software wrote.  Reset value is zero for every register.

.. list-table::
   :header-rows: 1
   :widths: 10 90

   * - Offset
     - Fields
   * - ``0x04`` RFPLL_CR
     - ``MUXOUT_CONTROL[4:0]`` [4:0], ``RAMP_ON`` [7], ``RF_BUF_EN`` [10],
       ``MMD_EN`` [11], ``LOCK_DET_EN`` [13], ``COMP_DELAY_SEL`` [14],
       ``DITHER_DIS`` [15], ``CP_PRECHAR_EN`` [16], ``PD_POLARITY`` [17],
       ``CP_EN`` [18], ``PFD_EN`` [19], ``PDF_DSEL[1:0]`` [21:20],
       ``PFD_IN_SEL[1:0]`` [23:22], ``CP_CURRENT_SETTING[4:0]`` [28:24]
   * - ``0x08`` RFPLL_NFR
     - ``FRAC_VALUE[24:0]`` [24:0], ``DTH_POS[4:0]`` [30:26],
       ``SDM_DIS`` [31]
   * - ``0x0c`` RFPLL_NIR
     - ``INT_VALUE[11:0]`` [11:0]
   * - ``0x10`` RFPLL_RCR
     - ``RAMP_MODE[1:0]`` [7:6], ``FAST_RAMP`` [5], ``DUAL_RAMP`` [4],
       ``FSK_RAMP`` [3], ``RAMP_DELAY`` [2], ``TRI_DELAY`` [1],
       ``SING_FULL_TRI`` [0], ``CLK_DIV_MODE[1:0]`` [9:8], ``FSK`` [10],
       ``RAMP_STATUS[4:0]`` [15:11] (read-only, reads as zero),
       ``TXDATA_TRIGGER_DELAY`` [16], ``TXDATA_TRIGGER`` [17],
       ``DEL_CLK_SEL`` [22], ``DEL_START_EN`` [23]
   * - ``0x14`` RFPLL_RKR
     - ``CLK0_DIVIDER_VALUE[11:0]`` [11:0],
       ``CLK1_DIVIDER_VALUE[11:0]`` [27:16]
   * - ``0x18`` RFPLL_DTR
     - ``RAMP0_DELAY_WORD[14:0]`` [14:0], ``RAMP0_DELAY_EN`` [15],
       ``RAMP1_DELAY_WORD[14:0]`` [30:16], ``RAMP1_DELAY_EN`` [31]
   * - ``0x20`` RFPLL_DOR
     - ``DEVIATION0_WORD[31:0]`` (signed Q7.25)
   * - ``0x24`` RFPLL_SOR
     - ``STEP0_WORD[19:0]`` [19:0]
   * - ``0x28`` RFPLL_D1R
     - ``DEVIATION1_WORD[31:0]`` (signed Q7.25)
   * - ``0x2c`` RFPLL_S1R
     - ``STEP1_WORD[19:0]`` [19:0]
   * - ``0x30`` RFPLL_CRX
     - ``BLEED_SEL[3:0]`` [3:0], ``CP_ITRIM[3:0]`` [7:4],
       ``CP_ITRIM[4]`` [8], ``RFBUF_OUTSEL`` [9], ``FORCE_DOWN`` [10],
       ``FORCE_UP`` [11], ``COMP_A_INSEL`` [12], ``DAC_MSB`` [13],
       ``COMP_A_OUT`` [14], ``COMP_B_OUT`` [15], ``DAC_SELA[3:0]``
       [19:16], ``DAC_SELB[3:0]`` [23:20], analog trim [31:24]
   * - ``0x34`` RFPLL_WAR
     - ``WAVEFORM_WADDR[15:0]`` [15:0], ``WWA_INC`` [16]
   * - ``0x38`` RFPLL_WDR
     - ``WAVEFORM_WDATA[31:0]`` [31:0]

Reserved offsets (``0x00``, ``0x1c``-``0x1f``, ``0x3c``-``0x6f``) ignore
writes and read zero.  The read-only reserved zone ``0x70``-``0x7f`` also
reads zero.

Divider and ramp model
----------------------

``MMD_EN``, ``PFD_EN`` and ``CP_EN`` must all be set for the PLL to run.
After the enabling write, the model samples one divider value on every
40 MHz reference edge (every 25 ns of QEMU virtual time).

Without ramping (``RAMP_ON = 0``) every sample is the stationary divider

.. math::

   d = INT\_VALUE + \frac{FRAC\_VALUE}{2^{25}}

With ``RAMP_ON = 1`` and ``STEP0_WORD > 0`` a sawtooth is generated.  The
first sample of a sawtooth is the stationary divider; each following
sample adds ``DEVIATION0_WORD``.  After ``STEP0_WORD`` samples the ramp
wraps back to the stationary divider and repeats:

.. math::

   d[n] = d_0 + (n \bmod STEP0\_WORD) \times \frac{DEVIATION0\_WORD}{2^{25}}

``DEVIATION0_WORD`` is a signed 32-bit Q7.25 value: one LSB is ``2^-25``
of the divider and ``0x02000000`` is one whole divider step.  The ramp
therefore covers ``(STEP0_WORD - 1) * DEVIATION0_WORD / 2^25`` divider
steps.  A negative deviation produces a falling ramp.  ``STEP0_WORD = 0``
disables the ramp even if ``RAMP_ON`` is set.

For example, a 100 MHz ramp span over 256 steps at 24 GHz has a divider
step of ``(100 MHz / 40 MHz) / 256 = 0.009765625``, so
``DEVIATION0_WORD = 0.009765625 * 2^25 = 327680``.

The sample stream starts at the first reference edge after the PLL is
enabled.  Clearing any of the three enable bits stops generation and
resets the sawtooth, so the next enabling write starts again at the
stationary divider.  Clearing only ``RAMP_ON`` continues at the stationary
divider without restarting the PLL.

Control sequence
----------------

Configure the divider and ramp before enabling the PLL.  This is the
recommended sequence for a 24 GHz sawtooth with a 100 MHz span over 256
reference cycles:

.. code-block:: c

    /* f_ref = 40 MHz, f_out = 24 GHz -> d = 600.0 */
    writel(RFPLL_BASE + 0x0c, 600);        /* NIR: INT_VALUE */
    writel(RFPLL_BASE + 0x08, 0);          /* NFR: FRAC_VALUE */

    /* DEVIATION0_WORD = 100 MHz / 256 / 40 MHz, in Q7.25 */
    writel(RFPLL_BASE + 0x20, 327680);     /* DOR: DEVIATION0_WORD */
    writel(RFPLL_BASE + 0x24, 256);        /* SOR: STEP0_WORD */
    writel(RFPLL_BASE + 0x18, 0);          /* DTR: no ramp delay */
    writel(RFPLL_BASE + 0x10, 0);          /* RCR: up-sawtooth mode */

    /* CR: RAMP_ON | MMD_EN | PFD_EN | CP_EN */
    writel(RFPLL_BASE + 0x04, 0x000c0880);

For a stationary 24 GHz output, omit ``RAMP_ON`` and the ramp registers::

    writel(RFPLL_BASE + 0x0c, 600);
    writel(RFPLL_BASE + 0x08, 0);
    writel(RFPLL_BASE + 0x04, 0x000c0800); /* MMD_EN|PFD_EN|CP_EN */

The three enable bits are ``MMD_EN`` (bit 11), ``CP_EN`` (bit 18) and
``PFD_EN`` (bit 19).  To stop the waveform, write zero to ``RFPLL_CR``
(or clear the enable bits); to keep the PLL locked but stop ramping,
clear only ``RAMP_ON``.  Changing ``DEVIATION0_WORD``, ``STEP0_WORD`` or
``RAMP_ON`` while running restarts the sawtooth from its first sample;
changing ``INT_VALUE`` or ``FRAC_VALUE`` changes the base divider of the
remainder of the current ramp.

External frequency model
------------------------

The divisor stream is enabled by setting the device's ``model`` property
to a Unix socket path or ``tcp:HOST:PORT``.  The model is a server; QEMU
connects to it.  For example::

  scripts/tasman-rfpll-model.py tcp:127.0.0.1:5555 --csv rf.csv
  qemu-system-riscv32 -M tasman_emu -kernel firmware.elf \
      -global tasman-rfpll.model=tcp:127.0.0.1:5555 \
      -global tasman-rfpll.batch-size=256

``batch-size`` is the number of samples per exchange (1-1024, default
256).  ``clock-hz`` sets the reference clock (default 40000000) and must
divide 1 GHz so that every reference cycle has an integer number of
nanoseconds; the divider equation and the emitted rate both use that
value.  If no model is configured, the register interface still works but
no sample timer is created.

Protocol version 1
^^^^^^^^^^^^^^^^^^

All integers are little-endian and there is no padding.  QEMU sends one
request at a time:

.. code-block:: text

   request:
     "TRFP"                4 bytes
     version               u32, must be 1
     count                 u32, 1 through 1024
     sequence              u32, starts at 0 and wraps
     count * record:
       timestamp_ns        u64, QEMU virtual clock
       divider_q25         i64, divider in units of 2^-25

   reply:
     "TRFA"                4 bytes
     version               u32, must match the request
     count                 u32, must match the request
     sequence              u32, must match the request

The synthesized frequency of a record is
``divider_q25 * f_ref / 2^25``.  Timestamps are exactly one reference
period apart (25 ns at 40 MHz).  QEMU waits for the whole reply before
emitting the next batch, so a slow model slows the emulation instead of
losing samples.  The main loop is blocked during an exchange, so the model
must not depend on QMP requests being processed while a batch is
outstanding.  Use ``-icount`` for reproducible instruction-driven virtual
timestamps; without it the 25 ns sample grid is still exact, but the
guest's virtual time may advance while the host waits for the model.
Connection, writes and reads have a five-second host timeout.  A
disconnect, timeout, malformed reply or connect failure reports an error
and stops the VM in ``io-error``; issue a system reset and ``cont`` to
resume, after making the model accept a new connection.

The sequence number and the ramp state restart on reset.  A normal VM
pause keeps the connection and the pending samples.  Migration is blocked
while a model endpoint is configured.

Reference model
^^^^^^^^^^^^^^^

``scripts/tasman-rfpll-model.py`` is a complete reference consumer.  It
computes the frequency of every sample, integrates phase, prints a
summary and can write a CSV with ``time_ns,divider,freq_hz,phase_cycles``.
Use ``--samples N`` for a bounded capture and ``--check-int``,
``--check-frac``, ``--check-dev`` and ``--check-steps`` to verify the
emitted sawtooth against the programmed values.  Its ``--fref`` option
must match the device ``clock-hz``.

Limitations
-----------

Only the up-sawtooth ramp (``RAMP_MODE = 0``) is modeled.  Triangle,
dual-ramp, FSK and full-triangle modes, the ramp delay words, the waveform
table and all analog tuning fields are retained in their registers but do
not affect the generated sequence.  ``RAMP_STATUS`` reads as zero, lock
detection is not modeled, and the synthesized RF waveform itself is
produced by the external model rather than by QEMU.
