from pathlib import Path
import json
import os

import pymupdf as fitz
import pytest

from pdfreader import ocr
from pdfreader.app import MainWindow
from pdfreader.engine import PdfDocument


@pytest.fixture
def reader(qapp):
    window = MainWindow()
    errors = []
    window.error = errors.append
    yield window
    for session in window.sessions:
        session.document.saved_state = session.document.state
    window.close()
    assert not errors


def test_automatic_probe_yields_pauses_and_cancels_on_edits(reader, tmp_path, qt_wait):
    path = tmp_path / "long.pdf"
    with fitz.open() as doc:
        for _ in range(100):
            doc.new_page()
        doc.save(path)
    reader.open_file(path)
    reader.start_ocr(automatic=True)
    prep = reader.ocr_preparation
    assert prep.checked == 0
    reader.view.zoom_settle.start()
    reader.prepare_ocr()
    assert prep.checked == 0
    qt_wait(lambda: prep.checked > 0)
    assert prep.checked < prep.total
    checked = prep.checked
    reader.view.verticalScrollBar().setValue(200)
    reader.prepare_ocr()
    assert prep.checked == checked
    reader.mutate(lambda: reader.document.add_comment(0, (90, 100), "edit"))
    assert reader.ocr_preparation is None and reader.auto_ocr_timer.isActive()
    reader.cancel_ocr()
    assert not reader.auto_ocr_timer.isActive() and not reader.ocr_prepare_timer.isActive()
    assert reader.active_session.ocr_checked_state is None


def test_negative_probe_cached_per_tab_but_manual_and_edits_still_rescan(reader, pdf_path, tmp_path, qt_wait):
    reader.open_file(pdf_path)
    first = reader.active_session
    reader.start_ocr(automatic=True)
    qt_wait(lambda: first.ocr_checked_state is not None)
    second = tmp_path / "second.pdf"
    second.write_bytes(pdf_path.read_bytes())
    reader.open_file(second)
    assert reader.active_session.ocr_checked_state is None
    reader.activate_session(first)
    reader.start_ocr(automatic=True)
    assert reader.ocr_preparation is None
    reader.start_ocr()
    assert reader.ocr_preparation is not None
    qt_wait(lambda: reader.ocr_preparation is None)
    reader.mutate(lambda: reader.document.add_comment(0, (100, 200), "test"))
    reader.start_ocr(automatic=True)
    assert reader.ocr_preparation is not None


def test_snapshot_uses_original_stream_in_small_chunks_and_cleans_up(reader, tmp_path, qt_wait):
    path = tmp_path / "scanned.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.embfile_add("large", os.urandom(4 * 1024 * 1024))
        doc.save(path)
    reader.open_file(path)
    qt_wait(lambda: not reader.view.resize_timer.isActive())
    reader.start_ocr(pages=[0])
    prep = reader.ocr_preparation
    reader.ocr_prepare_timer.stop()
    reader.prepare_ocr()
    reader.prepare_ocr()
    assert 0 < prep.copied < len(reader.document.doc.stream)
    assert prep.stream is not None
    reader.cancel_ocr()
    assert prep.stream is None and not prep.source.parent.exists()


def test_ocr_raster_scale_handles_oversized_sheets_and_panorama():
    for rect in (fitz.Rect(0, 0, 9600, 14400), fitz.Rect(0, 0, 90000, 180)):
        scale = ocr.raster_scale(rect)
        assert scale < 1 and rect.width * rect.height * scale ** 2 <= 18_000_001
        assert max(rect.width, rect.height) * scale <= 16000


def test_large_manifest_and_stream_snapshot_use_open_revision(document, tmp_path, monkeypatch):
    prep = ocr.OcrPreparation(document, 0, None, "eng", True)
    prep.candidates = list(range(10000))
    original = document.doc.stream
    document.path.write_bytes(b"replaced on disk")
    prep.begin_snapshot(document.doc, tmp_path)
    assert prep.copy_chunk(document.doc)
    assert prep.source.read_bytes() == original
    seen = []
    monkeypatch.setattr(ocr, "recognize", lambda src, dest, pages, lang: seen.extend(pages))
    args = [str(prep.source), str(tmp_path / "layers"), "@pages.json", prep.language]
    assert len(json.dumps(prep.candidates)) > 32767
    assert ocr.main(args) == 0 and seen == prep.candidates


@pytest.mark.parametrize("encrypted", [False, True])
def test_worker_reads_only_candidate_pages_from_modified_or_encrypted_document(reader, tmp_path, qt_wait, encrypted):
    source = Path(__file__).resolve().parents[1] / "samples" / "welcome.pdf"
    target = tmp_path / "test.pdf"
    with fitz.open(source) as pdf:
        pdf.save(target, encryption=fitz.PDF_ENCRYPT_AES_256 if encrypted else fitz.PDF_ENCRYPT_NONE,
                 user_pw="test", owner_pw="owner")
    document = PdfDocument()
    document.open(target, "test" if encrypted else "")
    if not encrypted:
        document.add_comment(0, (90, 120), "keep")
    reader.add_document(document)
    assert document.scan_candidates() == [1]
    reader.start_ocr(automatic=True)
    qt_wait(lambda: reader.ocr_process is not None)
    directory = Path(reader.ocr_temp.path())
    assert [path.name for path in (directory / "pages").iterdir()] == ["1.pdf"]
    assert "@pages.json" in reader.ocr_process.arguments()
    qt_wait(lambda: reader.ocr_process is None, timeout=30000)
    assert not directory.exists()
    assert document.page_text(1).strip()
    assert reader.active_session.ocr_checked_state == (document.state, reader.language.currentData())
