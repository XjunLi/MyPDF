from pathlib import Path
import pytest
import pymupdf as fitz
from PySide6.QtCore import Qt, QMimeData, QUrl, QPointF, QPoint
from PySide6.QtGui import QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QMessageBox, QToolButton, QLabel, QTabBar, QInputDialog

from pdfreader.app import MainWindow
from pdfreader.style import STYLE


@pytest.fixture
def reader(qapp, pdf_path, tmp_path, monkeypatch):
    monkeypatch.setenv("PDFREADER_DATA_DIR", str(tmp_path / "settings"))
    window = MainWindow()
    window.setStyleSheet(STYLE)
    window.auto_ocr.setChecked(False)
    window.show()
    window.open_file(pdf_path)
    qapp.processEvents()
    yield window
    window.ocr_process = None
    window.document_epoch += 1
    window.auto_ocr.blockSignals(True)
    window.auto_ocr.setChecked(False)
    window.auto_ocr.blockSignals(False)
    for session in window.sessions:
        session.document.saved_state = session.document.state
    window.close()
    qapp.processEvents()


def another_pdf(pdf_path, tmp_path, name="second.pdf"):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pdf_path.read_bytes())
    return path


def click_widget(widget, pos=None):
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton, pos=pos or widget.rect().center())


def test_cloud_read_does_not_block_view_and_can_be_cancelled(reader, pdf_path, tmp_path, monkeypatch, qt_wait):
    from threading import Event, get_ident
    from pdfreader import opening
    loaded = opening.read_pdf
    waiting = Event()
    finished = Event()
    slow = another_pdf(pdf_path, tmp_path, "cloud.pdf")
    local = another_pdf(pdf_path, tmp_path, "local.pdf")
    main_thread = get_ident()
    calls = []

    def delayed(path, cancelled):
        assert main_thread != get_ident()
        calls.append(path)
        if path == slow:
            waiting.set()
            assert cancelled.wait(5)
            finished.set()
        return loaded(path, cancelled)

    monkeypatch.setattr(opening, "read_pdf", delayed)
    reader.open_files([slow, slow, local, local])
    qt_wait(lambda: waiting.is_set() and reader.open_queue.isVisible())
    reader.navigate_page(1)
    assert reader.view.current_page == 1
    click_widget(reader.open_queue)
    qt_wait(lambda: finished.is_set() and reader.open_queue.current is None)
    assert [s.document.path for s in reader.sessions] == [pdf_path, local]
    assert calls == [slow, local]
    reader.open_files([pdf_path])
    qt_wait(lambda: reader.open_queue.current is None)
    assert reader.document.path == pdf_path and calls == [slow, local]


def test_file_changed_between_read_and_display_preserves_old_tab(reader, pdf_path, tmp_path, monkeypatch, qt_wait):
    from pdfreader import opening
    loaded = opening.read_pdf
    path = another_pdf(pdf_path, tmp_path)
    errors = []

    def changed(path, cancelled):
        result = loaded(path, cancelled)
        path.write_bytes(result.data + b"\n% revised\n")
        return result

    monkeypatch.setattr(opening, "read_pdf", changed)
    monkeypatch.setattr(reader, "error", lambda exc: errors.append(str(exc)))
    reader.open_files([path])
    qt_wait(lambda: reader.open_queue.current is None)
    assert errors and "发生变化" in errors[0] and reader.document.path == pdf_path
    assert reader.open_file(path)


def test_failed_first_layout_releases_tab_and_file_lock(reader, pdf_path, tmp_path, monkeypatch):
    from pdfreader.viewer import PdfView
    path = another_pdf(pdf_path, tmp_path)
    active = reader.active_session
    reader.ai.input.setPlainText("draft")
    errors = []
    monkeypatch.setattr(reader, "error", lambda exc: errors.append(str(exc)))
    with monkeypatch.context() as m:
        def broken(*args):
            raise ValueError("bad page")
        m.setattr(PdfView, "rebuild", broken)
        assert not reader.open_file(path)
    assert errors == ["bad page"]
    assert reader.sessions == [active] and reader.active_session == active
    assert reader.document_tabs.count() == 1 and reader.ai.input.toPlainText() == "draft"
    assert reader.open_file(path)


def test_position_round_trip_and_private_reset(reader, pdf_path, qapp):
    reader.view.set_zoom(2.1)
    reader.view.goto(1)
    qapp.processEvents()
    assert reader.close_document()
    values = reader.settings.values["reading_positions"]
    assert len(values) == 1 and pdf_path.name not in repr(values)
    assert reader.open_file(pdf_path)
    assert reader.view.current_page == 1 and reader.view.zoom == pytest.approx(2.1)
    reader.remember_action.trigger()
    assert reader.close_document() and reader.settings.values["reading_positions"] == {}
    assert reader.open_file(pdf_path) and reader.view.current_page == 0


def test_repeated_tabs_release_hidden_buttons_and_views(reader, pdf_path, tmp_path, qapp):
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QAbstractButton
    from pdfreader.viewer import PdfView
    path = another_pdf(pdf_path, tmp_path)
    tabs = reader.document_tabs
    count = len(tabs.findChildren(QAbstractButton))
    views = len(reader.stack.findChildren(PdfView))
    for _ in range(8):
        assert reader.open_file(path)
        qapp.processEvents()
        QTest.mouseClick(tabs, Qt.MouseButton.MiddleButton, pos=tabs.tabRect(1).center())
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert reader.document.path == pdf_path and tabs.count() == 1
        assert len(tabs.findChildren(QAbstractButton)) == count
        assert len(reader.stack.findChildren(PdfView)) == views


def test_long_annotations_only_index_on_request(reader, qt_wait, monkeypatch):
    document = reader.document
    for _ in range(100):
        document.doc.new_page()
    document.doc[78].add_text_annot((20, 60), "annotation in chapter 3")
    calls = []
    original = document.annotations
    def track(page=None):
        calls.append(page)
        return original(page)
    monkeypatch.setattr(document, "annotations", track)
    reader.after_change()
    assert not calls
    reader.view.ensure_annotations(78)
    entry = reader.view.annotations_by_page[78][0]
    reader.focus_annotation(78, entry["xref"])
    assert "annotation in chapter 3" in reader.comment_list.currentItem().text()
    reader.toggle_panel(None)
    assert not reader.annotation_timer.isActive()
    reader.show_panel("comment")
    qt_wait(lambda: reader.view.annotation_cursor == document.count)
    assert sorted(calls) == list(range(document.count)) and reader.comment_list.count() == 1


def test_selection_bar_and_search_page_shortcuts(reader, qt_wait):
    view = reader.view
    bar = view.selection_actions
    qt_wait(lambda: not view.resize_timer.isActive())
    point = lambda x: view.mapFromScene(view.items_by_page[0].mapToScene(QPointF(x, 54)))
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=point(40))
    QTest.mouseMove(view.viewport(), point(88))
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=point(88))
    assert view.selected_text and bar.delay.isActive()
    qt_wait(bar.isVisible)
    assert view.viewport().rect().contains(bar.geometry())
    assert view.selected_text.strip()
    click_widget(bar.ask)
    assert reader.ai.isVisible() and reader.ai.job is None and not bar.isVisible()
    assert reader.ai.prompt_buttons[0].text() == "解释选段"
    reader.show_search()
    assert reader.search_input.text() == view.selected_text.strip()
    reader.search()
    assert view.active_search_result == reader.search_results[0]
    reader.hide_search()
    assert view.active_search_result is None
    QTest.keyClick(view, Qt.Key.Key_G, Qt.KeyboardModifier.ControlModifier)
    assert reader.page_spin.hasFocus()
    QTest.keyClicks(reader.page_spin, "2")
    QTest.keyClick(reader.page_spin, Qt.Key.Key_Return)
    assert view.current_page == 1 and view.hasFocus()


def test_dual_panel_thumbnails_resize_and_follow_keyboard(reader, qt_wait):
    reader.resize(1380, 760)
    reader.document.doc[1].set_rotation(90)
    for _ in range(18):
        reader.document.doc.new_page()
    reader.after_change()
    click_widget(reader.top.widgetForAction(reader.left_action))
    click_widget(reader.top.widgetForAction(reader.panel_actions["ai"]))
    thumbs = reader.thumbnails
    reader.splitter.setSizes([160, 868, 350])
    qt_wait(lambda: 0 in thumbs.pages.icons and not thumbs.timer.isActive())
    small = thumbs.pages.icons[0].deviceIndependentSize()
    reader.splitter.setSizes([300, 728, 350])
    qt_wait(lambda: thumbs.pages.icons[0].deviceIndependentSize().width() > small.width() + 50
            and 1 in thumbs.pages.icons and not thumbs.timer.isActive())
    row = thumbs.visualRect(thumbs.pages.index(0))
    assert row.width() == thumbs.viewport().width()
    image = thumbs.pages.icons[0]
    assert image.devicePixelRatioF() == thumbs.devicePixelRatioF()
    assert abs(image.deviceIndependentSize().width() - thumbs.paper_size(0).width()) <= 2
    landscape = thumbs.visualRect(thumbs.pages.index(1))
    assert landscape.height() < row.height()
    assert landscape.top() == row.bottom() + 1
    assert thumbs.visualRect(thumbs.pages.index(2)).top() == landscape.bottom() + 1
    # Sample the actual delegate output in physical pixels: the selected page
    # has two equidistant blue edges, with untinted white paper between them.
    screen = thumbs.viewport().grab().toImage()
    dpr = screen.devicePixelRatioF()
    y = round((row.y() + 20) * dpr)
    edges = [x for x in range(screen.width()) if screen.pixelColor(x, y).name() == "#5083d5"]
    assert edges and abs(edges[0] + edges[-1] - screen.width()) <= 5 * dpr
    assert screen.pixelColor(screen.width() // 2, y).name() == "#ffffff"
    click_widget(thumbs.viewport(), thumbs.visualRect(thumbs.pages.index(1)).center())
    assert reader.view.current_page == 1
    QTest.keyClick(thumbs, Qt.Key.Key_End)
    qt_wait(lambda: reader.view.current_page == 19 and 19 in thumbs.pages.icons)
    assert len(thumbs.pages.icons) < 16
    reader.left_action.trigger()
    assert not thumbs.timer.isActive()
    reader.view.goto(8)
    reader.left_action.trigger()
    qt_wait(lambda: thumbs.viewport().rect().intersects(thumbs.visualRect(thumbs.pages.index(8))))


def test_fit_modes_track_mixed_pages_and_viewport(reader, qapp, qt_wait):
    reader.resize(1100, 690)
    reader.document.doc[1].set_mediabox(fitz.Rect(0, 0, 1100, 460))
    reader.after_change()
    view = reader.view
    def page_rect():
        item = view.items_by_page[view.current_page]
        return view.mapFromScene(item.mapRectToScene(item.size)).boundingRect()
    def fits_width():
        width = view.items_by_page[view.current_page].size.width()
        return abs(width * view.transform().m11() - (view.viewport().width() - 4)) < 1
    def settle_fit(check):
        qapp.processEvents()  # Scroll bar visibility changes the usable viewport.
        qt_wait(lambda: not view.resize_timer.isActive() and check())
    reader.fit_width()
    settle_fit(fits_width)
    reader.left_action.trigger()
    reader.panel_actions["ai"].trigger()
    settle_fit(fits_width)
    assert abs(page_rect().center().x() - view.viewport().rect().center().x()) <= 2
    view.goto(1)
    settle_fit(fits_width)
    view.fit_page()
    settle_fit(lambda: view.viewport().rect().contains(page_rect()))
    small = view.zoom
    reader.panel_actions["ai"].trigger()
    settle_fit(lambda: view.zoom > small and view.viewport().rect().contains(page_rect()))
    assert view.current_page == 1
    view.set_zoom(1.25)
    reader.panel_actions["ai"].trigger()
    QTest.qWait(160)
    assert view.zoom == 1.25


def test_page_arrows_preserve_text_input_and_stop_at_document_ends(reader, qapp, qt_wait):
    from PySide6.QtGui import QTextCursor
    view = reader.view
    view.set_zoom(1.5)
    view.goto(0)
    view.setFocus()
    QTest.keyClick(view, Qt.Key.Key_Down)
    qt_wait(lambda: view.current_page == 1 and reader.page_spin.value() == 2)
    view.verticalScrollBar().setValue(view.verticalScrollBar().maximum())
    bottom = view.verticalScrollBar().value()
    QTest.keyClick(view, Qt.Key.Key_Down)
    assert view.verticalScrollBar().value() == bottom
    QTest.keyClick(view, Qt.Key.Key_Up)
    qt_wait(lambda: view.current_page == 0 and reader.page_spin.value() == 1)
    top = view.verticalScrollBar().value()
    QTest.keyClick(view, Qt.Key.Key_Up)
    assert view.verticalScrollBar().value() == top
    QTest.keyClick(view, Qt.Key.Key_PageDown)
    assert view.verticalScrollBar().value() > top
    view.goto(0)

    view.begin_inline_text(0, (50, 200))
    editor = view.inline_editor
    editor.input.setPlainText("First line\nSecond line")
    editor.input.moveCursor(QTextCursor.MoveOperation.Start)
    editor.input.setFocus()
    qapp.processEvents()
    assert view.scene_obj.focusItem() is editor.proxy
    QTest.keyClick(view, Qt.Key.Key_Down)
    assert editor.input.textCursor().blockNumber() == 1
    assert view.current_page == 0 and view.inline_editor is editor
    assert not reader.document.dirty
    view.finish_inline_text(cancel=True)

    reader.show_panel("ai")
    reader.ai.input.setPlainText("First line\nSecond line")
    reader.ai.input.moveCursor(QTextCursor.MoveOperation.Start)
    reader.ai.input.setFocus()
    QTest.keyClick(reader.ai.input, Qt.Key.Key_Down)
    assert reader.ai.input.textCursor().blockNumber() == 1 and view.current_page == 0


def test_page_separator_stays_narrow_at_all_zooms_with_gray_surround(reader, qapp):
    view = reader.view
    for zoom in (.75, 1.5, 3):
        view.set_zoom(zoom)
        first, second = view.items_by_page
        view.centerOn(second.mapToScene(second.size.center()).x(), second.y())
        qapp.processEvents()
        screen = view.viewport().grab().toImage()
        dpr = screen.devicePixelRatioF()
        seam = round(view.mapFromScene(second.pos()).y() * dpr)
        assert 12 * dpr < seam < screen.height() - 12 * dpr
        rows = range(seam - round(10 * dpr), seam + round(4 * dpr))
        gray = [y for y in rows if screen.pixelColor(screen.width() // 2, y).name() == "#eef0f3"]
        assert 4 * dpr <= len(gray) <= 8 * dpr
        paper_y = seam + round(3 * dpr)
        assert screen.pixelColor(screen.width() // 2, paper_y).name() == "#ffffff"
        if view.mapFromScene(second.pos()).x() > 2:
            assert screen.pixelColor(0, paper_y).name() == "#eef0f3"
            assert screen.pixelColor(screen.width() - 1, paper_y).name() == "#eef0f3"
        gap = (second.y() - first.y() - first.size.height()) * view.transform().m11()
        assert abs(gap - 6) < .01 and first.y() == 0


def test_compact_editor_and_composer_keep_actions_reachable(reader, qt_wait):
    from test_selection import visible_point
    reader.resize(760, 480)
    reader.left_action.trigger()
    reader.show_panel("ai")
    reader.splitter.setSizes([300, 1, 600])
    view = reader.view
    view.fit_page()
    qt_wait(lambda: reader.width() == 760 and not view.resize_timer.isActive())
    assert view.viewport().width() >= 290
    reader.mode_actions["edit"].trigger()
    line = reader.document.doc[0].search_for("Replace this original sentence.")[0]
    click_widget(view.viewport(), visible_point(view, 0, (line.tl + line.br) / 2))
    editor = view.inline_editor
    assert editor is not None
    editor.show_error("A message with extra words that must wrap inside the editor." * 2)
    qt_wait(lambda: editor.error_area.isVisible())
    def inside(child, parent):
        return parent.rect().contains(child.rect().translated(child.mapTo(parent, QPoint())))
    for widget in (editor.font, editor.size, editor.apply, editor.cancel, editor.discard_button, editor.error_label):
        assert inside(widget, view.viewport())
    editor.input.selectAll()
    QTest.keyClicks(editor.input, "Successfully edited")
    click_widget(editor.apply)
    assert view.inline_editor is None
    assert reader.document.doc[0].search_for("Successfully edited")
    reader.mode_actions["text"].trigger()
    click_widget(view.viewport(), visible_point(view, 0, (40, 230)))
    assert view.inline_editor is not None
    click_widget(view.inline_editor.cancel)
    assert view.inline_editor is None
    ai = reader.ai
    reader.settings.values["ai"]["model"] = "W" * 120
    ai.update_connection()
    ai.set_attachment(1)
    ai.continue_from = "partial"
    ai.set_idle()
    qt_wait(lambda: ai.continue_button.isVisible() and ai.connection.text().endswith("…"))
    assert ai.connection.accessibleName() == "W" * 120
    for widget in (ai.add_button, ai.attachment_chip, ai.remove_attachment, ai.continue_button, ai.send_button):
        assert inside(widget, ai.composer)
    click_widget(ai.remove_attachment)
    assert not ai.attachment_chip.isVisible() and ai.attachment_kind == 0


def test_outline_empty_state_and_keyboard_activation(reader, qapp):
    reader.left_action.trigger()
    reader.left.setCurrentIndex(1)
    reader.bookmarks.setCurrentItem(reader.bookmarks.topLevelItem(1))
    for key, modifier in ((Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier),
                          (Qt.Key.Key_Enter, Qt.KeyboardModifier.KeypadModifier)):
        reader.view.goto(0)
        QTest.keyClick(reader.bookmarks, key, modifier)
        assert reader.view.current_page == 1
    reader.new_document()
    qapp.processEvents()
    assert reader.empty_outline.isVisible()
    click_widget(reader.document_tabs, reader.document_tabs.tabRect(0).center())
    assert reader.bookmarks.isVisible() and not reader.empty_outline.isVisible()
    assert reader.bookmarks.topLevelItem(0).toolTip(0) == "Overview"


def test_minimum_window_with_tabs_search_and_ocr(reader, pdf_path, tmp_path, qapp, qt_wait):
    reader.open_file(another_pdf(pdf_path, tmp_path))
    reader.resize(760, 440)
    reader.left_action.trigger()
    reader.panel_actions["comment"].trigger()
    reader.modified_label.setText("未保存")
    reader.ocr_progress_action.setVisible(True)
    reader.ocr_stop_action.setVisible(True)
    QTest.keyClick(reader.view, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClicks(reader.search_input, "reading")
    qt_wait(lambda: reader.search_results and not reader.search_running)
    QTest.keyClick(reader.search_input, Qt.Key.Key_Escape)
    assert reader.search_bar.isHidden()
    reader.fit_width()
    qapp.processEvents()
    qt_wait(lambda: not reader.view.resize_timer.isActive() and not reader.view.horizontalScrollBar().isVisible())
    for bar in (reader.top, reader.footer):
        for action in bar.actions():
            widget = bar.widgetForAction(action)
            if action.isVisible() and widget is not None and not action.isSeparator():
                assert widget.isVisible(), action.text()
    assert reader.document_tabs.width() >= reader.document_tabs.tabSizeHint(0).width()
    zoom_field = reader.zoom_combo.lineEdit()
    assert zoom_field.width() >= zoom_field.fontMetrics().horizontalAdvance("500%") + 4
    reader.view.set_zoom(3)
    qt_wait(lambda: reader.view.horizontalScrollBar().isVisible())


def test_tabs_only_appear_for_multiple_documents_and_preserve_reading(reader, pdf_path, tmp_path, qapp):
    first = reader.active_session
    assert reader.document_tabs.isHidden()
    reader.view.set_zoom(1.75)
    reader.view.goto(1)
    qapp.processEvents()
    center = reader.view.mapToScene(reader.view.viewport().rect().center())
    reader.open_file(another_pdf(pdf_path, tmp_path))
    second = reader.active_session
    assert first is not second and reader.document is not first.document
    qapp.processEvents()
    assert reader.document_tabs.isVisible()
    tabs_rect = reader.document_tabs.rect().translated(reader.document_tabs.mapTo(reader.footer, QPoint(0, 0)))
    assert reader.footer.rect().contains(tabs_rect)
    assert tabs_rect.right() < reader.footer.widgetForAction(reader.previous_action).x()
    assert reader.status_label.isHidden()
    reader.view.set_zoom(.85)
    reader.view.goto(0)
    reader.document_tabs.setCurrentIndex(0)
    qapp.processEvents()
    assert reader.document is first.document and reader.view is first.view
    assert reader.view.zoom == 1.75 and reader.view.current_page == 1
    assert reader.page_spin.value() == 2 and reader.zoom_combo.currentText() == "175%"
    now = reader.view.mapToScene(reader.view.viewport().rect().center())
    assert abs(now.y() - center.y()) < 3
    reader.document_tabs.setCurrentIndex(1)
    assert reader.view.zoom == .85 and reader.view.current_page == 0
    assert reader.close_document()
    assert reader.document is first.document and reader.document_tabs.isHidden()


def test_each_document_keeps_edits_undo_and_text_selection(reader, pdf_path, tmp_path):
    first = reader.active_session
    reader.mutate(lambda: reader.document.add_comment(0, (100, 210), "first note"))
    reader.view.selected_text = "reading"
    reader.view.text_boxes = {0: [tuple(reader.document.doc[0].search_for("reading")[0])]}
    reader.selection_changed("reading")
    reader.open_file(another_pdf(pdf_path, tmp_path))
    second = reader.active_session
    assert first.document.dirty and not second.document.dirty
    assert reader.document_tabs.tabText(0).startswith("● ")
    assert not reader.mode_actions["highlight"].isEnabled()
    reader.mutate(lambda: reader.document.add_comment(1, (50, 140), "second note"))
    reader.activate_session(first)
    assert reader.selection_text == "reading"
    assert reader.mode_actions["highlight"].isEnabled()
    reader.undo()
    assert not first.document.annotations() and not first.document.dirty
    assert second.document.annotations()[0]["text"] == "second note"
    reader.activate_session(second)
    assert reader.document.annotations()[0]["page"] == 1
    reader.undo()
    assert not second.document.dirty
    reader.activate_session(first)
    reader.redo()
    assert first.document.annotations()[0]["text"] == "first note"


def test_reopening_same_path_focuses_existing_unsaved_tab(reader, pdf_path, tmp_path):
    first = reader.active_session
    reader.mutate(lambda: reader.document.add_comment(0, (100, 200), "keep this"))
    reader.open_file(another_pdf(pdf_path, tmp_path))
    assert reader.open_file(pdf_path)
    assert reader.active_session is first and len(reader.sessions) == 2
    assert reader.document.annotations()[0]["text"] == "keep this"
    assert reader.open_file(str(pdf_path).upper())
    assert len(reader.sessions) == 2


def test_hard_link_reuses_draft_and_same_name_in_another_folder_is_independent(reader, pdf_path, tmp_path):
    first = reader.active_session
    reader.mutate(lambda: reader.document.add_comment(0, (90, 90), "keep draft"))
    alias = tmp_path / "paper alias.pdf"
    alias.hardlink_to(pdf_path)
    distinct = another_pdf(pdf_path, tmp_path, "other/source.pdf")
    assert reader.open_file(distinct) and reader.active_session is not first
    assert reader.open_file(alias) and reader.active_session is first
    assert reader.document.dirty and len(reader.sessions) == 2
    assert reader.document.annotations()[0]["text"] == "keep draft"


def test_reopen_after_external_rename_follows_original_draft(reader, pdf_path, tmp_path, monkeypatch):
    session = reader.active_session
    reader.mutate(lambda: reader.document.add_comment(0, (64, 70), "draft before rename"))
    reader.ai.input.setPlainText("chat for original")
    renamed = tmp_path / "renamed by user.pdf"
    pdf_path.rename(renamed)
    reader.open_file(another_pdf(renamed, tmp_path, "separate.pdf"))
    errors = []
    monkeypatch.setattr(reader, "error", lambda e: errors.append(str(e)))
    assert reader.open_file(renamed)
    assert not errors and reader.active_session is session and len(reader.sessions) == 2
    assert reader.document.path == renamed and reader.ai.input.toPlainText() == "chat for original"
    assert reader.save() and not pdf_path.exists()
    with fitz.open(renamed) as doc:
        page = doc[0]
        assert next(page.annots()).info["content"] == "draft before rename"


def test_invalid_inline_draft_never_opens_a_ghost_tab_or_crosses_history(reader, pdf_path, tmp_path, monkeypatch, qt_wait):
    from pdfreader.chat_store import document_key
    second = another_pdf(pdf_path, tmp_path)
    first = reader.active_session
    reader.ai.input.setPlainText("belongs to first")
    reader.view.begin_inline_text(0, (90, 550))
    editor = reader.view.inline_editor
    editor.input.setPlainText("text beyond page " * 100)
    try:
        assert not reader.open_file(second)
        reader.new_document()
        reader.open_ai_history(second, {"input": "belongs to second", "document_key": document_key(second)})
        qt_wait(lambda: reader.open_queue.current is None)
        assert reader.sessions == [first] and reader.document_tabs.count() == 1
        assert reader.view.inline_editor is editor and reader.ai.input.toPlainText() == "belongs to first"
        assert reader.document.path == pdf_path
        from pdfreader.engine import PdfDocument
        other = PdfDocument()
        other.open(second)
        other.close()
    finally:
        reader.view.finish_inline_text(cancel=True)
    assert reader.open_file(second)


def test_export_rejects_invalid_inline_draft_then_includes_valid_text(reader, tmp_path, monkeypatch):
    reader.view.begin_inline_text(0, (90, 550))
    editor = reader.view.inline_editor
    editor.input.setPlainText("long line " * 150)
    dest = tmp_path / "visible.txt"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(dest), ""))
    try:
        reader.export_text()
        assert not dest.exists() and reader.view.inline_editor is editor
        editor.input.setPlainText("Visible edit")
        reader.export_text()
        assert "Visible edit" in dest.read_text(encoding="utf-8") and reader.view.inline_editor is None
    finally:
        reader.view.finish_inline_text(cancel=True)


def test_markdown_export_never_overwrites_a_different_basename(reader, tmp_path, monkeypatch):
    old = tmp_path / "notes.md"
    old.write_text("old notes", encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(tmp_path / "notes.v2"), ""))
    assert reader.ai.export_chat("new notes")
    assert old.read_text(encoding="utf-8") == "old notes"
    dest = tmp_path / "notes.v2.md"
    assert dest.read_text(encoding="utf-8") == "new notes"
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Cancel)
    assert not reader.ai.export_chat("cancelled overwrite")
    assert dest.read_text(encoding="utf-8") == "new notes"


def test_save_conflict_on_close_preserves_draft_and_can_save_a_copy(reader, pdf_path, tmp_path, monkeypatch):
    reader.mutate(lambda: reader.document.add_comment(0, (90, 90), "my note"))
    external = pdf_path.read_bytes() + b"\n% changed externally\n"
    pdf_path.write_bytes(external)
    buttons = QMessageBox.StandardButton
    save_copy = False
    def pick_button(dialog):
        # macOS sheets omit the window title. Check what the user can read and choose.
        assert pdf_path.name in dialog.text() and "当前编辑已保留" in dialog.text()
        assert dialog.defaultButton() == dialog.button(buttons.Cancel)
        copy = next(button for button in dialog.buttons() if button.text() == "另存副本…")
        (copy if save_copy else dialog.button(buttons.Cancel)).click()
        return 0
    monkeypatch.setattr(QMessageBox, "question", lambda *args: buttons.Save)
    monkeypatch.setattr(QMessageBox, "exec", pick_button)
    assert not reader.close_document()
    assert reader.document.dirty and reader.document.path == pdf_path
    save_copy = True
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: ("", ""))
    assert not reader.save() and reader.document.dirty
    def choose_copy(parent, title, suggested, filters):
        assert Path(suggested) == tmp_path / "source - 副本.pdf"
        return str(tmp_path / "my notes.v2"), "PDF"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose_copy)
    assert reader.save() and not reader.document.dirty
    assert reader.document.path == tmp_path / "my notes.v2.pdf" and pdf_path.read_bytes() == external
    with fitz.open(reader.document.path) as saved:
        page = saved[0]
        assert next(page.annots()).info["content"] == "my note"


def test_file_open_received_during_quit_confirmation_is_delivered(reader, pdf_path, tmp_path, qapp, qt_wait):
    from PySide6.QtCore import QTimer
    from pdfreader.application import FileOpenRouter
    router = FileOpenRouter(qapp)
    router.set_window(reader)
    other = another_pdf(pdf_path, tmp_path)
    reader.mutate(lambda: reader.document.add_comment(0, (74, 80), "save before quit"))
    def while_confirming():
        box = qapp.activeModalWidget()
        router.request_open([str(other)])
        router.drain()
        box.button(QMessageBox.StandardButton.Save).click()
    QTimer.singleShot(0, while_confirming)
    try:
        assert not reader.close()
        qt_wait(lambda: reader.document.path == other and reader.isVisible())
        with fitz.open(pdf_path) as saved:
            page = saved[0]
            assert next(page.annots()).info["content"] == "save before quit"
    finally:
        router.timer.stop()
        qapp.removeEventFilter(router)
        router.deleteLater()


def test_standalone_chat_draft_survives_switch_when_database_is_unavailable(reader, pdf_path, monkeypatch):
    assert reader.close_document()
    ai = reader.ai
    ai.input.setPlainText("standalone unsent draft")
    with monkeypatch.context() as m:
        m.setattr(ai, "persist_state", lambda state: False)
        assert reader.open_file(pdf_path)
    assert ai.input.toPlainText() == ""
    assert reader.close_document()
    assert ai.input.toPlainText() == "standalone unsent draft"


def test_failed_or_cancelled_open_keeps_current_document(reader, tmp_path, monkeypatch):
    active = reader.active_session
    errors = []
    monkeypatch.setattr(reader, "error", lambda exc: errors.append(str(exc)))
    assert not reader.open_file(tmp_path / "missing.pdf")
    assert reader.active_session is active and len(reader.sessions) == 1 and errors
    encrypted = tmp_path / "locked.pdf"
    doc = fitz.open()
    doc.new_page()
    doc.save(encrypted, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="password", owner_pw="owner")
    doc.close()
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("", False))
    assert not reader.open_file(encrypted)
    assert reader.active_session is active and reader.document.count == 2


@pytest.mark.parametrize("way", ["file_dialog", "view_drop", "window_drop"])
def test_open_multiple_files_and_deduplicate(reader, pdf_path, tmp_path, monkeypatch, way, qt_wait):
    paths = [pdf_path, another_pdf(pdf_path, tmp_path), another_pdf(pdf_path, tmp_path, "third.pdf")]
    if way == "file_dialog":
        monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a, **k: ([str(p) for p in paths], "PDF"))
        reader.open_dialog()
    else:
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(p)) for p in paths] + [QUrl("https://example.com/ignored.pdf")])
        event = QDropEvent(QPointF(100, 100), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        (reader.view if way == "view_drop" else reader).dropEvent(event)
        assert event.isAccepted()
    qt_wait(lambda: reader.open_queue.current is None)
    assert len(reader.sessions) == 3
    assert reader.document.path == paths[-1]


def test_closing_background_tab_saves_that_document_only(reader, pdf_path, tmp_path, monkeypatch):
    reader.mutate(lambda: reader.document.add_comment(0, (50, 200), "save the first"))
    reader.open_file(another_pdf(pdf_path, tmp_path))
    active = reader.active_session
    reader.mutate(lambda: reader.document.add_comment(0, (50, 220), "keep the second unsaved"))
    prompts = []
    def save_answer(*args):
        prompts.append(args[2])
        return QMessageBox.StandardButton.Save
    monkeypatch.setattr(QMessageBox, "question", save_answer)
    assert reader.close_document(0)
    assert "source.pdf" in prompts[0]
    assert reader.active_session is active and reader.document.dirty
    with fitz.open(pdf_path) as document:
        page = document[0]
        assert next(page.annots()).info["content"] == "save the first"
    with fitz.open(reader.document.path) as document:
        assert not list(document[0].annots() or [])


def test_cancel_tab_close_and_cancel_save_as_keep_unsaved_document(reader, monkeypatch):
    reader.new_document()
    active = reader.active_session
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Cancel)
    assert not reader.close_document()
    assert len(reader.sessions) == 2 and reader.active_session is active
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Save)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: ("", ""))
    assert not reader.close_document()
    assert len(reader.sessions) == 2 and reader.document.dirty


def test_cancel_window_close_keeps_all_tabs_even_after_discard(reader, monkeypatch):
    reader.mutate(lambda: reader.document.add_comment(0, (80, 200), "first unsaved"))
    reader.new_document()
    sessions = list(reader.sessions)
    answers = iter([QMessageBox.StandardButton.Discard, QMessageBox.StandardButton.Cancel])
    monkeypatch.setattr(QMessageBox, "question", lambda *a: next(answers))
    assert not reader.close()
    assert reader.isVisible() and reader.sessions == sessions
    assert all(s.document.dirty and s.document.count for s in sessions)


def test_save_as_cannot_overwrite_another_open_tab(reader, pdf_path, tmp_path, monkeypatch):
    first_bytes = pdf_path.read_bytes()
    reader.new_document()
    active = reader.active_session
    errors = []
    monkeypatch.setattr(reader, "error", lambda exc: errors.append(str(exc)))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(pdf_path), "PDF"))
    assert not reader.save(True)
    assert pdf_path.read_bytes() == first_bytes and active.document.path is None and errors
    new_path = tmp_path / "renamed.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(new_path), "PDF"))
    assert reader.save(True)
    assert reader.document_tabs.tabText(1) == "renamed.pdf"
    assert reader.document_tabs.tabToolTip(1) == str(new_path)
    assert not active.document.dirty


def test_moving_tabs_keeps_identity_and_close_button_closes_right_file(reader, pdf_path, tmp_path, qapp):
    first = reader.active_session
    reader.open_file(another_pdf(pdf_path, tmp_path))
    second = reader.active_session
    reader.open_file(another_pdf(pdf_path, tmp_path, "third.pdf"))
    third = reader.active_session
    reader.document_tabs.moveTab(0, 2)
    assert reader.session_at(0) is second and reader.session_at(2) is first
    reader.cycle_document(1)
    assert reader.active_session is first
    reader.cycle_document(-1)
    assert reader.active_session is third
    qapp.processEvents()
    close_button = reader.document_tabs.tabButton(0, QTabBar.ButtonPosition.RightSide)
    QTest.mouseClick(close_button, Qt.MouseButton.LeftButton)
    assert second not in reader.sessions and reader.active_session is third


def test_last_tab_close_returns_to_welcome_and_can_open_again(reader, pdf_path, qapp):
    assert reader.close_document()
    qapp.processEvents()
    assert not reader.sessions and reader.document.count == 0
    assert reader.stack.currentWidget() is reader.welcome
    assert reader.document_tabs.isHidden()
    assert not reader.save_action.isEnabled()
    assert reader.page_total.text().strip() == "/ 0"
    reader.open_file(pdf_path)
    assert len(reader.sessions) == 1 and reader.document.count == 2


def test_ai_context_drafts_and_history_belong_to_their_document(reader, pdf_path, tmp_path):
    first = reader.active_session
    reader.ai.messages = [{"role": "user", "content": "Only first document"}]
    reader.ai.entries = [("user", "Only first document")]
    reader.ai.input.setPlainText("first draft")
    reader.ai.set_attachment(2)
    reader.open_file(another_pdf(pdf_path, tmp_path))
    second = reader.active_session
    assert not reader.ai.messages and not reader.ai.input.toPlainText()
    assert reader.ai.attachment_kind == 3 and not reader.ai.attachment_chip.isHidden()
    reader.ai.input.setPlainText("second draft")
    reader.activate_session(first)
    assert reader.ai.messages[0]["content"] == "Only first document"
    assert reader.ai.input.toPlainText() == "first draft" and reader.ai.attachment_kind == 2
    reader.activate_session(second)
    assert reader.ai.input.toPlainText() == "second draft" and not reader.ai.messages


def test_late_ai_stream_from_previous_tab_cannot_change_new_conversation(reader, pdf_path, tmp_path):
    class Job:
        cancelled = False
        def cancel(self):
            self.cancelled = True
    first = reader.active_session
    job = Job()
    reader.ai.job = job
    reader.ai.entries = [("user", "Question A"), ("assistant", "Partial A")]
    reader.ai.answer = "Partial A"
    generation = reader.ai.generation
    reader.open_file(another_pdf(pdf_path, tmp_path))
    assert job.cancelled
    reader.ai.on_chunk("Late A", generation)
    reader.ai.on_finished("Complete A", generation)
    assert not reader.ai.entries and not reader.ai.messages
    reader.activate_session(first)
    assert "Partial A" in reader.ai.entries[-1][1] and "已停止" in reader.ai.entries[-1][1]


def test_search_state_is_independent_and_does_not_move_page_on_switch(reader, pdf_path, tmp_path):
    first = reader.active_session
    reader.show_search()
    reader.search_input.setText("reading")
    reader.search()
    reader.view.goto(1)
    reader.open_file(another_pdf(pdf_path, tmp_path))
    assert reader.search_bar.isHidden() and not reader.search_results
    reader.show_search()
    reader.search_input.setText("comments")
    reader.search()
    reader.activate_session(first)
    assert not reader.search_bar.isHidden() and reader.search_input.text() == "reading"
    assert reader.search_query == "reading" and len(reader.search_results) == 1
    assert reader.view.current_page == 1


def test_switch_cancels_old_ocr_and_only_schedules_active_document(reader, pdf_path, tmp_path, monkeypatch):
    class Worker:
        killed = False
        def kill(self):
            self.killed = True
    worker = Worker()
    first = reader.active_session
    old_epoch = reader.document_epoch
    reader.auto_ocr.blockSignals(True)
    reader.auto_ocr.setChecked(True)
    reader.auto_ocr.blockSignals(False)
    reader.ocr_process = worker
    reader.ocr_state = (old_epoch, first.document.state)
    reader.open_file(another_pdf(pdf_path, tmp_path))
    assert worker.killed and reader.ocr_cancelled and reader.document_epoch != old_epoch
    calls = []
    monkeypatch.setattr(reader, "start_ocr", lambda *a, **k: calls.append(reader.active_session))
    reader.activate_session(first)
    # The 450 ms debounce is not a real-time deadline; loaded macOS runners
    # can deliver the timer later. Still require exactly the active document.
    from PySide6.QtCore import QElapsedTimer
    timer = QElapsedTimer()
    timer.start()
    while not calls and timer.elapsed() < 2000:
        QTest.qWait(20)
    assert calls == [first]


def test_toolbar_is_centered_without_brand_and_tabs_stay_usable_when_full(reader, pdf_path, tmp_path, qapp):
    reader.resize(1000, 700)
    for n in range(7):
        reader.open_file(another_pdf(pdf_path, tmp_path, f"{n} - a very long document filename for tab overflow.pdf"))
    reader.update_action.setVisible(True)  # Worst case: the update button also fits.
    qapp.processEvents()
    assert not any(label.text() == "PDF Reader" for label in reader.top.findChildren(QLabel))
    assert reader.top.widgetForAction(reader.mode_actions["hand"]) is None
    assert reader.mode_actions["hand"] in reader.reading_tools_menu.actions()
    assert reader.view.mode == "select"
    reader.mode_actions["hand"].trigger()
    assert reader.view.mode == "hand" and reader.mode_actions["hand"].isChecked()
    reader.mode_actions["select"].trigger()
    assert reader.view.mode == "select" and not reader.mode_actions["hand"].isChecked()
    assert abs(reader.toolbar_left_space.width() - reader.toolbar_right_space.width()) <= 1
    for button in reader.top.findChildren(QToolButton):
        if button.objectName() == "qt_toolbar_ext_button":
            assert not button.isVisible()
        else:
            assert button.isVisible() and reader.top.rect().contains(button.geometry())
    assert reader.document_tabs.currentIndex() == 7
    assert reader.document_tabs.tabRect(7).intersects(reader.document_tabs.rect())
    reader.document_tabs.setCurrentIndex(0)
    assert reader.document.path == pdf_path
    assert reader.document_tabs.tabRect(0).intersects(reader.document_tabs.rect())
    # Worst-case footer: OCR controls, unsaved state, many long filenames and
    # a long operation notice must leave tabs and navigation usable.
    reader.modified_label.setText("未保存")
    reader.ocr_progress_action.setVisible(True)
    reader.ocr_stop_action.setVisible(True)
    reader.status_label.setText("已保存并验证：" + str(pdf_path) * 8)
    assert reader.status_label.timer.isActive()
    # Native painting can take longer than 20 ms. Check layout before timing
    # its expiry, so a correctly expired notice is not mistaken for a failure.
    reader.status_label.timer.stop()
    qapp.processEvents()
    assert reader.status_label.isVisible()
    assert reader.document_tabs.isVisible()
    tabs_rect = reader.document_tabs.rect().translated(reader.document_tabs.mapTo(reader.footer, QPoint(0, 0)))
    assert reader.footer.rect().contains(tabs_rect)
    assert tabs_rect.width() >= 120 and tabs_rect.right() < reader.ocr_progress.x()
    assert not any(label.text() == pdf_path.name for label in reader.footer.findChildren(QLabel))
    assert reader.stack.rect().contains(reader.status_label.geometry())
    for button in reader.footer.findChildren(QToolButton):
        if button.objectName() == "qt_toolbar_ext_button":
            assert not button.isVisible()
    reader.status_label.timer.start(20)
    # Wait for the observable hide event rather than one exact timer deadline.
    for _ in range(50):
        if reader.status_label.isHidden():
            break
        QTest.qWait(10)
    assert reader.status_label.isHidden() and reader.document_tabs.isVisible()


def test_hidden_view_signals_and_fit_page_action_target_active_document(reader, pdf_path, tmp_path):
    first = reader.active_session
    reader.open_file(another_pdf(pdf_path, tmp_path))
    reader.view.set_zoom(2)
    reader.view.goto(1)
    first.view.pageChanged.emit(0)
    first.view.zoomChanged.emit(.5)
    first.view.selectionChanged.emit("from the background")
    first.view.inkChosen.emit(0, [[(20, 20), (40, 40)]])
    assert reader.page_spin.value() == 2 and reader.zoom_combo.currentText() == "200%"
    assert reader.selection_text == "" and not reader.document.dirty
    first_zoom = first.view.zoom
    fit_action = next(a for a in reader.footer.actions() if a.text() == "适合整页")
    fit_action.trigger()
    assert reader.view.zoom < 2 and first.view.zoom == first_zoom


def test_stale_ocr_completion_never_changes_new_tab(reader, pdf_path, tmp_path, monkeypatch):
    old_state = (reader.document_epoch, reader.document.state)
    reader.open_file(another_pdf(pdf_path, tmp_path))
    class FinishedProcess:
        def deleteLater(self):
            pass
    reader.ocr_process = FinishedProcess()
    reader.ocr_state = old_state
    reader.ocr_cancelled = False
    applied = []
    monkeypatch.setattr(reader.document, "apply_ocr", lambda results: applied.append(results))
    reader.ocr_finished(0)
    assert not applied and not reader.document.dirty and reader.ocr_process is None
