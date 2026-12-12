from pathlib import Path
from bisect import bisect_left
from time import perf_counter
import json
import os
import sys

import pymupdf as fitz
from PySide6.QtCore import Qt, QTimer, QProcess, QTemporaryDir, QUrl
from PySide6.QtGui import (QAction, QActionGroup, QIcon, QImage, QKeySequence,
    QPainter, QPageLayout, QDesktopServices)
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
    QHBoxLayout, QLabel, QPushButton, QToolBar, QSplitter, QTabWidget, QStackedWidget,
    QListWidget, QListWidgetItem, QTreeWidget, QTreeWidgetItem, QLineEdit, QSpinBox,
    QComboBox, QCheckBox, QProgressBar, QFileDialog, QMessageBox, QInputDialog,
    QDialog, QDialogButtonBox, QFormLayout, QPlainTextEdit)
from PySide6.QtPrintSupport import QPrinter, QPrintDialog

from . import __version__, updates
from .engine import PdfDocument, PdfError, PasswordRequired, parse_page_range
from .viewer import PdfView
from .dialogs import TextDialog, SignatureDialog, CommentDialog, DisposableDialog
from .panels import AIPanel
from .config import Settings, plugins, validate_plugin
from .paths import data_root, resource_root, tessdata_path
from .pdf_files import export_destination
from .style import STYLE, prepare_fonts
from .layout import ReaderLayout
from .documents import DocumentTabs
from .opening import OpenQueue
from .application import FileOpenRouter, choose_output_file


class MainWindow(DocumentTabs, ReaderLayout, QMainWindow):
    def __init__(self):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.document = PdfDocument()
        self.sessions = []
        self.active_session = None
        self.general_ai_state = {}
        self.file_open_router = None
        self.untitled_sequence = 0
        self.settings = Settings()
        self.selection_text = ""
        self.ocr_process = None
        self.ocr_temp = None
        self.ocr_buffer = ""
        self.ocr_state = None
        self.ocr_cancelled = False
        self.ocr_pending_open = None
        self.ocr_preparation = None
        self.ocr_prepare_timer = QTimer(self, interval=12)
        self.ocr_prepare_timer.timeout.connect(self.prepare_ocr)
        self.ocr_full_language = None
        self.auto_ocr_timer = QTimer(self)
        self.auto_ocr_timer.setSingleShot(True)
        self.auto_ocr_timer.setInterval(450)
        self.auto_ocr_timer.timeout.connect(lambda: self.start_ocr(automatic=True) if self.auto_ocr.isChecked() else None)
        self.search_results = []
        self.search_index = -1
        self.edit_actions = []
        self.doc_actions = []
        self.document_epoch = 0
        self.search_generation = 0
        self.search_query = ""
        self.search_running = False
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(220)
        self.search_timer.timeout.connect(self.search)
        self.annotation_timer = QTimer(self, interval=12)
        self.annotation_timer.timeout.connect(self.collect_annotations)
        self.setWindowTitle("PDF Reader")
        self.setMinimumSize(760, 420)
        available = self.screen().availableGeometry()
        self.resize(min(1380, available.width() - 16), min(900, available.height() - 40))
        icon_path = resource_root() / "assets" / "reader.ico"
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))
        self._build_ui()
        self.open_queue = OpenQueue(self)
        self._build_menus()
        self.ocr_timer = QTimer(self)
        self.ocr_timer.setInterval(350)
        self.ocr_timer.timeout.connect(self.poll_ocr_progress)
        self.update_plugins()
        self.update_state()

    def action(self, text, callback, shortcut=None, document=False, edit=False, checkable=False):
        a = QAction(text, self)
        a.setCheckable(checkable)
        a.triggered.connect(callback)
        if shortcut:
            a.setShortcut(QKeySequence(shortcut))
        if document or edit:
            self.doc_actions.append(a)
        if edit:
            self.edit_actions.append(a)
        self.addAction(a)
        return a

    def _build_menus(self):
        file = self.root_menu.addMenu("文件")
        file.addAction(self.action("新建", self.new_document, "Ctrl+N"))
        file.addAction(self.open_action)
        file.addAction(self.save_action)
        file.addAction(self.save_as_action)
        file.addSeparator()
        file.addAction(self.action("导出指定页面…", self.export_pages, document=True))
        file.addAction(self.action("当前页导出为 PNG…", self.export_image, document=True))
        file.addAction(self.action("导出全文为 TXT…", self.export_text, document=True))
        file.addAction(self.action("打印…", self.print_document, "Ctrl+P", document=True))
        file.addAction(self.action("关闭当前文档", lambda: self.close_document(), "Ctrl+W", document=True))
        file.addSeparator()
        file.addAction(self.action("退出", self.close, "Ctrl+Q" if sys.platform == "darwin" else "Alt+F4"))
        edit = self.root_menu.addMenu("编辑")
        edit.addAction(self.undo_action)
        edit.addAction(self.redo_action)
        edit.addAction(self.search_action)
        edit.addAction(self.action("字体库…",self.open_font_library))
        edit.addAction(self.action("填写当前页表单…", self.fill_form, document=True))
        page = self.root_menu.addMenu("页面")
        page.addAction(self.action("跳转到页码…", self.focus_page_number, "Ctrl+G", document=True))
        page.addAction(self.action("顺时针旋转 90°", lambda: self.mutate(lambda: self.document.rotate(self.view.current_page)), "Ctrl+R", edit=True))
        page.addAction(self.action("逆时针旋转 90°", lambda: self.mutate(lambda: self.document.rotate(self.view.current_page, -90)), edit=True))
        page.addAction(self.action("在后面插入空白页", lambda: self.mutate(lambda: self.document.insert_blank(self.view.current_page)), edit=True))
        page.addAction(self.action("合并其他 PDF…", self.merge_pdf, edit=True))
        page.addAction(self.action("移动当前页…", self.move_page, edit=True))
        page.addAction(self.action("删除当前页…", self.delete_page, edit=True))
        page.addSeparator()
        page.addMenu(self.ocr_menu)
        view = self.root_menu.addMenu("视图")
        self.reading_tools_menu = view.addMenu("阅读工具")
        self.reading_tools_menu.addAction(self.mode_actions["select"])
        self.reading_tools_menu.addAction(self.mode_actions["hand"])
        self.remember_action = self.action("记住阅读位置", self.toggle_positions, checkable=True)
        self.remember_action.setChecked(self.settings.values.get("remember_position", True) is not False)
        view.addAction(self.remember_action)
        view.addSeparator()
        view.addAction(self.left_action)
        view.addAction(self.action("显示 / 隐藏侧栏", lambda: self.toggle_panel(None) if self.right.isVisible() else self.toggle_panel("ai"), "F9"))
        view.addAction(self.footer.actions()[-1])
        self.action("下一个文档", lambda: self.cycle_document(1), "Ctrl+Tab")
        self.action("上一个文档", lambda: self.cycle_document(-1), "Ctrl+Shift+Tab")
        extension = self.root_menu.addMenu("插件")
        extension.addAction(self.action("AI 连接设置…", self.ai.configure))
        extension.addAction(self.action("导入插件清单…", self.import_plugin))
        self.plugin_menu = extension.addMenu("AI 服务预设")
        help_menu = self.root_menu.addMenu("帮助")
        help_menu.addAction(self.action("使用说明与功能范围", self.show_help, "F1"))
        self.auto_update = self.action("自动检查更新", self.toggle_auto_update, checkable=True)
        self.auto_update.setChecked(self.settings.values.get("auto_update_check", True))
        help_menu.addAction(self.auto_update)

    def set_mode(self, mode, hint):
        if self.active_session:
            self.view.selection_actions.dismiss()
        if not self.view.finish_inline_text():
            self.mode_actions[self.view.mode].setChecked(True)
            return
        if mode in ("highlight", "underline", "strike"):
            self.markup_button.setDefaultAction(self.mode_actions[mode])
            if self.view.text_boxes:
                self.apply_markup(mode, dict(self.view.text_boxes))
            else:
                self.status_label.setText("请先选择需要标记的文字。")
            self.mode_actions["select"].setChecked(True)
            self.view.set_mode("select")
            return
        elif mode in ("text", "image"):
            self.insert_button.setDefaultAction(self.mode_actions[mode])
        elif mode == "comment" and self.view.text_boxes:
            self.comment_selection(dict(self.view.text_boxes), self.view.selected_text)
            self.mode_actions["select"].setChecked(True)
            self.view.set_mode("select")
            return
        self.mode_actions[mode].setChecked(True)
        self.view.set_mode(mode)
        self.status_label.setText(hint)

    def set_annotation_color(self,kind,color):
        from .icons import icon
        setattr(self,"highlight_color" if kind=="highlight" else "ink_color",color)
        self.settings.values[kind+"_color"]=color.name()
        self.mode_actions[kind].setIcon(icon(kind,color.name()))
        self.view.ink_color=self.ink_color
        try: self.settings.save()
        except Exception as exc: self.status_label.setText("颜色设置保存失败："+str(exc))

    def set_ink_width(self,width):
        self.ink_width=width; self.view.ink_width=width
        self.settings.values["ink_width"]=width
        try: self.settings.save()
        except Exception as exc: self.status_label.setText("画笔设置保存失败："+str(exc))

    def apply_markup(self, kind, groups):
        if groups:
            color=self.highlight_color
            self.mutate(lambda: self.document.add_markup_ranges(groups,kind,(color.redF(),color.greenF(),color.blueF())))

    def comment_selection(self, groups, quote):
        if not groups:
            return
        dialog = CommentDialog(self, quote=quote)
        if dialog.exec() and dialog.text.toPlainText().strip():
            self.mutate(lambda: self.document.add_markup_ranges(groups,color=(self.highlight_color.redF(),self.highlight_color.greenF(),self.highlight_color.blueF()),content=dialog.text.toPlainText().strip()))
            self.show_panel("comment")

    def focus_annotation(self, page, xref):
        self.show_panel("comment")
        self.update_comments({page})
        for n in range(self.comment_list.count()):
            item = self.comment_list.item(n)
            entry = item.data(Qt.ItemDataRole.UserRole)
            if entry and entry["page"] == page and entry["xref"] == xref:
                self.comment_list.setCurrentItem(item)
                self.comment_list.scrollToItem(item)
                break

    def toggle_left(self):
        self.left.setVisible(not self.left.isVisible())
        self.left_action.setChecked(self.left.isVisible())

    def show_panel(self, key):
        widget = {"ai": self.ai, "comment": self.comments}[key]
        self.right.setCurrentWidget(widget)
        self.right.show()
        self.sync_panel_actions()

    def toggle_panel(self, key):
        widget = {"ai": self.ai, "comment": self.comments}.get(key)
        if key is None or (self.right.isVisible() and self.right.currentWidget() is widget):
            self.right.hide()
            self.sync_panel_actions()
        else:
            self.show_panel(key)

    def sync_panel_actions(self, *_):
        for key, widget in [("ai", self.ai), ("comment", self.comments)]:
            self.panel_actions[key].setChecked(self.right.isVisible() and self.right.currentWidget() is widget)
        self.schedule_annotations()

    def ask_selection(self):
        self.show_panel("ai")
        if self.ai.attachment_kind != 3:
            self.ai.set_attachment(1)
        self.ai.update_preview()
        self.ai.input.setFocus()

    def jump_from_ai(self, number):
        if 0 <= number < self.document.count and self.view.finish_inline_text():
            self.view.goto(number)
            self.view.setFocus()

    def open_ai_history(self, path, state):
        identity, key = state.get("conversation_id"), state.get("document_key")
        if not identity or not key:
            return

        def restore():
            ai = self.ai
            if ai.closed or ai.document_key != key:
                return
            self.show_panel("ai")
            if ai.conversation_id == identity:
                return
            if ai.job or ai.preparation:
                self.status_label.setText("当前对话仍在处理中，已保留。请稍后再打开历史记录。")
                return
            if not ai.flush():
                self.status_label.setText("当前对话未能保存，已保留草稿。")
                return
            latest = ai.store.load(identity) if ai.store else None
            if not latest or latest["document_key"] != key:
                self.status_label.setText("这条对话已不可用，已保留当前对话。")
                return
            ai.restore_state(latest)
            ai.flush()

        self.open_queue.enqueue([path], restore)

    def show_search(self):
        self.search_bar.show()
        selected = self.view.selected_text.strip()
        if selected and len(selected) <= 100 and len(selected.splitlines()) == 1:
            self.search_input.setText(selected)
        self.search_input.setFocus()
        self.search_input.selectAll()

    def hide_search(self):
        self.search_timer.stop()
        self.search_generation += 1
        self.search_running = False
        self.search_bar.hide()
        self.view.search_boxes.clear()
        self.view.active_search_result = None
        self.search_results.clear()
        self.search_query = ""
        self.search_index = -1
        self.search_count.clear()
        self.view.viewport().update()
        self.view.setFocus()

    def schedule_search(self):
        self.search_generation += 1
        self.search_running = False
        self.search_query = ""
        self.search_timer.start()

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() and any(u.isLocalFile() and u.toLocalFile().lower().endswith(".pdf") for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = [url.toLocalFile() for url in event.mimeData().urls()
                 if url.isLocalFile() and url.toLocalFile().lower().endswith(".pdf")]
        if paths:
            event.acceptProposedAction()
            self.open_files(paths)

    def update_state(self):
        ready = self.document.count > 0
        for action in self.doc_actions:
            action.setEnabled(ready)
        self.undo_action.setEnabled(bool(self.document.undo_stack))
        self.redo_action.setEnabled(bool(self.document.redo_stack))
        self.page_spin.setEnabled(ready)
        self.zoom_combo.setEnabled(ready)
        self.search_input.setEnabled(ready)
        self.page_spin.setMaximum(max(1, self.document.count))
        self.page_spin.setFixedWidth(max(44, self.page_spin.fontMetrics().horizontalAdvance(str(self.document.count)) + 18))
        self.page_total.setText(f" / {self.document.count} ")
        filename = self.active_session.name if self.active_session else "PDF Reader"
        self.setWindowTitle(f"{'● ' if self.document.dirty else ''}{filename} — PDF Reader" if ready else "PDF Reader")
        self.modified_label.setText("未保存" if self.document.dirty else "")
        self.previous_action.setEnabled(ready and self.view.current_page > 0)
        self.next_action.setEnabled(ready and self.view.current_page + 1 < self.document.count)
        self.update_selection_actions()
        self.refresh_tabs()

    def update_selection_actions(self):
        enabled = bool(self.document.count and self.view.text_boxes and self.document.doc.permissions & fitz.PDF_PERM_ANNOTATE)
        for kind in ("highlight", "underline", "strike"):
            self.mode_actions[kind].setEnabled(enabled)
        self.markup_button.setEnabled(True)  # The palette stays available before selecting text.
        self.mode_actions["comment"].setText("注释所选文字" if self.view.text_boxes else "添加便笺")

    def error(self, exc):
        QMessageBox.warning(self, "操作未完成", str(exc))

    def after_change(self, keep_position=True, annotation_pages=None):
        self.stack.setCurrentWidget(self.view)
        if annotation_pages is None:
            self.search_timer.stop()
            self.search_generation += 1
            self.search_running = False
            self.search_query = ""
            self.search_count.clear()
            self.view.search_boxes.clear()
            self.view.active_search_result = None
            self.search_results.clear()
            self.search_index = -1
            self.view.rebuild(keep_position)
            self.rebuild_sidebar()
            if self.search_bar.isVisible() and self.search_input.text().strip():
                self.search_timer.start()
        else:
            self.view.refresh_annotations(annotation_pages)
            self.thumbnails.invalidate_pages(annotation_pages)
        self.update_comments(annotation_pages)
        self.update_state()
        self.ai.update_preview()

    def mutate(self, function, preserve_draft=False):
        if not self.document.count:
            return False
        if not preserve_draft and not self.view.finish_inline_text(): return False
        resume_ocr = self.auto_ocr.isChecked() and (self.auto_ocr_timer.isActive()
                      or self.ocr_preparation is not None
                      or (self.ocr_process is not None and (not self.ocr_cancelled or self.ocr_pending_open == self.document_epoch)))
        self.cancel_ocr()
        revision = self.document.revision
        try:
            function()
            if preserve_draft: self.view.dismiss_inline_text()
            pages = self.document.changed_annotation_pages if self.document.revision == revision + 1 else None
            self.after_change(annotation_pages=pages)
            return True
        except Exception as exc:
            if preserve_draft:
                if self.document.revision != revision:
                    self.update_state()
                self.view.inline_editor.show_error(str(exc))
            else:
                self.after_change()
                self.error(exc)
            return False
        finally:
            if resume_ocr:
                if self.ocr_process is not None:
                    self.ocr_pending_open = self.document_epoch
                else:
                    self.schedule_auto_ocr()

    def undo(self):
        self.mutate(self.document.undo)

    def redo(self):
        self.mutate(self.document.redo)

    def rebuild_sidebar(self):
        self.thumbnails.set_document(self.document, self.view.items_by_page)
        self.thumbnails.select_page(self.view.current_page)
        self.bookmarks.clear()
        parents = [self.bookmarks.invisibleRootItem()]
        for level, title, page in self.document.doc.get_toc() if self.document.count else []:
            while len(parents) > level:
                parents.pop()
            item = QTreeWidgetItem([title])
            item.setToolTip(0, title)
            if 1 <= page <= self.document.count:
                item.setData(0, Qt.ItemDataRole.UserRole, page - 1)
            parents[-1].addChild(item)
            parents.append(item)
        self.bookmarks.expandToDepth(0)
        self.outline_stack.setCurrentWidget(self.bookmarks if self.bookmarks.topLevelItemCount() else self.empty_outline)

    def go_to_bookmark(self, item, column):
        number = item.data(0, Qt.ItemDataRole.UserRole)
        if number is not None:
            self.view.goto(number)

    def page_changed(self, number):
        # Do not replace a page number while the user is typing a destination.
        if not self.page_spin.lineEdit().isModified():
            self.page_spin.setValue(number + 1)
        self.thumbnails.select_page(number)
        self.previous_action.setEnabled(bool(self.document.count and number > 0))
        self.next_action.setEnabled(number + 1 < self.document.count)
        self.ai.update_preview()

    def focus_page_number(self):
        self.page_spin.setFocus()
        self.page_spin.selectAll()

    def toggle_fullscreen(self):
        if self.isFullScreen():
            if getattr(self, "was_maximized", False):
                self.showMaximized()
            else:
                self.showNormal()
        else:
            self.was_maximized = self.isMaximized()
            self.showFullScreen()

    def commit_page(self):
        self.page_spin.lineEdit().setModified(False)
        self.view.goto(self.page_spin.value() - 1)

    def navigate_page(self, delta):
        self.page_spin.lineEdit().setModified(False)
        self.view.goto(self.view.current_page + delta)

    def zoom_changed(self, value):
        self.zoom_combo.setCurrentText(f"{value * 100:.0f}%")

    def change_zoom(self, *_):
        try:
            value = float(self.zoom_combo.currentText().replace("%", "")) / 100
            self.view.set_zoom(value)
        except ValueError:
            pass
        self.zoom_changed(self.view.zoom)

    def fit_width(self):
        self.view.fit_width()

    def selection_changed(self, text):
        self.selection_text = text
        self.ai.update_preview()
        self.update_selection_actions()

    def ai_context(self, kind):
        if kind == 1:
            return self.selection_text
        if kind == 2 and self.document.count:
            return f"第 {self.view.current_page + 1} 页 · 图片"
        return ""

    def ai_page_image(self):
        if not self.document.count:
            return None
        from .ai_context import page_image
        return {"png": page_image(self.document.doc[self.view.current_page]),
                "label": f"第 {self.view.current_page + 1} 页 · 图片"}

    def prepare_ai_attachment(self, mode):
        from .ai_preparation import AttachmentJob
        if not self.document.count:
            raise ValueError("请先打开 PDF，或通过 ＋ 选择不附加信息。")
        if not (self.document.doc.permissions & fitz.PDF_PERM_COPY):
            raise ValueError("此 PDF 限制了内容提取，无法附加给 AI。")
        info = self.ai_document_info()
        info.update(mode=mode, label_page=self.view.current_page, page=self.view.current_page if mode else 0)
        if mode:
            doc = self.document.doc
            if (isinstance(doc.stream, bytes) and not doc.is_dirty and not doc.is_repaired
                    and not self.document.password and not doc.metadata.get("encryption")):
                raw = doc.stream
            else:
                raw = doc.tobytes(encryption=fitz.PDF_ENCRYPT_NONE, no_new_id=True)
        else:
            with fitz.open() as page_doc:
                page_doc.insert_pdf(self.document.doc, from_page=self.view.current_page, to_page=self.view.current_page)
                raw = page_doc.tobytes()
        return AttachmentJob(raw, info, self.ai)

    def ai_document_info(self):
        return {"pages": self.document.count, "name": self.active_session.name if self.active_session else "",
                "source_state": self.document.state, "source_session": self.active_session.key if self.active_session else ""}

    def ai_document_context(self, mode):
        from .ai_context import build_document_context
        info = self.ai_document_info()
        return build_document_context(self.document, info["name"], info["source_session"], mode)

    def insert_inline_text(self,page,payload):
        function=self.document.edit_text_box if "region" in payload else self.document.insert_text_box
        if self.mutate(lambda:function(page,**payload),preserve_draft=True):
            mode="edit" if "region" in payload else "select"
            self.view.set_mode(mode)
            self.mode_actions[mode].setChecked(True)

    def open_font_library(self):
        from .font_library import FontLibraryDialog
        FontLibraryDialog(self).exec()

    def region_chosen(self, mode, page, rect):
        if mode in ("highlight", "underline", "strike"):
            self.mutate(lambda: self.document.add_markup(page, rect, mode))
        elif mode == "comment":
            dialog = CommentDialog(self)
            if dialog.exec() and dialog.text.toPlainText().strip():
                self.mutate(lambda: self.document.add_comment(page, fitz.Rect(rect).tl, dialog.text.toPlainText().strip()))
                self.show_panel("comment")
            self.view.clear_selection()
            self.set_mode("select", "拖动选择文字")
        elif mode=="edit":
            region=self.document.text_region(page,rect)
            if region.invisible: self.text_dialog(page,rect,region.text,True)
            elif region.glyphs: self.view.begin_inline_edit(page,region)
        elif mode=="text":
            self.view.begin_inline_text(page,fitz.Rect(rect).tl)
        elif mode == "signature":
            self.view.clear_selection()
            dialog = SignatureDialog(self)
            if dialog.exec():
                p = self.document.doc[page]
                r = fitz.Rect(rect) * p.rotation_matrix
                if dialog.tabs.currentIndex()==0:
                    strokes = [[tuple(fitz.Point(r.x0 + x * r.width, r.y0 + y * r.height) * p.derotation_matrix) for x, y in s] for s in dialog.pad.normalized(r.width / r.height)]
                    self.mutate(lambda:self.document.add_ink(page,strokes,signature=True,color=dialog.rgb()))
                elif dialog.tabs.currentIndex()==1:
                    self.mutate(lambda:self.document.add_typed_signature(page,rect,dialog.name.text().strip(),dialog.signature_font.currentData(),dialog.rgb()))
                else:
                    self.mutate(lambda:self.document.add_image(page,rect,dialog.image_path))
                self.set_mode("select","拖动选择文字")
        elif mode == "image":
            self.view.clear_selection()
            filename, _ = QFileDialog.getOpenFileName(self, "插入图片", "", "图片 (*.png *.jpg *.jpeg *.bmp *.tif *.tiff)")
            if filename:
                self.mutate(lambda: self.document.add_image(page, rect, filename))

    def text_dialog(self, page, rect, text, editing):
        region = self.document.text_region(page, rect) if editing else None
        dialog = TextDialog(self, region.text if region else text, editing, region=region,pdf_page=self.document.doc[page])
        if dialog.exec():
            if editing and dialog.preserve.isChecked():
                self.mutate(lambda: self.document.replace_text(page, region, dialog.text.toPlainText()))
            else:
                self.mutate(lambda: self.document.add_text(page, rect, dialog.text.toPlainText(), dialog.size.value(), editing,
                    dialog.raster_replace.isChecked(), color=dialog.rgb(), fontname=dialog.font.currentData()))

    def edit_at(self, page, point):
        region=self.document.paragraph_at(page,point)
        if region:
            if region.invisible: self.text_dialog(page,region.rect,region.text,True)
            else: self.view.begin_inline_edit(page,region)
        else:
            self.status_label.setText("这里没有文字块；扫描页请先 OCR，或使用「加文字」单击放置文字框。")

    def schedule_annotations(self):
        if (self.view.annotation_cursor < self.document.count and not self.right.isHidden()
                and self.right.currentWidget() is self.comments):
            if not self.annotation_timer.isActive():
                self.annotation_timer.start()
        else:
            self.annotation_timer.stop()

    def collect_annotations(self):
        if QApplication.activeModalWidget():
            return
        pages = set()
        deadline = perf_counter() + .004
        try:
            for _ in range(24):
                number = self.view.annotation_cursor
                if number >= self.document.count:
                    break
                self.view.ensure_annotations(number)
                if number in self.view.annotations_by_page:
                    pages.add(number)
                if perf_counter() >= deadline:
                    break
        except Exception as exc:
            self.annotation_timer.stop()
            self.status_label.setText("读取批注失败：" + str(exc))
            return
        if pages or self.view.annotation_cursor >= self.document.count:
            self.update_comments(pages)

    def update_comments(self, pages=None):
        self.schedule_annotations()
        if pages is None:
            self.comment_list.clear()
            pages = self.view.annotations_by_page
        if not self.document.count:
            return
        role = Qt.ItemDataRole.UserRole
        if self.comment_list.count() and self.comment_list.item(0).data(role) is None:
            self.comment_list.clear()
        def page_at(row):
            return self.comment_list.item(row).data(role)["page"]
        for page in sorted(pages):
            row = bisect_left(range(self.comment_list.count()), page, key=page_at)
            while row < self.comment_list.count() and page_at(row) == page:
                self.comment_list.takeItem(row)
            for entry in self.view.annotations_by_page.get(page, ()):
                self.comment_list.insertItem(row, self.comment_item(entry))
                row += 1
        if not self.comment_list.count():
            item = QListWidgetItem("正在查找批注…" if self.view.annotation_cursor < self.document.count
                                   else "还没有批注\n使用高亮、评论或画笔记录你的想法。")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.comment_list.addItem(item)

    @staticmethod
    def comment_item(entry):
        labels = {"Highlight": "高亮", "Underline": "下划线", "StrikeOut": "删除线", "Text": "评论", "Ink": "笔迹"}
        title = entry["subject"] or labels.get(entry["type"], entry["type"])
        body = entry["text"] or "双击可添加备注"
        quote = f"「{entry['quote'][:140]}」\n" if entry.get("quote") else ""
        item = QListWidgetItem(f"第 {entry['page'] + 1} 页 · {title}\n{quote}{body[:250]}")
        item.setToolTip((quote + entry["text"]).strip())
        item.setData(Qt.ItemDataRole.UserRole, entry)
        return item

    def select_comment(self, item):
        entry = item.data(Qt.ItemDataRole.UserRole)
        if entry:
            self.view.goto(entry["page"], entry["rect"])

    def edit_comment(self, item=None):
        item = item if isinstance(item, QListWidgetItem) else self.comment_list.currentItem()
        entry = item.data(Qt.ItemDataRole.UserRole) if item else None
        if entry:
            dialog = CommentDialog(self, text=entry["text"], quote=entry.get("quote", ""), editing=True)
            if dialog.exec():
                self.mutate(lambda: self.document.edit_comment(entry["page"], entry["xref"], dialog.text.toPlainText()))

    def delete_comment(self):
        item = self.comment_list.currentItem()
        entry = item.data(Qt.ItemDataRole.UserRole) if item else None
        if entry:
            self.mutate(lambda: self.document.delete_annotation(entry["page"], entry["xref"]))

    def search(self):
        if not self.document.count:
            return
        self.search_timer.stop()
        query = self.search_input.text().strip()
        if query and query == self.search_query and (self.search_results or self.search_running):
            if self.search_results:
                self.next_search(1)
            return
        self.search_generation += 1
        generation = self.search_generation
        self.search_query = query
        self.search_running = bool(query)
        self.search_results.clear()
        self.view.search_boxes.clear()
        self.view.active_search_result = None
        self.search_index = -1
        self.search_count.clear()
        if not query:
            self.view.viewport().update()
            return
        def batch(first):
            if generation != self.search_generation:
                return
            deadline = perf_counter() + .005
            last = first
            for number in range(first, min(first + 12, self.document.count)):
                try:
                    boxes = self.document.doc[number].search_for(query)
                except Exception as exc:
                    self.search_running = False
                    self.search_count.setText("查找中断")
                    self.status_label.setText(f"第 {number + 1} 页查找失败：{exc}")
                    return
                if boxes:
                    self.view.search_boxes[number] = [tuple(r) for r in boxes]
                    self.search_results.extend((number, tuple(r)) for r in boxes)
                last = number + 1
                if perf_counter() >= deadline:
                    break
            if self.search_index < 0 and self.search_results:
                self.next_search(1)
            self.view.viewport().update()
            if last < self.document.count:
                self.search_count.setText(f"{len(self.search_results)} · 查找中")
                QTimer.singleShot(5, self, lambda: batch(last))
            else:
                self.search_running = False
                self.search_count.setText(f"{self.search_index + 1} / {len(self.search_results)}" if self.search_results else "没有结果")
        batch(0)

    def next_search(self, delta):
        if not self.search_results:
            self.status_label.setText("没有匹配结果；扫描页需要先完成 OCR。")
            return
        self.search_index = (self.search_index + delta) % len(self.search_results)
        number, rect = self.search_results[self.search_index]
        self.view.active_search_result = (number, rect)
        self.view.goto(number, rect)
        self.view.viewport().update()
        self.search_count.setText(f"{self.search_index + 1} / {len(self.search_results)}")
        self.status_label.setText(f"搜索结果 {self.search_index + 1} / {len(self.search_results)} · 第 {number + 1} 页")

    def delete_page(self):
        if QMessageBox.question(self, "删除页面", f"删除第 {self.view.current_page + 1} 页？保存前可撤销。") == QMessageBox.StandardButton.Yes:
            self.mutate(lambda: self.document.delete_page(self.view.current_page))

    def move_page(self):
        target, ok = QInputDialog.getInt(self, "移动页面", "移到第几页：", self.view.current_page + 1, 1, self.document.count)
        if ok:
            self.mutate(lambda: self.document.move_page(self.view.current_page, target - 1))
            self.view.goto(target - 1)

    def merge_pdf(self):
        filename, _ = QFileDialog.getOpenFileName(self, "在当前页后合并 PDF", "", "PDF (*.pdf)")
        if filename:
            password = ""
            try:
                other = fitz.open(filename)
                locked = other.needs_pass
                other.close()
                if locked:
                    password, ok = QInputDialog.getText(self, "密码", "合并文件的密码：", QLineEdit.EchoMode.Password)
                    if not ok:
                        return
                self.mutate(lambda: self.document.merge(filename, self.view.current_page, password))
            except Exception as exc:
                self.error(exc)

    def export_pages(self):
        if not self.view.finish_inline_text():
            return
        value, ok = QInputDialog.getText(self, "导出页面", "页码范围，例如 1-3,5：", text=f"1-{self.document.count}")
        if not ok:
            return
        try:
            pages = parse_page_range(value, self.document.count)
            path = choose_output_file(self, "导出页面", "导出页面.pdf", "PDF (*.pdf)", ".pdf")
            if path:
                self.document.export_pages(pages, path)
                self.status_label.setText(f"已导出 {len(pages)} 页：{path}")
        except Exception as exc:
            self.error(exc)

    def export_image(self):
        if not self.view.finish_inline_text():
            return
        path = choose_output_file(self, "导出当前页", f"page-{self.view.current_page + 1}.png", "PNG (*.png)", ".png")
        if path:
            try:
                with export_destination(path) as output:
                    self.document.doc[self.view.current_page].get_pixmap(dpi=180, alpha=False).save(output)
                self.status_label.setText(f"已导出 PNG：{path}")
            except Exception as exc:
                self.error(exc)

    def export_text(self):
        if not self.view.finish_inline_text():
            return
        path = choose_output_file(self, "导出文字", "文档文字.txt", "文本 (*.txt)", ".txt")
        if path:
            try:
                content = "\n\n".join(f"--- 第 {n + 1} 页 ---\n{self.document.page_text(n)}" for n in range(self.document.count))
                with export_destination(path) as output:
                    output.write_text(content, encoding="utf-8")
                self.status_label.setText(f"已导出文字：{path}")
            except Exception as exc:
                self.error(exc)

    def toggle_auto_ocr(self, enabled):
        self.settings.values["auto_ocr"] = enabled
        try:
            self.settings.save()
        except Exception as exc:
            self.error(exc)
        if enabled and self.document.count:
            self.start_ocr(automatic=True)
        elif not enabled:
            self.cancel_ocr()

    def start_ocr(self, pages=None, automatic=False):
        from .ocr import OcrPreparation
        if not self.document.count or (automatic and not self.auto_ocr.isChecked()):
            return
        if self.view.inline_editor is not None:
            if automatic or not self.view.finish_inline_text():
                return
        if automatic and QApplication.activeModalWidget() is not None:
            self.schedule_auto_ocr()
            return
        if self.ocr_preparation is not None:
            if automatic:
                return
            self.cancel_ocr()
        if self.ocr_process is not None:
            if automatic:
                self.ocr_pending_open = self.document_epoch
            else:
                self.status_label.setText("OCR 正在进行，请等待或取消当前任务。")
            return
        self.auto_ocr_timer.stop()
        language = self.language.currentData()
        if (automatic and pages is None and self.active_session
                and self.active_session.ocr_checked_state == (self.document.state, language)):
            return
        try:
            self.document.require_permission()
            requested = None if pages is None else tuple(pages)
            self.ocr_preparation = OcrPreparation(self.document, self.document_epoch, requested, language, automatic)
            self.ocr_position = (self.view.horizontalScrollBar().value(), self.view.verticalScrollBar().value())
            if not automatic:
                self.status_label.setText("正在检查需要 OCR 的页面…")
                self.ocr_stop_action.setVisible(True)
            self.ocr_prepare_timer.start(12)
        except Exception as exc:
            if automatic:
                self.status_label.setText("自动 OCR 未启动：" + str(exc))
            else:
                self.error(exc)

    def prepare_ocr(self):
        prep = self.ocr_preparation
        if prep is None:
            return
        if (prep.state != (self.document_epoch, self.document.state) or self.view.inline_editor is not None
                or (prep.automatic and not self.auto_ocr.isChecked())):
            self.cancel_ocr()
            return
        position = (self.view.horizontalScrollBar().value(), self.view.verticalScrollBar().value())
        if (position != self.ocr_position or QApplication.activeModalWidget() is not None or self.view.zoom_settle.isActive()
                or self.view.resize_timer.isActive() or self.view.scroll_timer.isActive()):
            self.ocr_position = position
            self.ocr_prepare_timer.start(100)
            return
        if self.ocr_prepare_timer.interval() != 12:
            self.ocr_prepare_timer.setInterval(12)
        try:
            if prep.checked < prep.total:
                prep.scan(self.document)
                if prep.checked < prep.total:
                    return
            pages = prep.candidates
            if not pages:
                if prep.requested is None and self.active_session:
                    self.active_session.ocr_checked_state = (self.document.state, prep.language)
                self.cancel_ocr()
                if not prep.automatic:
                    self.status_label.setText("没有需要识别的页面，现有文字层无需重复 OCR。")
                return
            if prep.source is None:
                for code in prep.language.split("+"):
                    if not (tessdata_path() / f"{code}.traineddata").exists():
                        raise PdfError(f"缺少离线 OCR 模型：{code}.traineddata")
                if self.settings.values.get("language") != prep.language:
                    self.settings.values["language"] = prep.language
                    self.settings.save()
                self.ocr_temp = QTemporaryDir(str(data_root() / "ocr-XXXXXX"))
                if not self.ocr_temp.isValid():
                    raise PdfError("无法创建 OCR 临时目录。")
                prep.begin_snapshot(self.document.doc, Path(self.ocr_temp.path()))
                self.ocr_stop_action.setVisible(True)
                return
            if not prep.copy_chunk(self.document.doc):
                return
            directory = Path(self.ocr_temp.path())
            self.ocr_state = prep.state
            self.ocr_full_language = prep.language if prep.requested is None else None
            self.ocr_buffer = ""
            self.ocr_cancelled = False
            self.ocr_process = QProcess(self)
            args = ["--ocr-worker", str(prep.source), str(directory / "layers"), "@pages.json", prep.language]
            if not getattr(sys, "frozen", False):
                args.insert(0, str(resource_root() / "main.py"))
            self.ocr_process.setProgram(sys.executable)
            self.ocr_process.setArguments(args)
            self.ocr_process.readyReadStandardOutput.connect(self.ocr_output)
            self.ocr_process.finished.connect(self.ocr_finished)
            self.ocr_process.errorOccurred.connect(self.ocr_error)
            self.ocr_progress.setRange(0, len(pages))
            self.ocr_progress.setValue(0)
            self.ocr_progress_action.setVisible(True)
            self.ocr_stop_action.setVisible(True)
            self.status_label.setText(f"本地 OCR · 正在识别 {len(pages)} 页，阅读可继续")
            self.ocr_prepare_timer.stop()
            self.ocr_preparation = None
            self.ocr_timer.start()
            self.ocr_process.start()
        except Exception as exc:
            self.cancel_ocr()
            if not prep.automatic:
                self.error(exc)
            else:
                self.status_label.setText("自动 OCR 未启动：" + str(exc))

    def ocr_output(self):
        if self.ocr_process is None:
            return
        self.ocr_buffer += bytes(self.ocr_process.readAllStandardOutput()).decode("utf-8", errors="replace")
        while "\n" in self.ocr_buffer:
            line, self.ocr_buffer = self.ocr_buffer.split("\n", 1)
            try:
                progress = json.loads(line)
                if self.ocr_progress.value() != progress["done"]:
                    self.ocr_progress.setValue(progress["done"])
                    self.status_label.setText(f"本地 OCR · 已识别 {progress['done']}/{progress['total']} 页")
            except (ValueError, KeyError):
                continue

    def poll_ocr_progress(self):
        if not self.ocr_temp:
            return
        try:
            progress = json.loads((Path(self.ocr_temp.path()) / "layers" / "progress.json").read_text(encoding="utf-8"))
            if self.ocr_progress.value() != progress["done"]:
                self.ocr_progress.setValue(progress["done"])
                self.status_label.setText(f"本地 OCR · 已识别 {progress['done']}/{progress['total']} 页")
        except (OSError, ValueError, KeyError):
            pass

    def ocr_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self.ocr_finished(1)

    def ocr_finished(self, exit_code, *_):
        if self.ocr_process is None:
            return
        process, self.ocr_process = self.ocr_process, None
        self.ocr_timer.stop()
        self.ocr_progress_action.setVisible(False)
        self.ocr_stop_action.setVisible(False)
        try:
            if self.ocr_cancelled:
                if self.ocr_state and self.ocr_state[0] == self.document_epoch:
                    self.status_label.setText("OCR 已取消，可随时重新识别。")
                return
            if exit_code:
                detail = bytes(process.readAllStandardError()).decode("utf-8", errors="replace")
                error_path = Path(self.ocr_temp.path()) / "layers" / "error.txt"
                if error_path.exists():
                    detail = error_path.read_text(encoding="utf-8")
                raise PdfError("OCR 未完成：" + (detail[-1400:] or process.errorString()))
            if self.ocr_state != (self.document_epoch, self.document.state):
                self.status_label.setText("文档已变化，本次 OCR 结果未应用。请重新识别。")
                return
            result = json.loads((Path(self.ocr_temp.path()) / "layers" / "result.json").read_text(encoding="utf-8"))
            if result:
                self.document.apply_ocr(result)
                self.after_change()
                self.status_label.setText(f"OCR 完成 · {len(result)} 页已添加可搜索文字层，请保存文档")
            else:
                self.status_label.setText("OCR 完成，但没有识别到文字。")
            if self.ocr_full_language and self.active_session:
                self.active_session.ocr_checked_state = (self.document.state, self.ocr_full_language)
        except Exception as exc:
            self.error(exc)
        finally:
            process.deleteLater()
            if self.ocr_temp:
                self.ocr_temp.remove()
                self.ocr_temp = None
            if self.ocr_pending_open == self.document_epoch and self.auto_ocr.isChecked():
                self.schedule_auto_ocr()
            self.ocr_pending_open = None

    def cancel_ocr(self):
        self.auto_ocr_timer.stop()
        self.ocr_pending_open = None
        self.ocr_prepare_timer.stop()
        if self.ocr_preparation:
            self.ocr_preparation.close()
            self.ocr_preparation = None
            self.ocr_stop_action.setVisible(False)
            if self.ocr_temp:
                self.ocr_temp.remove()
                self.ocr_temp = None
        if self.ocr_process:
            self.ocr_cancelled = True
            self.ocr_process.kill()

    def fill_form(self):
        if not self.view.finish_inline_text():
            return
        try:
            self.document.require_permission(form=True)
        except PdfError as exc:
            self.error(exc)
            return
        number = self.view.current_page
        page = self.document.doc[number]
        widgets = list(page.widgets() or [])
        if not widgets:
            QMessageBox.information(self, "表单", "当前页没有交互表单字段。普通扫描表格可用「加文字」填写。")
            return
        from .forms import FormDialog
        dialog = FormDialog(widgets, self)
        if dialog.exec():
            values = dialog.values()
            if values:
                self.mutate(lambda: self.document.update_widgets(number, values))

    def print_document(self):
        if not self.view.finish_inline_text():
            return
        if not (self.document.doc.permissions & fitz.PDF_PERM_PRINT):
            return self.error(PdfError("此 PDF 禁止打印。"))
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setResolution(150)
        dialog = QPrintDialog(printer, self)
        dialog.finished.connect(dialog.deleteLater)
        dialog.setMinMax(1, self.document.count)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        painter = QPainter()
        if not painter.begin(printer):
            return self.error(PdfError("无法连接打印机。"))
        try:
            first = max(1, printer.fromPage()) - 1
            last = printer.toPage() or self.document.count
            for n in range(first, last):
                if n > first:
                    printer.newPage()
                p = self.document.doc[n]
                pix = p.get_pixmap(dpi=150, colorspace=fitz.csRGB, alpha=False)
                image = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()
                rect = printer.pageRect(QPrinter.Unit.DevicePixel).toRect()
                size = image.size().scaled(rect.size(), Qt.AspectRatioMode.KeepAspectRatio)
                rect.setSize(size)
                painter.drawImage(rect, image)
        finally:
            painter.end()

    def import_plugin(self):
        path, _ = QFileDialog.getOpenFileName(self, "导入本地插件清单", "", "JSON (*.json)")
        if not path:
            return
        try:
            data = validate_plugin(json.loads(Path(path).read_text(encoding="utf-8")))
            directory = data_root() / "plugins"
            directory.mkdir(exist_ok=True)
            import uuid
            (directory / f"{uuid.uuid4().hex}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            self.update_plugins()
            self.status_label.setText("已导入插件：" + data["name"] + "；可在 AI 服务预设中选择。")
        except Exception as exc:
            self.error(exc)

    def update_plugins(self):
        entries = plugins()
        self.plugin_menu.clear()
        for entry in entries:
            if entry["kind"] == "ai":
                self.plugin_menu.addAction(entry["name"], lambda checked=False, e=entry: self.apply_ai_plugin(e))
        self.plugin_menu.setEnabled(not self.plugin_menu.isEmpty())

    def apply_ai_plugin(self, entry):
        self.ai.configure({"endpoint": entry["endpoint"], "model": entry["model"], "enabled": False})

    def show_help(self):
        text = ("PDF Reader " + __version__ + "\n\n"
                "多文档：可一次打开或拖入多份 PDF；两份起在底部左侧显示标签，支持拖动排序。Ctrl+Tab 切换，Ctrl+W 关闭当前文档。各自保留位置、缩放、撤销和 AI 会话。\n\n"
                "阅读：↑/↓ 跳页，PgUp/PgDn 滚动一屏，Ctrl+滚轮缩放。Ctrl+G 输入页码，Ctrl+F 查找选中文字。菜单“视图”可以切换抓手或关闭阅读位置记忆。\n\n"
                "批注：高亮和画笔旁的箭头可选颜色、画笔粗细。先划词，再点高亮或注释。没有选区时，注释工具单击页面放置便笺；右侧双击可修改备注。\n\n"
                "编辑：加文字单击放置，直接输入并随内容扩展；插图先拖框。改文字点击文字行或拖框。优先保留原字体、字号和颜色；原字体不可用时自动用默认字体并保留字号和颜色。复杂排版不会自动重排。\n\n"
                "签名：单击放置或拖框选择区域，可手写、键入姓名或导入 PNG / JPEG。保存的是可见内容，不是证书数字签名。\n\n"
                "OCR：内置中英识别，当前文档的扫描页默认自动识别，结果需保存。切换标签会停止当前识别，切回后自动重新识别未完成的页面。\n\n"
                "AI：在侧栏右上角 … 配置连接。划词后点“问 AI”，可起草解释或翻译。输入框 ＋ 可调整范围，点标签预览。新对话默认每轮携带全文、当前页截图、选区和最近对话。仅发送时请求服务。回复支持 Markdown，点击引用页码跳到原文，截断时可以继续。\n\n"
                "聊天记录：SQLite 自动保存到本机，系统账户保护的本机加密；重新打开同一 PDF 可继续。侧栏时钟查看历史，… 新建、导出或删除；所有本机记录包含已关闭及未保存 PDF 的对话。密钥不写入聊天数据库。联网服务的数据政策由服务提供方决定。\n\n"
                "更新：启动时检查 GitHub，有新版本时工具栏右侧出现蓝色下载按钮。源码运行会拉取更新并重启，安装版打开下载页。可在“帮助 → 自动检查更新”关闭。\n\n"
                "范围：本版本提供主要阅读与编辑流程。暂不包含证书签章、PDF/A 校验、XFA、专业印前处理及 Word 排版转换。")
        if sys.platform == "darwin":
            text = text.replace("Ctrl+", "⌘+")
        QMessageBox.information(self, "使用说明", text)

    def toggle_auto_update(self, enabled):
        self.settings.values["auto_update_check"] = enabled
        try:
            self.settings.save()
        except Exception as exc:
            self.error(exc)

    def check_updates(self):
        if self.settings.values.get("auto_update_check", True):
            self.update_job = updates.Background(updates.check, self.update_checked, self)

    def update_checked(self, summary, error):
        # Offline or GitHub unreachable: stay quiet, the next launch checks again.
        if summary:
            self.update_summary = summary
            self.update_action.setToolTip(summary + "，点击更新")
            self.update_action.setVisible(True)

    def install_update(self):
        if not updates.source_checkout():
            QDesktopServices.openUrl(QUrl(updates.RELEASES_URL))
            return
        if QMessageBox.question(self, "更新", self.update_summary + "。现在更新吗？") != QMessageBox.StandardButton.Yes:
            return
        self.update_action.setEnabled(False)
        self.status_label.setText("正在更新…")
        self.update_job = updates.Background(updates.apply, self.update_applied, self)

    def update_applied(self, _, error):
        self.update_action.setEnabled(True)
        if error:
            QMessageBox.warning(self, "更新失败", error)
            return
        self.update_action.setVisible(False)
        if (QMessageBox.question(self, "更新完成", "已更新到最新版本，重启后生效。现在重启吗？") == QMessageBox.StandardButton.Yes
                and self.close()):
            QProcess.startDetached(sys.executable, [str(updates.ROOT / "main.py")] + sys.argv[1:])

    def closeEvent(self, event):
        # Collect decisions before closing any tab, so Cancel keeps the entire
        # workspace open even when an earlier document was marked Discard.
        self.document_epoch += 1
        self.cancel_ocr()
        for index in range(self.document_tabs.count()):
            if not self.confirm_unsaved(self.session_at(index)):
                self.schedule_auto_ocr()
                event.ignore()
                return
        self.capture_session()
        results = [self.ai.persist_state(s.ai_state) for s in self.sessions if s is not self.active_session]
        if self.active_session and self.general_ai_state:
            results.append(self.ai.persist_state(self.general_ai_state))
        results.append(self.ai.flush())
        if not all(results) and not self.ai.confirm_history_loss():
            self.schedule_auto_ocr()
            event.ignore()
            return
        # A second launch can be acknowledged while a save dialog runs its
        # nested event loop. Keep the owner alive to deliver that request.
        if self.file_open_router and self.file_open_router.activation_requested:
            self.file_open_router.timer.start(0)
            self.schedule_auto_ocr()
            event.ignore()
            return
        self.cancel_ocr()
        self.search_generation += 1
        self.search_timer.stop()
        self.thumbnails.timer.stop()
        self.annotation_timer.stop()
        self.open_queue.shutdown()
        if self.ocr_process:
            self.ocr_process.waitForFinished(2000)
        self.ai.shutdown()
        self.remember_positions(self.sessions)
        for session in self.sessions:
            session.view.resize_timer.stop()
            session.view.scroll_timer.stop()
            session.document.close()
        self.empty_document.close()
        event.accept()


def run(filenames=None):
    from .single_instance import ReaderInstance
    app = QApplication.instance() or QApplication(sys.argv[:1])
    file_router = FileOpenRouter(app)
    app.setApplicationName("PDF Reader")
    app.setOrganizationName("PDF Reader")
    if filenames:
        file_router.request_open([filenames] if isinstance(filenames, (str, Path)) else filenames)
    app.processEvents()  # Finder can supply the initial files as QFileOpenEvents.
    instance = ReaderInstance(data_root(), app)
    instance.openRequested.connect(file_router.request_open)
    try:
        if not instance.start_or_forward(file_router.pending):
            return 0
    except RuntimeError as exc:
        QMessageBox.warning(None, "打开 PDF Reader", str(exc))
        return 1
    app.lastWindowClosed.connect(instance.close)
    app.aboutToQuit.connect(instance.close)
    prepare_fonts(app)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    window = MainWindow()
    window.show()
    file_router.set_window(window)
    QTimer.singleShot(2000, window.check_updates)
    try:
        return app.exec()
    finally:
        instance.close()
