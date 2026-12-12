"""Document tabs and their independent reading / editing sessions."""
from dataclasses import dataclass, field
from pathlib import Path
import hashlib
import os
import uuid

from PySide6.QtCore import QPointF, QSize, Qt
from PySide6.QtWidgets import QFileDialog, QMessageBox, QInputDialog, QLineEdit, QTabBar

from .engine import PdfDocument, PdfError, PasswordRequired
from .viewer import PdfView
from .icons import icon_button
from .chat_store import document_key
from .pdf_files import FileConflict
from .application import choose_output_file
from .selection_actions import SelectionActions


@dataclass(eq=False)
class DocumentSession:
    document: PdfDocument
    view: PdfView
    untitled_name: str
    key: str = field(default_factory=lambda: uuid.uuid4().hex)
    search_text: str = ""
    search_visible: bool = False
    search_results: list = field(default_factory=list)
    search_index: int = -1
    search_query: str = ""
    search_count: str = ""
    search_pending: bool = False
    ai_state: dict = field(default_factory=dict)
    center: object = None
    ocr_checked_state: tuple[str, str] | None = None

    @property
    def name(self):
        return self.document.path.name if self.document.path else self.untitled_name

    def position_key(self):
        doc = self.document
        if doc.path and doc._saved_digest and not doc.dirty:
            return hashlib.sha256(os.fsencode(os.path.normcase(doc.path)) + doc._saved_digest).hexdigest()


class DocumentTabs:
    def toggle_positions(self, enabled):
        self.settings.values["remember_position"] = enabled
        if not enabled:
            self.settings.values["reading_positions"] = {}
        try:
            self.settings.save()
        except Exception as exc:
            self.error(exc)

    def remember_positions(self, sessions):
        if not self.remember_action.isChecked():
            return
        positions = self.settings.values.get("reading_positions")
        positions = dict(positions) if isinstance(positions, dict) else {}
        for session in sessions:
            key = session.position_key()
            if not key or not session.view.items_by_page:
                continue
            view = session.view
            center = session.center
            if session is self.active_session or center is None:
                center = view.mapToScene(view.viewport().rect().center())
            page = view.page_at_y(center.y())
            point = center - view.items_by_page[page].pos()
            positions.pop(key, None)
            positions[key] = [page, round(point.x(), 2), round(point.y(), 2), view.fit_mode, round(view.zoom, 5)]
        if not positions:
            return
        self.settings.values["reading_positions"] = dict(list(positions.items())[-64:])
        try:
            self.settings.save()
        except Exception as exc:
            self.status_label.setText("未能记住阅读位置：" + str(exc))

    def restore_position(self, session):
        positions = self.settings.values.get("reading_positions")
        if not self.remember_action.isChecked() or not isinstance(positions, dict):
            return
        saved = positions.get(session.position_key())
        if not isinstance(saved, list) or len(saved) != 5:
            return
        page, x, y, fit, zoom = saved
        view = session.view
        if (type(page) is not int or not 0 <= page < session.document.count or fit not in ("width", "page", None)
                or not all(type(v) in (int, float) and -1e8 < v < 1e8 for v in (x, y, zoom))):
            return
        if fit:
            view.fit_mode = fit
        else:
            view.set_zoom(zoom)
        view.goto(page)
        if fit != "page":
            item = view.items_by_page[page]
            view.centerOn(item.pos() + QPointF(min(item.size.width(), max(0, x)), min(item.size.height(), max(0, y))))

    def connect_view(self, view):
        # Hidden views can emit page/zoom signals while Qt adjusts the layout.
        # Only the active view may update shared controls or edit a document.
        def active(callback):
            return lambda *args: callback(*args) if self.view is view else None
        view.regionChosen.connect(active(self.region_chosen))
        view.textInsertRequested.connect(active(self.insert_inline_text))
        view.inlineStarted.connect(active(self.cancel_ocr))
        view.inlineFinished.connect(active(self.schedule_auto_ocr))
        view.markupChosen.connect(active(self.apply_markup))
        view.inkChosen.connect(active(lambda page, strokes: self.mutate(lambda: self.document.add_ink(page,strokes,color=(self.ink_color.redF(),self.ink_color.greenF(),self.ink_color.blueF()),width=self.ink_width))))
        view.editRequested.connect(active(self.edit_at))
        view.pageChanged.connect(active(self.page_changed))
        view.zoomChanged.connect(active(self.zoom_changed))
        view.selectionChanged.connect(active(self.selection_changed))
        view.filesDropped.connect(self.open_files)
        view.aiRequested.connect(active(self.ask_selection))
        view.commentRequested.connect(active(self.comment_selection))
        view.annotationActivated.connect(active(self.focus_annotation))
        view.message.connect(active(lambda text: self.status_label.setText(text)))

    def session_at(self, index):
        key = self.document_tabs.tabData(index) if index >= 0 else None
        return next((s for s in self.sessions if s.key == key), None)

    def tab_changed(self, index):
        session = self.session_at(index)
        if session:
            self.activate_session(session)

    def refresh_tabs(self):
        for index in range(self.document_tabs.count()):
            session = self.session_at(index)
            if session:
                self.document_tabs.setTabText(index, ("● " if session.document.dirty else "") + session.name.replace("&", "&&"))
                self.document_tabs.setTabToolTip(index, str(session.document.path or session.name))
                button = self.document_tabs.tabButton(index, QTabBar.ButtonPosition.RightSide)
                button.setToolTip("关闭 " + session.name)
        visible = len(self.sessions) > 1
        if visible != (not self.document_tabs.isHidden()):
            self.document_tabs.setVisible(visible)

    def capture_session(self):
        session = self.active_session
        if not session:
            self.general_ai_state = self.ai.take_state()
            return
        view = session.view
        session.center = view.mapToScene(view.viewport().rect().center())
        view.resize_timer.stop()
        view.scroll_timer.stop()
        # Rendered pages can be large at high DPI; keep document and selection,
        # but let inactive tabs release their disposable bitmap cache.
        view.renderer.clear()
        session.search_text = self.search_input.text()
        session.search_visible = not self.search_bar.isHidden()
        session.search_results = list(self.search_results)
        session.search_index = self.search_index
        session.search_query = self.search_query
        session.search_count = self.search_count.text()
        session.search_pending = self.search_timer.isActive() or self.search_running
        session.ai_state = self.ai.take_state()

    def activate_session(self, session):
        if session is self.active_session:
            return
        if not self.view.finish_inline_text():
            self.document_tabs.blockSignals(True)
            for index in range(self.document_tabs.count()):
                if self.session_at(index) is self.active_session: self.document_tabs.setCurrentIndex(index)
            self.document_tabs.blockSignals(False)
            return
        self.capture_session()
        self.cancel_ocr()
        self.document_epoch += 1
        self.search_generation += 1
        self.search_timer.stop()
        self.search_running = False
        self.active_session = session
        self.document = session.document if session else self.empty_document
        self.view = session.view if session else self.empty_view
        if hasattr(self,"ink_color"):
            self.view.ink_color=self.ink_color; self.view.ink_width=self.ink_width
        self.selection_text = self.view.selected_text
        self.search_results = list(session.search_results) if session else []
        self.search_index = session.search_index if session else -1
        self.search_query = session.search_query if session else ""
        self.search_input.blockSignals(True)
        self.search_input.setText(session.search_text if session else "")
        self.search_input.blockSignals(False)
        self.search_count.setText(session.search_count if session else "")
        self.search_bar.setVisible(bool(session and session.search_visible))
        if session:
            self.ai.open_document(session.document.path, session.key, session.name, session.ai_state)
        else:
            self.ai.open_document(state=self.general_ai_state)
        self.stack.setCurrentWidget(self.view if session else self.welcome)
        if session and not self.view.items_by_page:
            self.view.rebuild(False)
            self.restore_position(session)
        elif session and session.center is not None:
            self.view.centerOn(session.center)
            self.view._page_at_center()
        self.rebuild_sidebar()
        self.update_comments()
        self.update_state()
        self.page_spin.lineEdit().setModified(False)
        self.page_changed(self.view.current_page)
        self.zoom_changed(self.view.zoom)
        self.mode_actions[self.view.mode].setChecked(True)
        if self.view.mode in ("text", "image"):
            self.insert_button.setDefaultAction(self.mode_actions[self.view.mode])
        self.ai.update_preview()
        self.status_label.setText("")
        if session:
            self.document_tabs.blockSignals(True)
            for index in range(self.document_tabs.count()):
                if self.session_at(index) is session:
                    self.document_tabs.setCurrentIndex(index)
                    break
            self.document_tabs.blockSignals(False)
            if session.search_pending and session.search_text.strip():
                # A cancelled batch must restart, not jump to its partial result.
                self.search_query = ""
                self.search_timer.start()
            self.schedule_auto_ocr()
            self.view.setFocus()

    def schedule_auto_ocr(self):
        if self.auto_ocr.isChecked() and self.document.count and self.view.inline_editor is None:
            self.auto_ocr_timer.start()

    def add_document(self, document):
        if not self.view.finish_inline_text():
            document.close()
            return None
        if document.path is None:
            self.untitled_sequence += 1
        session = DocumentSession(document, PdfView(document), f"未命名 {self.untitled_sequence}.pdf")
        self.sessions.append(session)
        self.connect_view(session.view)
        session.view.selection_actions = SelectionActions(self, session.view)
        self.stack.addWidget(session.view)
        self.document_tabs.blockSignals(True)
        index = self.document_tabs.addTab(session.name)
        self.document_tabs.setTabData(index, session.key)
        close_button = icon_button("close", "关闭 " + session.name)
        close_button.setObjectName("documentClose")
        close_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close_button.setIconSize(QSize(12, 12))
        close_button.setFixedSize(22, 22)
        close_button.clicked.connect(lambda checked=False, key=session.key: self.close_tab_key(key))
        self.document_tabs.setTabButton(index, QTabBar.ButtonPosition.RightSide, close_button)
        self.document_tabs.blockSignals(False)
        previous = self.active_session
        try:
            self.activate_session(session)
        except Exception:
            try:
                self.activate_session(previous)
            finally:
                self.remove_session(index, session)
            raise
        return session

    def session_for_path(self, path):
        return next((s for s in self.sessions if s.document.matches_file(path)), None)

    def open_dialog(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "打开 PDF", "", "PDF (*.pdf)")
        self.open_files(paths)

    def open_files(self, paths):
        self.open_queue.enqueue(paths)

    def open_file(self, path, *, snapshot=None):
        existing = next((s for s in self.sessions if s.document.path == Path(path)), None)
        if existing is None and snapshot is not None:
            existing = next((s for s in self.sessions if s.document._lease
                             and s.document._lease.matches_snapshot(snapshot)), None)
        elif existing is None:
            existing = self.session_for_path(path)
        if existing:
            self.activate_session(existing)
            if self.active_session is not existing:
                return False
            try:
                if existing.document.path != Path(path) and existing.document.follow_rename(path):
                    self.ai.rebind_document(existing.document.path, existing.name)
                    existing.ai_state = self.ai.snapshot()
                    self.update_state()
                return True
            except Exception as exc:
                self.error(exc)
                return False
        document = PdfDocument()
        try:
            password = ""
            while True:
                try:
                    if snapshot is None:
                        document.open(path, password)
                    else:
                        document.open_snapshot(snapshot, password)
                    break
                except PasswordRequired:
                    password, ok = QInputDialog.getText(self, "PDF 密码", f"{Path(path).name}\n输入打开密码：", QLineEdit.EchoMode.Password)
                    if not ok:
                        document.close()
                        return False
            if self.add_document(document) is None:
                return False
            if document.doc.get_sigflags() > 0:
                QMessageBox.information(self, "文档含有签名字段", "修改并保存此文件可能使已有证书签名失效。建议另存副本。")
            return True
        except Exception as exc:
            if not any(s.document is document for s in self.sessions):
                document.close()
            self.error(exc)
            return False

    def new_document(self):
        document = PdfDocument()
        document.new()
        self.add_document(document)

    def cycle_document(self, delta):
        if self.document_tabs.count() > 1:
            self.document_tabs.setCurrentIndex((self.document_tabs.currentIndex() + delta) % self.document_tabs.count())

    def close_tab_key(self, key):
        for index in range(self.document_tabs.count()):
            if self.document_tabs.tabData(index) == key:
                self.close_document(index)
                break

    def confirm_unsaved(self, session=None):
        session = session or self.active_session
        if session and not session.view.finish_inline_text(): return False
        if not session or not session.document.dirty:
            return True
        answer = QMessageBox.question(self, "保存更改", f"“{session.name}”有未保存的更改。要保存后关闭吗？",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save)
        if answer == QMessageBox.StandardButton.Save:
            return self.save_session(session)
        return answer == QMessageBox.StandardButton.Discard

    def close_document(self, index=None):
        session = self.active_session if index is None else self.session_at(index)
        if not session:
            return False
        if session is self.active_session:
            # A modal Save dialog pumps events too. Stop OCR before asking so
            # it cannot dirty this document after the user chooses Save.
            self.document_epoch += 1
            self.cancel_ocr()
        if not self.confirm_unsaved(session):
            if session is self.active_session:
                self.schedule_auto_ocr()
            return False
        if session is self.active_session:
            self.capture_session()
        if not self.ai.persist_state(session.ai_state):
            if not self.ai.confirm_history_loss():
                return False
        if session is self.active_session:
            self.ai.conversation_id = session.ai_state.get("conversation_id")
            self.ai.revision = session.ai_state.get("revision", 0)
        self.remember_positions([session])
        index = next(i for i in range(self.document_tabs.count()) if self.session_at(i) is session)
        if session is self.active_session:
            replacement = self.session_at(index - 1) if index else self.session_at(index + 1)
            self.activate_session(replacement)
        self.remove_session(index, session)
        return True

    def remove_session(self, index, session):
        self.document_tabs.blockSignals(True)
        self.document_tabs.removeTab(index)
        self.document_tabs.blockSignals(False)
        self.sessions.remove(session)
        self.stack.removeWidget(session.view)
        session.view.resize_timer.stop()
        session.view.scroll_timer.stop()
        session.view.renderer.clear(); session.view.text_cache.clear()
        session.ai_state.clear()
        session.view.deleteLater()
        session.document.close()
        self.refresh_tabs()
        self.update_state()

    def save(self, save_as=False):
        return self.save_session(self.active_session, save_as) if self.active_session else False

    def save_session(self, session, save_as=False):
        if not session.view.finish_inline_text(): return False
        document = session.document
        path = document.path
        suggested = path or session.name
        while True:
            if save_as or path is None:
                path = choose_output_file(self, "保存 PDF", suggested, "PDF (*.pdf)", ".pdf")
                if path is None:
                    return False
            try:
                other = self.session_for_path(path)
                if other and other is not session:
                    raise PdfError("该文件已在另一个标签中打开，请选择其他文件名。")
                document.save(path)
                break
            except FileConflict as exc:
                dialog = QMessageBox(QMessageBox.Icon.Warning, "保存冲突", f"{exc}\n当前编辑已保留，可以另存为副本。",
                                     QMessageBox.StandardButton.Cancel, self)
                copy_button = dialog.addButton("另存副本…", QMessageBox.ButtonRole.AcceptRole)
                dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
                dialog.setEscapeButton(QMessageBox.StandardButton.Cancel)
                dialog.exec()
                save_copy = dialog.clickedButton() is copy_button
                dialog.deleteLater()
                if not save_copy:
                    return False
                suggested = path.with_name(path.stem + " - 副本.pdf")
                save_as = True
            except Exception as exc:
                self.error(exc)
                return False
        try:
            if session is self.active_session:
                self.ai.rebind_document(document.path, session.name)
                session.ai_state = self.ai.snapshot()
            elif session.ai_state:
                state = session.ai_state
                if state.get("document_key") != document_key(document.path):
                    state.update(conversation_id=None, revision=0, document_key=document_key(document.path))
                state["document_name"] = session.name
                state["document_path"] = str(document.path)
                self.ai.persist_state(state)
            self.update_state()
            if session is self.active_session:
                self.status_label.setText("已保存并验证：" + str(path))
            return True
        except Exception as exc:
            self.error(exc)
            return False
