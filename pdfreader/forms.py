"""Edit existing AcroForm values without replacing their export values or flags."""
import pymupdf as fitz
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialogButtonBox, QFormLayout,
    QLabel, QLineEdit, QPlainTextEdit, QScrollArea, QVBoxLayout, QWidget)

from .dialogs import DisposableDialog


class FormDialog(DisposableDialog):
    def __init__(self, widgets, parent=None):
        super().__init__(parent)
        self.setWindowTitle("填写当前页表单")
        self.resize(500, 470)
        self.fields = {}
        self.initial = {}
        self.limits = {}
        layout = QVBoxLayout(self)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget()
        form = QFormLayout(body)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        unsupported = 0
        for widget in widgets:
            kind, flags = widget.field_type, widget.field_flags
            if (flags & fitz.PDF_FIELD_IS_READ_ONLY
                    or kind not in (fitz.PDF_WIDGET_TYPE_TEXT, fitz.PDF_WIDGET_TYPE_CHECKBOX,
                                    fitz.PDF_WIDGET_TYPE_COMBOBOX, fitz.PDF_WIDGET_TYPE_LISTBOX)
                    or flags & fitz.PDF_CH_FIELD_IS_MULTI_SELECT):
                unsupported += 1
                continue
            value = widget.field_value
            if kind == fitz.PDF_WIDGET_TYPE_CHECKBOX:
                control = QCheckBox()
                control.setProperty("onValue", widget.on_state())
                control.setChecked(value not in ("Off", "", None))
            elif kind in (fitz.PDF_WIDGET_TYPE_COMBOBOX, fitz.PDF_WIDGET_TYPE_LISTBOX):
                control = QComboBox()
                control.setEditable(bool(flags & fitz.PDF_CH_FIELD_IS_EDIT))
                for option in widget.choice_values or []:
                    export, label = option if isinstance(option, (list, tuple)) and len(option) == 2 else (option, option)
                    control.addItem(str(label), str(export))
                value = str(value or "")
                index = control.findData(value)
                # Empty/unlisted values must not silently become the first option.
                if index < 0:
                    control.addItem(value, value)
                    index = control.count() - 1
                control.setCurrentIndex(index)
            elif flags & fitz.PDF_TX_FIELD_IS_MULTILINE and not flags & fitz.PDF_TX_FIELD_IS_PASSWORD:
                control = QPlainTextEdit(str(value or ""))
                control.setMinimumHeight(90)
                control.setMaximumHeight(150)
            else:
                control = QLineEdit(str(value or ""))
                if flags & fitz.PDF_TX_FIELD_IS_PASSWORD:
                    control.setEchoMode(QLineEdit.EchoMode.Password)
            name = widget.field_label or widget.field_name or "未命名字段"
            label = QLabel(name)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            control.setAccessibleName(name)
            form.addRow(label, control)
            self.fields[widget.xref] = control
            self.initial[widget.xref] = self.value(control)
            if kind == fitz.PDF_WIDGET_TYPE_TEXT and widget.text_maxlen:
                self.limits[widget.xref] = widget.text_maxlen
        if unsupported:
            note = QLabel("只读字段、证书签名、单选按钮及多选列表保持原样。")
            note.setWordWrap(True)
            note.setObjectName("muted")
            form.addRow(note)
        if not self.fields:
            form.addRow(QLabel("当前页没有支持填写的可编辑字段。"))
        self.scroll.setWidget(body)
        layout.addWidget(self.scroll, 1)
        self.error = QLabel()
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.setWordWrap(True)
        layout.addWidget(self.error)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText("应用")
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(bool(self.fields))
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    @staticmethod
    def value(control):
        if isinstance(control, QCheckBox):
            return control.property("onValue") if control.isChecked() else "Off"
        if isinstance(control, QComboBox):
            if control.isEditable() and control.currentText() != control.itemText(control.currentIndex()):
                return control.currentText()
            return control.currentData()
        if isinstance(control, QPlainTextEdit):
            return control.toPlainText()
        return control.text()

    def values(self):
        return {xref: self.value(control) for xref, control in self.fields.items()
                if self.value(control) != self.initial[xref]}

    def accept(self):
        for xref, value in self.values().items():
            if xref in self.limits and len(value) > self.limits[xref]:
                control = self.fields[xref]
                self.error.setText(f"“{control.accessibleName()}”最多 {self.limits[xref]} 个字符，当前内容已保留。")
                self.scroll.ensureWidgetVisible(control)
                control.setFocus()
                return
        super().accept()
