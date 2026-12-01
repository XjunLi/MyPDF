"""Actual widget/scene interaction checks, also run in frozen builds."""
import pymupdf as fitz
from PySide6.QtCore import Qt,QPoint,QPointF,QElapsedTimer
from PySide6.QtGui import QColor,QInputMethodEvent,QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from .dialogs import SignatureDialog


def exercise_editing(window,root,output):
    app=QApplication.instance()
    fixture=root/"editing-fixture.pdf"
    with fitz.open() as doc:
        page=doc.new_page(width=500,height=700)
        page.draw_rect((30,25,470,110),fill=(.94,.97,1),color=None)
        page.insert_text((50,70),"Editable heading",fontname="hebo",fontsize=18.5,color=(.15,.3,.65))
        page.insert_text((50,150),"Select text, choose a color, and keep reading.",fontsize=12)
        doc.new_page(width=500,height=700)
        doc[0].insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(50,510,220,545),
                            "page": 1, "to": fitz.Point(40,100)})
        doc.save(fixture)
    window.open_file(fixture); window.toggle_panel(None); window.view.fit_page(); app.processEvents()
    def inline_metrics(editor):
        widget=editor.input
        paint=widget.document().documentLayout().paintDevice()
        return {"widget_dpi":widget.logicalDpiY(),"layout_dpi":paint.logicalDpiY() if paint else None,
                "font_pt":widget.document().defaultFont().pointSizeF(),"family":widget.document().defaultFont().family(),"width":widget.width(),"height":widget.height(),
                "wrapped_lines":widget.document().firstBlock().layout().lineCount(),
                "vertical_scroll":widget.verticalScrollBar().maximum(),
                "typing_font_pt":widget.currentCharFormat().fontPointSize(),"typing_family":widget.currentCharFormat().font().family()}
    def click(point):
        page=window.document.doc[0]
        local=fitz.Point(point)*page.rotation_matrix
        position=window.view.mapFromScene(window.view.items_by_page[0].mapToScene(QPointF(local.x,local.y)))
        QTest.mouseClick(window.view.viewport(),Qt.MouseButton.LeftButton,pos=position)
    click((100,525))
    assert window.view.current_page == 1
    window.view.goto(0)
    output["checks"].append("body_link_click_jumps_to_pdf_destination")
    original_budget = window.document.HISTORY_BYTES
    window.document.HISTORY_BYTES = 128
    other_page = window.view.items_by_page[1]
    cached = window.view.renderer.display_list(1)
    try:
        assert window.mutate(lambda: window.document.add_comment(0, (80,300), "Temporary note"))
        assert window.document.undo_stack[-1].size > window.document.HISTORY_BYTES
        window.undo()
        assert not window.document.annotations(0)
        window.redo()
        assert window.document.annotations(0)[0]["text"] == "Temporary note"
        window.undo()
        assert window.view.items_by_page[1] is other_page and window.view.renderer.display_list(1) is cached
    finally:
        window.document.HISTORY_BYTES = original_budget
    output["checks"].extend(["oversized_snapshot_undo_and_redo", "annotation_edit_keeps_other_page_and_render_cache"])
    window.mode_actions["edit"].trigger(); click((100,65))
    editor=window.view.inline_editor
    assert editor is not None and editor.region
    QTest.keyClick(window.view,Qt.Key.Key_A,Qt.KeyboardModifier.ControlModifier)
    QTest.keyClicks(window.view,"Edited heading")
    assert editor.input.toPlainText()=="Edited heading",repr(editor.input.toPlainText())
    app.processEvents(); window.grab().save(str(root/"editing-original.png"))
    output.setdefault("inline_metrics",{})["original"]=inline_metrics(editor)
    pixels=editor.input.grab().toImage()
    blue=sum(1 for y in range(pixels.height()) for x in range(pixels.width())
             if (c:=pixels.pixelColor(x,y)).alpha()>100 and c.blue()>c.red()+25 and c.blue()>c.green()+15)
    assert blue>20,f"Original editor did not paint its blue text: {blue}, {inline_metrics(editor)}"
    QTest.keyClick(window.view,Qt.Key.Key_Return,Qt.KeyboardModifier.ControlModifier)
    assert window.view.inline_editor is None
    assert window.document.doc[0].search_for("Edited heading")
    span=next(s for b in window.document.doc[0].get_text("dict")["blocks"] for line in b.get("lines",[]) for s in line["spans"] if "Edited heading" in s["text"])
    assert abs(span["size"]-18.5)<.01 and span["color"]==0x264da6
    output["checks"].append("on_page_original_edit_preserves_style_without_dialog")
    assert window.view.mode=="edit"
    click((150,147))
    editor=window.view.inline_editor
    assert editor is not None and editor.region
    from PySide6.QtGui import QTextCursor
    editor.input.moveCursor(QTextCursor.MoveOperation.End)
    event=QInputMethodEvent(); event.setCommitString(" 中文")
    QApplication.sendEvent(editor.input,event); app.processEvents()
    assert not editor.error and editor.font_warning and editor.error_area.isVisible()
    window.grab().save(str(root/"font-fallback.png"))
    QTest.mouseClick(editor.apply,Qt.MouseButton.LeftButton); app.processEvents()
    assert window.view.inline_editor is None and window.view.mode=="edit"
    assert window.document.doc[0].search_for("中文")
    window.undo()
    assert not window.document.doc[0].search_for("中文")
    output["checks"].append("automatic_default_font_fallback_real_check_button_and_continue_editing")
    window.mode_actions["text"].trigger(); click((65,230))
    editor=window.view.inline_editor
    assert editor is not None
    QTest.keyClicks(window.view,"A note with ")
    event=QInputMethodEvent(); event.setCommitString("中文与公式 ∇f(x)")
    QApplication.sendEvent(window.view,event)
    assert "中文" in editor.input.toPlainText()
    app.processEvents(); window.grab().save(str(root/"editing-insert.png"))
    output.setdefault("inline_metrics",{})["insert"]=inline_metrics(editor)
    assert editor.input.document().firstBlock().layout().lineCount()==1,f"Short insertion unexpectedly wrapped: {inline_metrics(editor)}"
    assert editor.input.verticalScrollBar().maximum()==0,f"Short insertion was clipped: {inline_metrics(editor)}"
    assert window.view.finish_inline_text()
    assert window.document.doc[0].search_for("中文")
    output["checks"].append("click_insert_native_ime_auto_size_and_subset_fonts")
    window.set_annotation_color("highlight",QColor("#66c58c"))
    box=window.document.doc[0].search_for("Select text")[0]
    window.apply_markup("highlight",{0:[tuple(box)]})
    window.set_annotation_color("ink",QColor("#e66155")); window.set_ink_width(2)
    window.view.inkChosen.emit(0,[[(60,360),(95,345),(125,365)]])
    assert window.save_as_action in window.save_button.menu().actions()
    output["checks"].append("colored_highlight_pen_width_and_visible_save_as")
    dialog=SignatureDialog(window); dialog.tabs.setCurrentIndex(1); dialog.name.setText("Jun Li")
    dialog.show(); app.processEvents(); dialog.grab().save(str(root/"signature-options.png"))
    dialog.reject(); app.processEvents()
    window.mutate(lambda:window.document.add_typed_signature(0,(60,430,280,490),"Jun Li"))
    image=QImage(120,40,QImage.Format.Format_ARGB32); image.fill(Qt.GlobalColor.transparent)
    from PySide6.QtGui import QPainter,QPen
    painter=QPainter(image); painter.setPen(QPen(QColor("#243b5c"),3)); painter.drawLine(5,30,65,5); painter.drawLine(65,5,110,25); painter.end()
    image_path=root/"signature.png"; image.save(str(image_path))
    window.mutate(lambda:window.document.add_image(0,(300,440,430,485),image_path))
    target=root/"editing-result.pdf"; window.document.save(target)
    assert target.stat().st_size<300000
    with fitz.open(target) as saved:
        assert saved[0].search_for("Jun Li") and saved[0].search_for("中文")
        assert len(list(saved[0].annots()))==2
        assert saved[0].get_images()
    output["checks"].append("typed_and_image_signature_roundtrip")
    window.grab().save(str(root/"editing-result.png"))
    window.resize(800, 540)
    if window.left.isHidden():
        window.left_action.trigger()
    window.show_panel("ai")
    window.splitter.setSizes([240, 1, 450])
    window.view.goto(0)
    window.view.fit_page()
    app.processEvents()
    timer = QElapsedTimer()
    timer.start()
    while (0 not in window.thumbnails.pages.icons or window.view.resize_timer.isActive()) and timer.elapsed() < 3000:
        QTest.qWait(10)
    thumb = window.thumbnails.pages.icons[0]
    assert thumb.devicePixelRatioF() == window.thumbnails.devicePixelRatioF()
    row = window.thumbnails.visualRect(window.thumbnails.pages.index(0))
    assert row.width() == window.thumbnails.viewport().width()
    window.mode_actions["text"].trigger()
    click((65, 230))
    editor = window.view.inline_editor
    assert editor is not None
    for button in (editor.apply, editor.cancel):
        bounds = button.rect().translated(button.mapTo(window.view.viewport(), QPoint()))
        assert window.view.viewport().rect().contains(bounds)
    window.grab().save(str(root / "compact-panels.png"))
    QTest.mouseClick(editor.cancel, Qt.MouseButton.LeftButton)
    assert window.view.inline_editor is None
    output["checks"].append("compact_dual_panels_dpi_thumbnails_and_edit_controls")
    assert window.close_document()
    exercise_form(window, root, output)


def exercise_form(window, root, output):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QDialogButtonBox
    from .forms import FormDialog
    path = root / "form-fixture.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        for index in range(20):
            field = fitz.Widget()
            field.field_name = f"Field {index}"
            field.field_type = fitz.PDF_WIDGET_TYPE_TEXT
            field.rect = fitz.Rect(40, 40 + index * 30, 300, 65 + index * 30)
            field.field_value = "Keep"
            if index == 0:
                field.field_name = "Color"
                field.field_type = fitz.PDF_WIDGET_TYPE_COMBOBOX
                field.choice_values = [("red", "Rose"), ("blue", "Sky")]
                field.field_value = "blue"
            elif index == 1:
                field.field_name = "Notes"
                field.field_flags = fitz.PDF_TX_FIELD_IS_MULTILINE
                field.field_value = "First\nSecond"
            page.add_widget(field)
        doc.save(path)
    window.open_file(path)
    problems = []
    def edit_fields():
        dialog = QApplication.activeModalWidget()
        try:
            assert isinstance(dialog, FormDialog)
            fields = {control.accessibleName(): control for control in dialog.fields.values()}
            assert fields["Color"].currentText() == "Sky"
            assert fields["Notes"].toPlainText() == "First\nSecond"
            assert dialog.scroll.verticalScrollBar().maximum() > 0
            fields["Color"].setCurrentIndex(0)
            fields["Notes"].setPlainText("Two\nlines")
            dialog.grab().save(str(root / "form-fields.png"))
            QTest.mouseClick(dialog.buttons.button(QDialogButtonBox.StandardButton.Save), Qt.MouseButton.LeftButton)
        except Exception as exc:
            problems.append(repr(exc))
            if dialog:
                dialog.reject()
    QTimer.singleShot(40, edit_fields)
    window.fill_form()
    assert not problems, problems
    assert len(window.document.undo_stack) == 1
    window.undo()
    assert next(window.document.doc[0].widgets()).field_value == "blue"
    window.redo()
    target = root / "form-result.pdf"
    window.document.save(target)
    with fitz.open(target) as doc:
        values = {field.field_name: field.field_value for field in doc[0].widgets()}
        assert values["Color"] == "red" and values["Notes"] == "Two\nlines"
        assert values["Field 19"] == "Keep"
    output["checks"].append("form_dialog_export_values_multiline_scroll_undo_and_reopen")
    assert window.close_document()
