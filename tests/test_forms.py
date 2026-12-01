import pytest
import pymupdf as fitz
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLineEdit, QPlainTextEdit

from pdfreader.engine import PdfDocument, PdfError
from pdfreader.forms import FormDialog


def form_pdf(path, permissions=None):
    with fitz.open() as doc:
        page = doc.new_page()
        for index, (name, kind, value, flags) in enumerate([
                ('Color', fitz.PDF_WIDGET_TYPE_COMBOBOX, 'blue', 0),
                ('Notes', fitz.PDF_WIDGET_TYPE_TEXT, 'First\nSecond', fitz.PDF_TX_FIELD_IS_MULTILINE),
                ('Fixed', fitz.PDF_WIDGET_TYPE_TEXT, 'Keep', fitz.PDF_FIELD_IS_READ_ONLY),
                ('Secret', fitz.PDF_WIDGET_TYPE_TEXT, 'hidden', fitz.PDF_TX_FIELD_IS_PASSWORD)]):
            widget = fitz.Widget()
            widget.field_name, widget.field_type = name, kind
            widget.field_value, widget.field_flags = value, flags
            widget.rect = fitz.Rect(40, 40 + index * 80, 300, 95 + index * 80)
            if name == 'Color':
                widget.choice_values = [('red', 'Rose'), ('blue', 'Sky')]
            if name == 'Notes':
                widget.text_maxlen = 40
            page.add_widget(widget)
        options = {} if permissions is None else dict(encryption=fitz.PDF_ENCRYPT_AES_256,
                      owner_pw='test-owner', user_pw='test-reader', permissions=permissions)
        doc.save(path, **options)


def field_values(doc):
    return {widget.field_name: widget.field_value for widget in doc[0].widgets()}


@pytest.mark.parametrize('permission', [fitz.PDF_PERM_FORM, fitz.PDF_PERM_ANNOTATE])
def test_form_only_permissions_export_values_multiline_and_undo(qapp, tmp_path, permission):
    source = tmp_path / 'form.pdf'
    form_pdf(source, permission)
    document = PdfDocument()
    document.open(source, 'test-reader')
    try:
        with pytest.raises(PdfError):
            document.rotate(0)
        page = document.doc[0]
        dialog = FormDialog(list(page.widgets()))
        controls = {control.accessibleName(): control for control in dialog.fields.values()}
        combo = controls['Color']
        assert [combo.itemText(i) for i in range(combo.count())] == ['Rose', 'Sky']
        assert combo.currentText() == 'Sky'
        assert isinstance(controls['Notes'], QPlainTextEdit)
        assert controls['Notes'].toPlainText() == 'First\nSecond'
        assert controls['Secret'].echoMode() == QLineEdit.EchoMode.Password
        assert 'Fixed' not in controls and not dialog.values()
        before = document.state
        document.update_widgets(0, dialog.values())
        assert document.state == before and not document.dirty
        combo.setCurrentIndex(0)
        controls['Notes'].setPlainText('Two\nlines')
        document.update_widgets(0, dialog.values())
        dialog.reject()
        assert field_values(document.doc)['Color'] == 'red'
        assert field_values(document.doc)['Notes'] == 'Two\nlines'
        assert len(document.undo_stack) == 1
        document.undo()
        assert field_values(document.doc)['Color'] == 'blue'
        document.redo()
        target = tmp_path / 'filled.pdf'
        document.save(target)
        with fitz.open(target) as reopened:
            assert reopened.needs_pass and reopened.authenticate('test-reader')
            assert field_values(reopened) == {'Color': 'red', 'Notes': 'Two\nlines',
                                             'Fixed': 'Keep', 'Secret': 'hidden'}
    finally:
        document.close()


def test_read_only_and_no_form_permission_preserve_values(qapp, tmp_path):
    path = tmp_path / 'locked.pdf'
    form_pdf(path, fitz.PDF_PERM_PRINT)
    document = PdfDocument()
    document.open(path, 'test-reader')
    try:
        xref = next(document.doc[0].widgets()).xref
        with pytest.raises(PdfError):
            document.update_widget(0, xref, 'red')
        assert not document.dirty and field_values(document.doc)['Color'] == 'blue'
    finally:
        document.close()
    form_pdf(path)
    document.open(path)
    try:
        page = document.doc[0]
        readonly = next(w for w in page.widgets() if w.field_name == 'Fixed')
        with pytest.raises(PdfError):
            document.update_widget(0, readonly.xref, 'Changed')
        assert not document.dirty and field_values(document.doc)['Fixed'] == 'Keep'
    finally:
        document.close()


def test_many_fields_scroll_and_invalid_draft_stays_open(qapp, tmp_path):
    path = tmp_path / 'large-form.pdf'
    form_pdf(path)
    with fitz.open(path) as doc:
        page = doc[0]
        for index in range(30):
            field = fitz.Widget()
            field.field_name = f'Field {index}'
            field.field_type = fitz.PDF_WIDGET_TYPE_TEXT
            field.rect = fitz.Rect(40, 400, 300, 425)
            page.add_widget(field)
        dialog = FormDialog(list(page.widgets()))
        dialog.show()
        qapp.processEvents()
        assert dialog.scroll.verticalScrollBar().maximum() > 0
        button = dialog.buttons.button(QDialogButtonBox.StandardButton.Save)
        assert dialog.rect().contains(button.mapTo(dialog, button.rect().bottomRight()))
        notes = next(c for c in dialog.fields.values() if c.accessibleName() == 'Notes')
        notes.setPlainText('x' * 41)
        dialog.accept()
        assert dialog.isVisible() and notes.toPlainText() == 'x' * 41
        assert '40' in dialog.error.text()
        notes.setPlainText('Fine\nnow')
        dialog.accept()
        assert dialog.result() == QDialog.DialogCode.Accepted
