# SPDX-License-Identifier: GPL-2.0-or-later
"""Qt main window for the Tasman emulator frontend."""

from __future__ import annotations

import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__
from .qemu import (
    DEFAULT_MACHINE,
    ElfError,
    ElfInfo,
    QemuConfig,
    QemuError,
    QemuProcess,
    SemihostingConfig,
    find_default_qemu,
    format_command,
    inspect_image,
    parse_extra_args,
    resolve_qemu_executable,
)
from .qtcompat import (
    QSettings,
    QT_API,
    QT_VERSION,
    Qt,
    QtGui,
    QtWidgets,
    QTimer,
    Signal,
    Slot,
)
from .stimulus import (
    ADCStimulusServer,
    StimulusError,
    StimulusStats,
    WAVEFORM_SHAPES,
    Waveform,
)
from .waveform_preview import WaveformPreview

ANSI_ESCAPE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[@-Z\\-_]|\][^\x07]*(?:\x07|\x1b\\))"
)
DEFAULT_ENDPOINT_TEXT = "tcp:127.0.0.1:<assigned at start>"
MAX_UART_BLOCKS = 200_000
MAX_LOG_BLOCKS = 50_000
MAX_RECENT_FILES = 8
WINDOW_TITLE = "Tasman Emulator GUI"


class MainWindow(QtWidgets.QMainWindow):
    """Frontend for a single qemu-system-riscv32 instance."""

    uart_text = Signal(str)
    log_text = Signal(str)
    process_finished = Signal(int)
    stimulus_event = Signal(str, object)

    def __init__(
        self,
        *,
        settings: QSettings | None = None,
        initial: dict[str, Any] | None = None,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings if settings is not None else QSettings()
        self._process: QemuProcess | None = None
        self._stimulus: ADCStimulusServer | None = None
        self._started_at: float | None = None
        self._last_command: list[str] = []
        self._restart_pending = False
        self._force_kill_timer: QTimer | None = None
        self._closing = False
        self._uart_bytes = 0
        self._log_bytes = 0
        self._recent_files: list[str] = []

        self._config_groups: list[QtWidgets.QWidget] = []
        self._build_ui()
        self._build_actions_and_menus()
        self._connect_signals()
        self._load_settings()
        if initial:
            self._apply_initial(initial)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(250)
        self._refresh_timer.timeout.connect(self._refresh_runtime_status)
        self._refresh_timer.start()
        self._update_semihosting_controls()
        self._update_adc_controls()
        self._update_image_hint()
        self._set_running(False)
        self.statusBar().showMessage("Ready")

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        self.setWindowTitle(WINDOW_TITLE)
        self.resize(1220, 820)
        self.setAcceptDrops(True)

        central = QtWidgets.QWidget(self)
        central_layout = QtWidgets.QVBoxLayout(central)
        central_layout.setContentsMargins(8, 8, 8, 8)
        splitter = QtWidgets.QSplitter(Qt.Orientation.Horizontal, central)
        central_layout.addWidget(splitter)

        # Left: configuration.
        self.left_scroll = QtWidgets.QScrollArea(splitter)
        self.left_scroll.setWidgetResizable(True)
        self.left_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.left_scroll.setMinimumWidth(390)
        left = QtWidgets.QWidget()
        left_layout = QtWidgets.QVBoxLayout(left)
        left_layout.setContentsMargins(2, 2, 8, 2)
        left_layout.setSpacing(10)

        left_layout.addWidget(self._build_emulator_group())
        left_layout.addWidget(self._build_semihosting_group())
        left_layout.addWidget(self._build_adc_group())
        left_layout.addWidget(self._build_advanced_group())
        left_layout.addStretch(1)
        self.left_scroll.setWidget(left)
        splitter.addWidget(self.left_scroll)

        # Right: output tabs.
        self.output_tabs = QtWidgets.QTabWidget(splitter)
        self.output_tabs.addTab(self._build_uart_tab(), "UART output")
        self.output_tabs.addTab(self._build_log_tab(), "QEMU log")
        splitter.addWidget(self.output_tabs)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([440, 780])
        self.setCentralWidget(central)

        # Status bar.
        bar = self.statusBar()
        self.process_status_label = QtWidgets.QLabel("Idle")
        self.stimulus_status_label = QtWidgets.QLabel("ADC: off")
        self.elapsed_label = QtWidgets.QLabel("00:00")
        self.elapsed_label.setToolTip("Elapsed wall-clock time of the current run")
        bar.addPermanentWidget(self.process_status_label)
        bar.addPermanentWidget(self.stimulus_status_label)
        bar.addPermanentWidget(self.elapsed_label)

    def _build_emulator_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox("Emulator target", self)
        form = QtWidgets.QFormLayout(group)
        form.setFieldGrowthPolicy(
            QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )

        self.qemu_edit = QtWidgets.QLineEdit(group)
        self.qemu_edit.setPlaceholderText("Path to qemu-system-riscv32")
        self.qemu_edit.setToolTip(
            "QEMU binary. The GUI searches build-linux/, build/, build1/ "
            "in this checkout and then PATH."
        )
        qemu_browse = QtWidgets.QPushButton("Browse…", group)
        qemu_browse.setToolTip("Select the qemu-system-riscv32 executable")
        qemu_detect = QtWidgets.QPushButton("Detect", group)
        qemu_detect.setToolTip("Find an in-tree build or use TASMAN_QEMU")
        qemu_row = QtWidgets.QHBoxLayout()
        qemu_row.setContentsMargins(0, 0, 0, 0)
        qemu_row.addWidget(self.qemu_edit, 1)
        qemu_row.addWidget(qemu_browse)
        qemu_row.addWidget(qemu_detect)
        form.addRow("QEMU executable:", qemu_row)

        self.machine_combo = QtWidgets.QComboBox(group)
        self.machine_combo.setEditable(True)
        self.machine_combo.addItems([DEFAULT_MACHINE, "virt", "sifive_e"])
        self.machine_combo.setCurrentText(DEFAULT_MACHINE)
        self.machine_combo.setToolTip(
            "QEMU machine passed with -M. The Tasman target is tasman_emu."
        )
        form.addRow("Machine / target:", self.machine_combo)

        self.kernel_edit = QtWidgets.QLineEdit(group)
        self.kernel_edit.setPlaceholderText("Select a .elf image (or raw .bin)")
        self.kernel_edit.setToolTip(
            "ELF image passed with -kernel. Tasman loads ELF segments at their "
            "addresses; raw images are loaded at the flash base."
        )
        kernel_browse = QtWidgets.QPushButton("Browse…", group)
        kernel_browse.setToolTip("Select the ELF image to run")
        kernel_row = QtWidgets.QHBoxLayout()
        kernel_row.setContentsMargins(0, 0, 0, 0)
        kernel_row.addWidget(self.kernel_edit, 1)
        kernel_row.addWidget(kernel_browse)
        form.addRow("ELF image:", kernel_row)

        self.image_hint = QtWidgets.QLabel("", group)
        self.image_hint.setWordWrap(True)
        self.image_hint.setStyleSheet("color: palette(mid);")
        form.addRow("", self.image_hint)

        self.qemu_browse_button = qemu_browse
        self.qemu_detect_button = qemu_detect
        self.kernel_browse_button = kernel_browse
        self.emulator_group = group
        self._config_groups.append(group)
        return group

    def _build_semihosting_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox("Semihosting", self)
        layout = QtWidgets.QVBoxLayout(group)
        self.semihost_check = QtWidgets.QCheckBox(
            "Enable RISC-V semihosting", group
        )
        self.semihost_check.setToolTip(
            "Pass -semihosting-config enable=on,target=native. Semihosting "
            "calls can then use the host console, files and arguments."
        )
        layout.addWidget(self.semihost_check)

        self.semihost_details = QtWidgets.QWidget(group)
        details = QtWidgets.QFormLayout(self.semihost_details)
        details.setContentsMargins(18, 2, 0, 0)
        details.setFieldGrowthPolicy(
            QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )
        self.semihost_target_combo = QtWidgets.QComboBox(self.semihost_details)
        self.semihost_target_combo.addItems(["native", "gdb", "auto"])
        self.semihost_target_combo.setToolTip(
            "native: QEMU handles the call; gdb: forward to GDB; "
            "auto: choose automatically"
        )
        details.addRow("Target:", self.semihost_target_combo)

        self.semihost_args_edit = QtWidgets.QLineEdit(self.semihost_details)
        self.semihost_args_edit.setPlaceholderText(
            "Optional arguments, comma separated"
        )
        self.semihost_args_edit.setToolTip(
            "Each entry is passed as -semihosting-config arg=... "
            "Commas are not allowed inside an argument."
        )
        details.addRow("Arguments:", self.semihost_args_edit)
        layout.addWidget(self.semihost_details)
        self.semihosting_group = group
        self._config_groups.append(group)
        return group

    def _build_adc_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox("ADC stimulus", self)
        layout = QtWidgets.QVBoxLayout(group)
        form = QtWidgets.QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setFieldGrowthPolicy(
            QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )

        self.adc_mode_combo = QtWidgets.QComboBox(group)
        self.adc_mode_combo.addItem("Disabled", "off")
        self.adc_mode_combo.addItem("Built-in waveform generator", "internal")
        self.adc_mode_combo.addItem("External stimulus endpoint", "external")
        self.adc_mode_combo.setToolTip(
            "Built-in mode starts a TCP stimulus server inside the GUI. "
            "External mode passes an endpoint served by another process."
        )
        form.addRow("Mode:", self.adc_mode_combo)

        self.adc_endpoint_edit = QtWidgets.QLineEdit(group)
        self.adc_endpoint_edit.setPlaceholderText(
            "tcp:127.0.0.1:5555 or /tmp/tasman-adc.sock"
        )
        self.adc_endpoint_edit.setToolTip(
            "Endpoint given to QEMU as -global tasman-adc.stimulus=..."
        )
        form.addRow("Endpoint:", self.adc_endpoint_edit)
        layout.addLayout(form)

        self.adc_status_label = QtWidgets.QLabel("", group)
        self.adc_status_label.setWordWrap(True)
        self.adc_status_label.setStyleSheet("color: palette(mid);")
        layout.addWidget(self.adc_status_label)

        # Waveform controls, only meaningful for the built-in generator.
        self.waveform_widget = QtWidgets.QWidget(group)
        waveform_layout = QtWidgets.QVBoxLayout(self.waveform_widget)
        waveform_layout.setContentsMargins(0, 0, 0, 0)
        wave_form = QtWidgets.QFormLayout()
        wave_form.setContentsMargins(0, 0, 0, 0)
        wave_form.setFieldGrowthPolicy(
            QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )

        self.shape_combo = QtWidgets.QComboBox(self.waveform_widget)
        for shape in WAVEFORM_SHAPES:
            self.shape_combo.addItem(shape, shape)
        wave_form.addRow("Waveform:", self.shape_combo)

        self.frequency_spin = QtWidgets.QDoubleSpinBox(self.waveform_widget)
        self.frequency_spin.setRange(0.0, 10_000_000.0)
        self.frequency_spin.setDecimals(1)
        self.frequency_spin.setSingleStep(1000.0)
        self.frequency_spin.setSuffix(" Hz")
        self.frequency_spin.setValue(10_000.0)
        self.frequency_spin.setToolTip(
            "Stimulus frequency. Set 0 for the DC shape."
        )
        wave_form.addRow("Frequency:", self.frequency_spin)

        self.amplitude_spin = QtWidgets.QDoubleSpinBox(self.waveform_widget)
        self.amplitude_spin.setRange(0.0, 5_000.0)
        self.amplitude_spin.setDecimals(1)
        self.amplitude_spin.setSingleStep(50.0)
        self.amplitude_spin.setSuffix(" mV")
        self.amplitude_spin.setValue(600.0)
        self.amplitude_spin.setToolTip(
            "Peak amplitude in millivolts. QEMU's default ADC reference is "
            "1.2 V and values are clipped to 0..vref."
        )
        wave_form.addRow("Amplitude:", self.amplitude_spin)

        self.offset_spin = QtWidgets.QDoubleSpinBox(self.waveform_widget)
        self.offset_spin.setRange(-5_000.0, 5_000.0)
        self.offset_spin.setDecimals(1)
        self.offset_spin.setSingleStep(50.0)
        self.offset_spin.setSuffix(" mV")
        self.offset_spin.setValue(600.0)
        wave_form.addRow("Offset:", self.offset_spin)

        self.phase_spin = QtWidgets.QDoubleSpinBox(self.waveform_widget)
        self.phase_spin.setRange(-1.0, 1.0)
        self.phase_spin.setDecimals(3)
        self.phase_spin.setSingleStep(0.05)
        self.phase_spin.setSuffix(" cycles")
        self.phase_spin.setValue(0.0)
        wave_form.addRow("Initial phase:", self.phase_spin)

        self.noise_spin = QtWidgets.QDoubleSpinBox(self.waveform_widget)
        self.noise_spin.setRange(0.0, 5_000.0)
        self.noise_spin.setDecimals(1)
        self.noise_spin.setSingleStep(10.0)
        self.noise_spin.setSuffix(" mV")
        self.noise_spin.setValue(0.0)
        self.noise_spin.setToolTip(
            "Deterministic noise added to each sample. The same timestamp "
            "always produces the same value."
        )
        wave_form.addRow("Noise:", self.noise_spin)

        self.seed_spin = QtWidgets.QSpinBox(self.waveform_widget)
        self.seed_spin.setRange(0, 2**31 - 1)
        self.seed_spin.setValue(0)
        self.seed_spin.setToolTip("Seed for the deterministic noise")
        wave_form.addRow("Noise seed:", self.seed_spin)
        waveform_layout.addLayout(wave_form)

        self.waveform_preview = WaveformPreview(self.waveform_widget)
        waveform_layout.addWidget(self.waveform_preview)
        layout.addWidget(self.waveform_widget)

        self.adc_group = group
        self._config_groups.append(group)
        return group

    def _build_advanced_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox("Advanced", self)
        layout = QtWidgets.QFormLayout(group)
        layout.setFieldGrowthPolicy(
            QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )
        self.icount_check = QtWidgets.QCheckBox(
            "Deterministic virtual time (-icount shift=5,align=off,sleep=off)",
            group,
        )
        self.icount_check.setToolTip(
            "Makes ADC timestamps reproducible. It also changes instruction "
            "timing, so leave it off for normal firmware runs."
        )
        layout.addRow(self.icount_check)

        self.extra_args_edit = QtWidgets.QLineEdit(group)
        self.extra_args_edit.setPlaceholderText(
            "Additional QEMU arguments, e.g. -d unimp -D qemu.log"
        )
        layout.addRow("Extra arguments:", self.extra_args_edit)
        hint = QtWidgets.QLabel(
            "The GUI always passes -M, -display none, -monitor none, "
            "-serial stdio and -kernel.",
            group,
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: palette(mid);")
        layout.addRow("", hint)
        self.advanced_group = group
        self._config_groups.append(group)
        return group

    def _build_uart_tab(self) -> QtWidgets.QWidget:
        page = QtWidgets.QWidget(self)
        layout = QtWidgets.QVBoxLayout(page)
        layout.setContentsMargins(6, 6, 6, 6)

        controls = QtWidgets.QHBoxLayout()
        self.autoscroll_check = QtWidgets.QCheckBox("Autoscroll", page)
        self.autoscroll_check.setChecked(True)
        self.strip_ansi_check = QtWidgets.QCheckBox("Strip ANSI escapes", page)
        self.strip_ansi_check.setChecked(True)
        self.clear_on_start_check = QtWidgets.QCheckBox(
            "Clear on start", page
        )
        self.clear_on_start_check.setChecked(True)
        self.uart_bytes_label = QtWidgets.QLabel("0 bytes", page)
        self.uart_bytes_label.setStyleSheet("color: palette(mid);")
        clear_button = QtWidgets.QPushButton("Clear", page)
        save_button = QtWidgets.QPushButton("Save…", page)
        controls.addWidget(self.autoscroll_check)
        controls.addWidget(self.strip_ansi_check)
        controls.addWidget(self.clear_on_start_check)
        controls.addSpacing(12)
        controls.addWidget(self.uart_bytes_label)
        controls.addStretch(1)
        controls.addWidget(clear_button)
        controls.addWidget(save_button)
        layout.addLayout(controls)

        self.uart_view = QtWidgets.QPlainTextEdit(page)
        self.uart_view.setReadOnly(True)
        self.uart_view.setPlaceholderText(
            "UART output from the guest will appear here."
        )
        self.uart_view.setLineWrapMode(
            QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap
        )
        self.uart_view.document().setMaximumBlockCount(MAX_UART_BLOCKS)
        self.uart_view.setFont(
            QtGui.QFontDatabase.systemFont(
                QtGui.QFontDatabase.SystemFont.FixedFont
            )
        )
        layout.addWidget(self.uart_view, 1)
        self.uart_clear_button = clear_button
        self.uart_save_button = save_button
        return page

    def _build_log_tab(self) -> QtWidgets.QWidget:
        page = QtWidgets.QWidget(self)
        layout = QtWidgets.QVBoxLayout(page)
        layout.setContentsMargins(6, 6, 6, 6)
        controls = QtWidgets.QHBoxLayout()
        self.log_bytes_label = QtWidgets.QLabel("0 bytes", page)
        self.log_bytes_label.setStyleSheet("color: palette(mid);")
        clear_button = QtWidgets.QPushButton("Clear log", page)
        controls.addWidget(self.log_bytes_label)
        controls.addStretch(1)
        controls.addWidget(clear_button)
        layout.addLayout(controls)

        self.log_view = QtWidgets.QPlainTextEdit(page)
        self.log_view.setReadOnly(True)
        self.log_view.setPlaceholderText(
            "QEMU command line, stderr and GUI messages appear here."
        )
        self.log_view.setLineWrapMode(
            QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap
        )
        self.log_view.document().setMaximumBlockCount(MAX_LOG_BLOCKS)
        self.log_view.setFont(
            QtGui.QFontDatabase.systemFont(
                QtGui.QFontDatabase.SystemFont.FixedFont
            )
        )
        layout.addWidget(self.log_view, 1)
        self.log_clear_button = clear_button
        return page

    # ------------------------------------------------------------------
    # Actions, menus and signal wiring
    # ------------------------------------------------------------------
    def _make_action(
        self,
        text: str,
        slot,
        *,
        shortcut: str | None = None,
        icon: QtWidgets.QStyle.StandardPixmap | None = None,
        tooltip: str | None = None,
    ) -> QtGui.QAction:
        action = QtGui.QAction(text, self)
        if shortcut:
            action.setShortcut(QtGui.QKeySequence(shortcut))
        if icon is not None:
            action.setIcon(self.style().standardIcon(icon))
        if tooltip:
            action.setToolTip(tooltip)
        action.triggered.connect(slot)
        return action

    def _build_actions_and_menus(self) -> None:
        style = QtWidgets.QStyle.StandardPixmap
        self.open_action = self._make_action(
            "&Open ELF…",
            self.choose_elf,
            shortcut="Ctrl+O",
            icon=style.SP_DialogOpenButton,
        )
        self.save_uart_action = self._make_action(
            "&Save UART output…",
            self.save_uart,
            shortcut="Ctrl+S",
            icon=style.SP_DialogSaveButton,
        )
        self.clear_uart_action = self._make_action(
            "C&lear UART",
            self.clear_uart,
            shortcut="Ctrl+L",
            icon=style.SP_DialogResetButton,
        )
        self.exit_action = self._make_action(
            "E&xit", self.close, shortcut="Ctrl+Q"
        )

        self.start_action = self._make_action(
            "&Start emulation",
            self.start_emulation,
            shortcut="F5",
            icon=style.SP_MediaPlay,
            tooltip="Start qemu-system-riscv32 with the current configuration",
        )
        self.stop_action = self._make_action(
            "&Stop emulation",
            self.stop_emulation,
            shortcut="Shift+F5",
            icon=style.SP_MediaStop,
            tooltip="Terminate the running QEMU process",
        )
        self.restart_action = self._make_action(
            "&Restart emulation",
            self.restart_emulation,
            shortcut="Ctrl+Shift+F5",
            icon=style.SP_BrowserReload,
            tooltip="Stop and start QEMU again",
        )
        self.copy_command_action = self._make_action(
            "&Copy last QEMU command",
            self.copy_last_command,
            shortcut="Ctrl+Shift+C",
            tooltip="Copy the last launched command to the clipboard",
        )
        self.copy_command_action.setEnabled(False)
        self.about_action = self._make_action("&About", self.show_about)
        self.detect_action = self._make_action(
            "&Auto-detect QEMU", self.detect_qemu
        )

        menu = self.menuBar()
        file_menu = menu.addMenu("&File")
        file_menu.addAction(self.open_action)
        self.recent_menu = file_menu.addMenu("Open &Recent")
        self.recent_menu.setToolTipsVisible(True)
        file_menu.addSeparator()
        file_menu.addAction(self.save_uart_action)
        file_menu.addAction(self.clear_uart_action)
        file_menu.addSeparator()
        file_menu.addAction(self.exit_action)

        emulator_menu = menu.addMenu("&Emulator")
        emulator_menu.addAction(self.start_action)
        emulator_menu.addAction(self.stop_action)
        emulator_menu.addAction(self.restart_action)
        emulator_menu.addSeparator()
        emulator_menu.addAction(self.detect_action)
        emulator_menu.addAction(self.copy_command_action)

        help_menu = menu.addMenu("&Help")
        help_menu.addAction(self.about_action)

        toolbar = QtWidgets.QToolBar("Emulator", self)
        toolbar.setObjectName("emulatorToolbar")
        toolbar.setMovable(False)
        toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        toolbar.addAction(self.start_action)
        toolbar.addAction(self.stop_action)
        toolbar.addAction(self.restart_action)
        toolbar.addSeparator()
        toolbar.addAction(self.open_action)
        toolbar.addAction(self.save_uart_action)
        toolbar.addAction(self.clear_uart_action)
        self.addToolBar(toolbar)
        self.toolbar = toolbar

        self._rebuild_recent_menu()

    def _connect_signals(self) -> None:
        self.qemu_browse_button.clicked.connect(self.choose_qemu)
        self.qemu_detect_button.clicked.connect(self.detect_qemu)
        self.kernel_browse_button.clicked.connect(self.choose_elf)
        self.qemu_detect_button.setDefault(False)
        self.semihost_check.toggled.connect(self._update_semihosting_controls)
        self.adc_mode_combo.currentIndexChanged.connect(self._update_adc_controls)
        for widget in (
            self.shape_combo,
            self.frequency_spin,
            self.amplitude_spin,
            self.offset_spin,
            self.phase_spin,
            self.noise_spin,
            self.seed_spin,
        ):
            if isinstance(widget, QtWidgets.QComboBox):
                widget.currentIndexChanged.connect(self._refresh_waveform_preview)
            else:
                widget.valueChanged.connect(self._refresh_waveform_preview)
        self.kernel_edit.editingFinished.connect(self._update_image_hint)
        self.kernel_edit.textChanged.connect(self._update_image_hint)
        self.uart_clear_button.clicked.connect(self.clear_uart)
        self.uart_save_button.clicked.connect(self.save_uart)
        self.log_clear_button.clicked.connect(self.clear_log)
        self.uart_text.connect(self._append_uart)
        self.log_text.connect(self._append_log)
        self.process_finished.connect(self._handle_process_finished)
        self.stimulus_event.connect(self._handle_stimulus_event)

    # ------------------------------------------------------------------
    # Configuration and validation
    # ------------------------------------------------------------------
    def _waveform_from_controls(self) -> Waveform:
        shape = self.shape_combo.currentData() or "sine"
        frequency = 0.0 if shape == "dc" else self.frequency_spin.value()
        try:
            return Waveform(
                shape=shape,
                frequency_hz=frequency,
                amplitude_uv=self.amplitude_spin.value() * 1000.0,
                offset_uv=self.offset_spin.value() * 1000.0,
                phase_cycles=self.phase_spin.value(),
                noise_uv=self.noise_spin.value() * 1000.0,
                seed=self.seed_spin.value(),
            )
        except ValueError as exc:
            raise QemuError(f"Invalid ADC waveform: {exc}") from exc

    def _collect_config(
        self,
    ) -> tuple[QemuConfig, str, Waveform | None]:
        exe_text = self.qemu_edit.text().strip()
        if not exe_text:
            raise QemuError(
                "Select the qemu-system-riscv32 executable (or use Detect)."
            )
        executable = resolve_qemu_executable(exe_text)
        if executable is None:
            raise QemuError(
                f"QEMU executable not found or not executable:\n{exe_text}"
            )

        kernel = os.path.expanduser(self.kernel_edit.text().strip())
        if not kernel:
            raise QemuError("Select an ELF image to run.")
        if not Path(kernel).is_file():
            raise QemuError(f"ELF image not found:\n{kernel}")
        try:
            info = inspect_image(kernel)
        except ElfError as exc:
            raise QemuError(str(exc)) from exc
        if info is None:
            self._log(
                f"Note: {kernel} is not an ELF file; QEMU will load it as a "
                "raw image at the flash base."
            )

        machine = self.machine_combo.currentText().strip()
        if not machine:
            raise QemuError("Select a QEMU machine/target.")

        try:
            extra_args = parse_extra_args(self.extra_args_edit.text())
        except QemuError:
            raise
        sem_args = tuple(
            arg.strip()
            for arg in self.semihost_args_edit.text().split(",")
            if arg.strip()
        )
        try:
            semihosting = SemihostingConfig(
                enabled=self.semihost_check.isChecked(),
                target=self.semihost_target_combo.currentText(),
                args=sem_args,
            )
        except ValueError as exc:
            raise QemuError(str(exc)) from exc

        config = QemuConfig(
            executable=executable,
            machine=machine,
            kernel=kernel,
            semihosting=semihosting,
            extra_args=extra_args,
            deterministic_timing=self.icount_check.isChecked(),
        )

        mode = self.adc_mode_combo.currentData() or "off"
        waveform: Waveform | None = None
        if mode == "internal":
            waveform = self._waveform_from_controls()
        elif mode == "external":
            endpoint = self.adc_endpoint_edit.text().strip()
            if not endpoint or endpoint == DEFAULT_ENDPOINT_TEXT:
                raise QemuError(
                    "Enter the external ADC stimulus endpoint, e.g. "
                    "tcp:127.0.0.1:5555."
                )
            config.adc_endpoint = endpoint
        return config, mode, waveform

    # ------------------------------------------------------------------
    # Process lifecycle
    # ------------------------------------------------------------------
    @Slot()
    def start_emulation(self) -> None:
        if self._closing:
            return
        if self._process is not None:
            self._error(
                "Emulator already running",
                "Stop the current QEMU process before starting another one.",
            )
            return
        self._restart_pending = False
        if self._stimulus is not None:
            self._stop_stimulus()

        try:
            config, adc_mode, waveform = self._collect_config()
        except QemuError as exc:
            self._error("Invalid configuration", str(exc))
            return

        server: ADCStimulusServer | None = None
        if adc_mode == "internal":
            assert waveform is not None
            server = ADCStimulusServer(
                waveform, on_event=self._on_stimulus_event_thread
            )
            try:
                endpoint = server.start()
            except (StimulusError, OSError) as exc:
                server.stop()
                self._error("Cannot start ADC stimulus", str(exc))
                return
            self._stimulus = server
            config.adc_endpoint = endpoint
            self.adc_endpoint_edit.setText(endpoint)
            self._log(
                f"ADC stimulus listening on {endpoint} "
                f"({waveform.shape}, {waveform.frequency_hz / 1000.0:.3g} kHz)"
            )

        try:
            command = config.build_command()
        except QemuError as exc:
            if server is not None:
                self._stop_stimulus()
            self._error("Invalid configuration", str(exc))
            return

        self._log("")
        self._log(
            f"=== Run {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ==="
        )
        self._log(f"$ {format_command(command)}")
        if self.clear_on_start_check.isChecked():
            self.clear_uart()

        process = QemuProcess(
            command,
            on_stdout=self.uart_text.emit,
            on_stderr=self.log_text.emit,
            on_exited=self.process_finished.emit,
        )
        try:
            pid = process.start()
        except QemuError as exc:
            if server is not None:
                self._stop_stimulus()
            self._error("Cannot start QEMU", str(exc))
            self._set_running(False)
            return

        self._process = process
        self._last_command = command
        self.copy_command_action.setEnabled(True)
        self._started_at = time.monotonic()
        self._set_running(True)
        self.process_status_label.setText(f"Running (PID {pid})")
        self.statusBar().showMessage(
            f"QEMU running with {Path(config.kernel).name}", 5000
        )
        self._remember_recent(config.kernel)
        self._update_image_hint()

    @Slot()
    def stop_emulation(self) -> None:
        process = self._process
        if process is not None and process.is_running:
            if self._force_kill_timer is not None and self._force_kill_timer.isActive():
                return
            self._log("Stopping QEMU...")
            self.process_status_label.setText("Stopping…")
            self.stop_action.setEnabled(False)
            process.request_stop()
            self._force_kill_timer = QTimer(self)
            self._force_kill_timer.setSingleShot(True)
            self._force_kill_timer.setInterval(3000)
            self._force_kill_timer.timeout.connect(self._force_kill)
            self._force_kill_timer.start()
            return
        self._stop_stimulus()
        self._set_running(False)
        self.statusBar().showMessage("Stopped", 4000)

    def _force_kill(self) -> None:
        process = self._process
        if process is not None and process.is_running:
            self._log("QEMU did not exit after 3 s; killing the process.")
            process.kill()

    @Slot()
    def restart_emulation(self) -> None:
        if self._process is not None:
            self._restart_pending = True
            if self._process.is_running:
                self.stop_emulation()
            return
        self.start_emulation()

    @Slot(int)
    def _handle_process_finished(self, code: int) -> None:
        if self._force_kill_timer is not None:
            self._force_kill_timer.stop()
            self._force_kill_timer = None
        self._process = None
        self._started_at = None
        self._stop_stimulus()
        if self._closing:
            return
        self._set_running(False)
        self.elapsed_label.setText("00:00")
        if code == 0:
            self.process_status_label.setText("Exited normally")
            self._log("QEMU exited normally.")
            self.statusBar().showMessage("QEMU exited normally", 5000)
        else:
            self.process_status_label.setText(f"Exited with code {code}")
            self._log(f"QEMU exited with code {code}.")
            self.statusBar().showMessage(
                f"QEMU exited with code {code}", 8000
            )
        if self._restart_pending:
            self._restart_pending = False
            QTimer.singleShot(250, self.start_emulation)

    def _set_running(self, running: bool) -> None:
        self.start_action.setEnabled(not running)
        self.stop_action.setEnabled(running)
        self.restart_action.setEnabled(True)
        self.open_action.setEnabled(not running)
        self.recent_menu.setEnabled(not running)
        self.detect_action.setEnabled(not running)
        for group in self._config_groups:
            group.setEnabled(not running)
        if not running:
            self._update_semihosting_controls()
            self._update_adc_controls()
        if not running and self._process is None:
            if self.process_status_label.text().startswith("Stopping"):
                self.process_status_label.setText("Idle")

    def _stop_stimulus(self) -> None:
        server = self._stimulus
        self._stimulus = None
        if server is not None:
            server.stop()
            self._log("ADC stimulus server stopped.")
        if (
            not self._closing
            and (self.adc_mode_combo.currentData() or "off") == "internal"
        ):
            self.adc_endpoint_edit.setText(DEFAULT_ENDPOINT_TEXT)
        self._refresh_runtime_status()

    # ------------------------------------------------------------------
    # Stimulus / output
    # ------------------------------------------------------------------
    def _on_stimulus_event_thread(self, event: str, payload: dict) -> None:
        self.stimulus_event.emit(event, payload)

    @Slot(str, object)
    def _handle_stimulus_event(self, event: str, payload: object) -> None:
        if self._closing:
            return
        data = payload if isinstance(payload, dict) else {}
        if event == "listening":
            self._log(f"ADC stimulus listening on {data.get('endpoint', '')}")
        elif event == "connected":
            self._log(f"ADC stimulus client connected: {data.get('peer', '')}")
        elif event == "disconnected":
            self._log("ADC stimulus client disconnected.")
        elif event == "warning":
            self._log(f"ADC stimulus warning: {data.get('message', '')}")
        elif event == "error":
            message = data.get("message", "unknown error")
            self._log(f"ADC stimulus error: {message}")
            self.statusBar().showMessage(
                f"ADC stimulus error: {message}", 8000
            )
        self._refresh_runtime_status()

    def _normalize_stream_text(self, text: str) -> str:
        if self.strip_ansi_check.isChecked():
            text = ANSI_ESCAPE.sub("", text)
        return text.replace("\r\n", "\n").replace("\r", "\n")

    @Slot(str)
    def _append_uart(self, text: str) -> None:
        if self._closing:
            return
        text = self._normalize_stream_text(text)
        if not text:
            return
        self._append_to_view(
            self.uart_view, text, autoscroll=self.autoscroll_check.isChecked()
        )
        self._uart_bytes += len(text.encode("utf-8", "replace"))
        self.uart_bytes_label.setText(f"{self._uart_bytes:,} bytes")

    @Slot(str)
    def _append_log(self, text: str) -> None:
        if self._closing:
            return
        if not text:
            return
        self._append_to_view(self.log_view, text, autoscroll=True)
        self._log_bytes += len(text.encode("utf-8", "replace"))
        self.log_bytes_label.setText(f"{self._log_bytes:,} bytes")

    def _log(self, message: str) -> None:
        if not message.endswith("\n"):
            message += "\n"
        self._append_log(message)

    @staticmethod
    def _append_to_view(
        view: QtWidgets.QPlainTextEdit, text: str, *, autoscroll: bool
    ) -> None:
        bar = view.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 4
        cursor = view.textCursor()
        cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
        view.setTextCursor(cursor)
        view.insertPlainText(text)
        if autoscroll or at_bottom:
            bar.setValue(bar.maximum())

    def _refresh_runtime_status(self) -> None:
        if self._started_at is not None and self._process is not None:
            elapsed = max(0.0, time.monotonic() - self._started_at)
            minutes, seconds = divmod(int(elapsed), 60)
            hours, minutes = divmod(minutes, 60)
            if hours:
                self.elapsed_label.setText(
                    f"{hours:d}:{minutes:02d}:{seconds:02d}"
                )
            else:
                self.elapsed_label.setText(f"{minutes:02d}:{seconds:02d}")
        server = self._stimulus
        if server is not None:
            stats: StimulusStats = server.stats
            state = "connected" if stats.connected else "listening"
            if not stats.running:
                state = "stopped"
            text = (
                f"ADC: {state} | {stats.batches:,} batches / "
                f"{stats.samples:,} samples"
            )
            if stats.last_values_uv:
                text += f" | last {stats.last_values_uv[-1] / 1000.0:.1f} mV"
            if stats.last_error:
                text += f" | error: {stats.last_error}"
            self.stimulus_status_label.setText(self._elide(text, 110))
            self.stimulus_status_label.setToolTip(text + f"\n{server.endpoint}")
        else:
            mode = self.adc_mode_combo.currentData() or "off"
            if mode == "external":
                self.stimulus_status_label.setText("ADC: external endpoint")
            elif mode == "internal":
                self.stimulus_status_label.setText("ADC: internal (idle)")
            else:
                self.stimulus_status_label.setText("ADC: off")

    @staticmethod
    def _elide(text: str, limit: int) -> str:
        return text if len(text) <= limit else text[: limit - 1] + "…"

    @Slot()
    def clear_uart(self) -> None:
        self.uart_view.clear()
        self._uart_bytes = 0
        self.uart_bytes_label.setText("0 bytes")

    @Slot()
    def clear_log(self) -> None:
        self.log_view.clear()
        self._log_bytes = 0
        self.log_bytes_label.setText("0 bytes")

    @Slot()
    def save_uart(self) -> None:
        default = (
            f"tasman-uart-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
        )
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "Save UART output",
            default,
            "Log files (*.log *.txt);;All files (*)",
        )
        if not path:
            return
        try:
            Path(path).write_text(
                self.uart_view.toPlainText(), encoding="utf-8", errors="replace"
            )
        except OSError as exc:
            self._error("Cannot save UART output", str(exc))
            return
        self.statusBar().showMessage(f"Saved UART output to {path}", 5000)

    @Slot()
    def copy_last_command(self) -> None:
        if not self._last_command:
            return
        QtWidgets.QApplication.clipboard().setText(
            format_command(self._last_command)
        )
        self.statusBar().showMessage("QEMU command copied", 3000)

    # ------------------------------------------------------------------
    # File selection
    # ------------------------------------------------------------------
    @Slot()
    def choose_qemu(self) -> None:
        start = self.qemu_edit.text().strip() or os.getcwd()
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Select qemu-system-riscv32",
            start,
            "QEMU (qemu-system-riscv32 qemu-system-riscv32.exe);;All files (*)",
        )
        if path:
            self.qemu_edit.setText(path)

    @Slot()
    def detect_qemu(self) -> None:
        found = find_default_qemu()
        if found:
            self.qemu_edit.setText(found)
            self._log(f"Detected QEMU: {found}")
        else:
            self._error(
                "QEMU not found",
                "Could not find qemu-system-riscv32. Build the riscv32-softmmu "
                "target or set TASMAN_QEMU to the executable.",
            )

    @Slot()
    def choose_elf(self) -> None:
        start_dir = ""
        current = self.kernel_edit.text().strip()
        if current:
            start_dir = str(Path(current).expanduser().parent)
        else:
            repo_root = Path(__file__).resolve().parents[3]
            sdk = (repo_root.parent / "sdk").resolve()
            if sdk.is_dir():
                start_dir = str(sdk)
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Select ELF image",
            start_dir,
            "ELF images (*.elf *.elf32);;Raw images (*.bin);;All files (*)",
        )
        if path:
            self.kernel_edit.setText(path)
            self._update_image_hint()

    def _open_recent(self, path: str) -> None:
        if Path(path).is_file():
            self.kernel_edit.setText(path)
            self._update_image_hint()
        else:
            self._error("File not found", f"Recent ELF no longer exists:\n{path}")
            self._recent_files = [p for p in self._recent_files if p != path]
            self._rebuild_recent_menu()

    def _remember_recent(self, path: str) -> None:
        resolved = str(Path(path).expanduser().resolve())
        self._recent_files = [
            p for p in self._recent_files if p != resolved
        ]
        self._recent_files.insert(0, resolved)
        del self._recent_files[MAX_RECENT_FILES:]
        self._rebuild_recent_menu()

    def _rebuild_recent_menu(self) -> None:
        self.recent_menu.clear()
        if not self._recent_files:
            placeholder = self.recent_menu.addAction("No recent files")
            placeholder.setEnabled(False)
            return
        for path in self._recent_files:
            action = self.recent_menu.addAction(Path(path).name)
            action.setToolTip(path)
            action.triggered.connect(
                lambda _checked=False, p=path: self._open_recent(p)
            )
        self.recent_menu.addSeparator()
        clear = self.recent_menu.addAction("Clear recent files")
        clear.triggered.connect(self._clear_recent)

    def _clear_recent(self) -> None:
        self._recent_files = []
        self._rebuild_recent_menu()

    @Slot()
    def _update_image_hint(self, *_args: object) -> None:
        path = os.path.expanduser(self.kernel_edit.text().strip())
        title = WINDOW_TITLE
        if not path:
            self.image_hint.setText("")
            self.kernel_edit.setToolTip("")
            self.setWindowTitle(title)
            return
        self.setWindowTitle(f"{title} — {Path(path).name}")
        if not Path(path).is_file():
            self.image_hint.setText("Image not found")
            self.kernel_edit.setToolTip("Image not found")
            return
        try:
            info: ElfInfo | None = inspect_image(path)
        except ElfError as exc:
            self.image_hint.setText(str(exc))
            self.kernel_edit.setToolTip(str(exc))
            return
        if info is None:
            self.image_hint.setText(
                "Not an ELF file; QEMU will load it as a raw flash image."
            )
            self.kernel_edit.setToolTip(self.image_hint.text())
        else:
            self.image_hint.setText(info.describe())
            self.kernel_edit.setToolTip(info.describe())

    # ------------------------------------------------------------------
    # Drag and drop, close, settings
    # ------------------------------------------------------------------
    def dragEnterEvent(self, event: QtGui.QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QtGui.QDropEvent) -> None:  # noqa: N802
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if path and Path(path).is_file():
                self.kernel_edit.setText(path)
                self._update_image_hint()
                event.acceptProposedAction()
                return

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:  # noqa: N802
        self._closing = True
        self._save_settings()
        self._refresh_timer.stop()
        process = self._process
        if process is not None and process.is_running:
            process.stop(timeout=4.0)
        self._stop_stimulus()
        event.accept()

    def _setting_str(self, key: str, default: str) -> str:
        value = self._settings.value(key, default)
        if value is None:
            return default
        return str(value)

    def _setting_bool(self, key: str, default: bool) -> bool:
        value = self._settings.value(key, default)
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        return str(value).strip().lower() in ("1", "true", "yes", "on")

    def _setting_float(self, key: str, default: float) -> float:
        value = self._settings.value(key, default)
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def _setting_int(self, key: str, default: int) -> int:
        value = self._settings.value(key, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _load_settings(self) -> None:
        geometry = self._settings.value("ui/geometry")
        if geometry is not None:
            try:
                self.restoreGeometry(geometry)
            except (TypeError, ValueError):
                pass

        default_qemu = find_default_qemu() or ""
        self.qemu_edit.setText(self._setting_str("qemu/executable", default_qemu))
        self.machine_combo.setCurrentText(
            self._setting_str("qemu/machine", DEFAULT_MACHINE)
        )
        self.kernel_edit.setText(self._setting_str("qemu/kernel", ""))
        self.semihost_check.setChecked(
            self._setting_bool("qemu/semihosting", False)
        )
        target = self._setting_str("qemu/semihosting_target", "native")
        index = self.semihost_target_combo.findText(target)
        if index >= 0:
            self.semihost_target_combo.setCurrentIndex(index)
        self.semihost_args_edit.setText(
            self._setting_str("qemu/semihosting_args", "")
        )
        self.extra_args_edit.setText(self._setting_str("qemu/extra_args", ""))
        self.icount_check.setChecked(
            self._setting_bool("qemu/deterministic_timing", False)
        )
        self.autoscroll_check.setChecked(
            self._setting_bool("ui/autoscroll", True)
        )
        self.strip_ansi_check.setChecked(
            self._setting_bool("ui/strip_ansi", True)
        )
        self.clear_on_start_check.setChecked(
            self._setting_bool("ui/clear_uart_on_start", True)
        )

        mode = self._setting_str("adc/mode", "off")
        mode_index = self.adc_mode_combo.findData(mode)
        self.adc_mode_combo.setCurrentIndex(max(0, mode_index))
        endpoint = self._setting_str("adc/endpoint", "")
        if endpoint == DEFAULT_ENDPOINT_TEXT:
            endpoint = ""
        self.adc_endpoint_edit.setText(endpoint)
        shape = self._setting_str("adc/shape", "sine")
        shape_index = self.shape_combo.findData(shape)
        self.shape_combo.setCurrentIndex(max(0, shape_index))
        self.frequency_spin.setValue(
            self._setting_float("adc/frequency_hz", 10_000.0)
        )
        self.amplitude_spin.setValue(
            self._setting_float("adc/amplitude_mv", 600.0)
        )
        self.offset_spin.setValue(
            self._setting_float("adc/offset_mv", 600.0)
        )
        self.phase_spin.setValue(self._setting_float("adc/phase_cycles", 0.0))
        self.noise_spin.setValue(self._setting_float("adc/noise_mv", 0.0))
        self.seed_spin.setValue(self._setting_int("adc/seed", 0))

        recent = self._settings.value("recent/files", [])
        if isinstance(recent, str):
            recent = [recent]
        self._recent_files = [
            str(item) for item in (recent or []) if str(item).strip()
        ][:MAX_RECENT_FILES]
        self._rebuild_recent_menu()

    def _save_settings(self) -> None:
        self._settings.setValue("qemu/executable", self.qemu_edit.text().strip())
        self._settings.setValue(
            "qemu/machine", self.machine_combo.currentText().strip()
        )
        self._settings.setValue("qemu/kernel", self.kernel_edit.text().strip())
        self._settings.setValue(
            "qemu/semihosting", self.semihost_check.isChecked()
        )
        self._settings.setValue(
            "qemu/semihosting_target",
            self.semihost_target_combo.currentText(),
        )
        self._settings.setValue(
            "qemu/semihosting_args", self.semihost_args_edit.text()
        )
        self._settings.setValue("qemu/extra_args", self.extra_args_edit.text())
        self._settings.setValue(
            "qemu/deterministic_timing", self.icount_check.isChecked()
        )
        self._settings.setValue(
            "ui/autoscroll", self.autoscroll_check.isChecked()
        )
        self._settings.setValue(
            "ui/strip_ansi", self.strip_ansi_check.isChecked()
        )
        self._settings.setValue(
            "ui/clear_uart_on_start", self.clear_on_start_check.isChecked()
        )
        self._settings.setValue(
            "adc/mode", self.adc_mode_combo.currentData() or "off"
        )
        self._settings.setValue("adc/endpoint", self.adc_endpoint_edit.text())
        self._settings.setValue(
            "adc/shape", self.shape_combo.currentData() or "sine"
        )
        self._settings.setValue(
            "adc/frequency_hz", self.frequency_spin.value()
        )
        self._settings.setValue(
            "adc/amplitude_mv", self.amplitude_spin.value()
        )
        self._settings.setValue("adc/offset_mv", self.offset_spin.value())
        self._settings.setValue("adc/phase_cycles", self.phase_spin.value())
        self._settings.setValue("adc/noise_mv", self.noise_spin.value())
        self._settings.setValue("adc/seed", self.seed_spin.value())
        self._settings.setValue("recent/files", self._recent_files)
        self._settings.setValue("ui/geometry", self.saveGeometry())
        self._settings.sync()

    # ------------------------------------------------------------------
    # Misc UI helpers
    # ------------------------------------------------------------------
    def _apply_initial(self, initial: dict[str, Any]) -> None:
        if initial.get("qemu"):
            self.qemu_edit.setText(str(initial["qemu"]))
        if initial.get("machine"):
            self.machine_combo.setCurrentText(str(initial["machine"]))
        if initial.get("kernel"):
            self.kernel_edit.setText(str(initial["kernel"]))
        if initial.get("adc_mode"):
            index = self.adc_mode_combo.findData(str(initial["adc_mode"]))
            if index >= 0:
                self.adc_mode_combo.setCurrentIndex(index)
        if initial.get("adc_endpoint"):
            self.adc_endpoint_edit.setText(str(initial["adc_endpoint"]))
        if initial.get("semihosting") is not None:
            self.semihost_check.setChecked(bool(initial["semihosting"]))
        if initial.get("extra_args"):
            self.extra_args_edit.setText(str(initial["extra_args"]))
        if initial.get("deterministic_timing") is not None:
            self.icount_check.setChecked(
                bool(initial["deterministic_timing"])
            )

    def _update_semihosting_controls(self) -> None:
        enabled = self.semihost_check.isChecked()
        self.semihost_details.setEnabled(enabled)
        self.semihost_target_combo.setEnabled(enabled)
        self.semihost_args_edit.setEnabled(enabled)

    def _update_adc_controls(self) -> None:
        mode = self.adc_mode_combo.currentData() or "off"
        internal = mode == "internal"
        external = mode == "external"
        self.waveform_widget.setEnabled(internal)
        self.adc_endpoint_edit.setReadOnly(not external)
        if mode == "off":
            self.adc_endpoint_edit.setText("")
            self.adc_status_label.setText("ADC stimulus is disabled.")
        elif internal:
            if self._stimulus is None:
                self.adc_endpoint_edit.setText(DEFAULT_ENDPOINT_TEXT)
            else:
                self.adc_endpoint_edit.setText(
                    self._stimulus.endpoint or DEFAULT_ENDPOINT_TEXT
                )
            self.adc_status_label.setText(
                "A stimulus server is started before QEMU and stops with it. "
                "QEMU connects when the guest starts ADC sampling."
            )
        else:
            if self.adc_endpoint_edit.text() == DEFAULT_ENDPOINT_TEXT:
                self.adc_endpoint_edit.clear()
            self.adc_status_label.setText(
                "QEMU connects to this endpoint. Start the external stimulus "
                "process before starting the emulator."
            )
        self._refresh_waveform_preview()
        self._refresh_runtime_status()

    @Slot()
    def _refresh_waveform_preview(self) -> None:
        try:
            waveform = self._waveform_from_controls()
        except QemuError:
            return
        self.waveform_preview.set_waveform(waveform)

    def _error(self, title: str, message: str) -> None:
        QtWidgets.QMessageBox.critical(self, title, message)

    def show_about(self) -> None:
        QtWidgets.QMessageBox.about(
            self,
            "About Tasman Emulator GUI",
            (
                f"<h3>Tasman Emulator GUI {__version__}</h3>"
                "<p>Qt frontend for the Tasman <tt>tasman_emu</tt> "
                "QEMU machine.</p>"
                f"<p>Qt binding: {QT_API} (Qt {QT_VERSION})</p>"
                "<p>UART is read from QEMU stdio. The built-in ADC stimulus "
                "server implements the version 1 TADC/TADR protocol.</p>"
            ),
        )
