import pytest
import pymupdf as fitz

from pdfreader.engine import PdfError


def partial_edit(document):
    with document.change("partial edit", annotation=True, annotation_pages=(0,)):
        document.doc[0].add_text_annot((80, 170), "partial")
        raise ValueError("edit failed")


def test_failed_rollback_keeps_retryable_undo_and_marks_unsaved(document, monkeypatch):
    document.add_comment(1, (50, 150), "abandoned branch")
    assert document.undo() and not document.dirty
    old_redo = document.redo_stack[-1]
    saved, revision = document.saved_state, document.revision

    def fail_read(data):
        raise OSError("snapshot unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(document, "_load", fail_read)
        with pytest.raises(PdfError, match="未保存") as error:
            partial_edit(document)
    assert "edit failed" in str(error.value) and "snapshot unavailable" in str(error.value)
    assert document.dirty and document.saved_state == saved
    assert document.revision == revision + 1 and document.changed_annotation_pages is None
    assert old_redo.file.closed and not document.redo_stack
    assert [a["text"] for a in document.annotations()] == ["partial"]
    retained = document.undo_stack[-1]
    assert not retained.file.closed and retained.annotation_pages is None
    assert document.undo() and not document.dirty
    assert not document.annotations() and retained.file.closed


def test_successful_rollback_preserves_redo_and_saved_state(document):
    document.add_comment(1, (50, 150), "kept")
    assert document.undo()
    with pytest.raises(ValueError, match="edit failed"):
        partial_edit(document)
    assert not document.dirty and not document.undo_stack and not document.annotations()
    assert document.redo()
    assert [a["text"] for a in document.annotations()] == ["kept"]


def test_initial_annotation_reuses_original_but_later_snapshot_keeps_saved_edits(document, monkeypatch):
    source = document.doc.stream

    def reject_serialization(*args, **kwargs):
        raise AssertionError("untouched source was serialized again")

    with monkeypatch.context() as patch:
        patch.setattr(fitz.Document, "save", reject_serialization)
        document.add_comment(0, (50, 150), "first")
    assert document.undo_stack[-1].file.read() == source
    document.save()
    document.add_comment(0, (50, 200), "second")
    assert document.undo() and not document.dirty
    assert [a["text"] for a in document.annotations()] == ["first"]
    assert document.undo() and document.dirty and not document.annotations()
    assert document.redo()
    assert [a["text"] for a in document.annotations()] == ["first"]
