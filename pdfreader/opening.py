from collections import deque
from concurrent.futures import Future
from pathlib import Path
from threading import BoundedSemaphore, Event, Thread

from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtWidgets import QApplication, QToolButton

from .icons import icon
from .pdf_files import read_pdf


def _read(path, result, cancelled, slots):
    try:
        result.set_result(read_pdf(path, cancelled))
    except Exception as exc:
        result.set_exception(exc)
    finally:
        slots.release()


class OpenQueue(QToolButton):
    def __init__(self, window):
        super().__init__(window.stack)
        self.reader = window
        self.pending = deque()
        self.current = None
        self.result = None
        self.cancelled = None
        self.slots = BoundedSemaphore(2)
        self.poll = QTimer(self, interval=16)
        self.poll.timeout.connect(self.finish)
        self.delay = QTimer(self, interval=220, singleShot=True)
        self.delay.timeout.connect(self.show_pending)
        self.setObjectName("openProgress")
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.setIcon(icon("close"))
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setToolTip("取消打开当前文件")
        self.clicked.connect(self.cancel)
        window.stack.installEventFilter(self)
        self.hide()

    def enqueue(self, paths, on_open=None):
        for path in paths:
            entry = (Path(path), on_open)
            if entry != self.current and entry not in self.pending:
                self.pending.append(entry)
        if self.current is None:
            self.advance()

    def advance(self):
        self.current = self.pending.popleft() if self.pending else None
        if self.current is None:
            return
        path, _ = self.current
        if any(s.document.path == path for s in self.reader.sessions):
            self.result = Future()
            self.result.set_result(None)
        else:
            self.try_start()
            self.delay.start()
        self.poll.start()

    def try_start(self):
        if not self.slots.acquire(blocking=False):
            return
        self.result = Future()
        self.cancelled = Event()
        try:
            Thread(target=_read, args=(self.current[0], self.result, self.cancelled, self.slots), daemon=True).start()
        except Exception as exc:
            self.slots.release()
            self.result.set_exception(exc)

    def show_pending(self):
        if self.current is None:
            return
        anchor = self.parentWidget()
        name = self.fontMetrics().elidedText(self.current[0].name, Qt.TextElideMode.ElideMiddle,
                                             max(60, min(320, anchor.width() - 135)))
        self.setText("正在打开 " + name.replace("&", "&&"))
        self.adjustSize()
        self.move((anchor.width() - self.width()) // 2, 14)
        self.show()
        self.raise_()

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize and self.isVisible():
            self.show_pending()
        return super().eventFilter(watched, event)

    def finish(self):
        if self.current is None:
            return
        if self.result is None:
            self.try_start()
            return
        if not self.result.done() or QApplication.activeModalWidget():
            return
        self.poll.stop()
        self.delay.stop()
        self.hide()
        path, callback = self.current
        try:
            snapshot = self.result.result()
            if snapshot is None and not any(s.document.path == path for s in self.reader.sessions):
                self.pending.appendleft(self.current)
            elif self.reader.open_file(path, snapshot=snapshot) and callback:
                callback()
        except Exception as exc:
            self.reader.error(exc)
        finally:
            self.cancelled = None
            self.result = None
            self.advance()

    def cancel(self):
        self.poll.stop()
        self.delay.stop()
        self.hide()
        if self.cancelled is not None:
            self.cancelled.set()
            self.cancelled = None
        self.result = None
        self.advance()

    def shutdown(self):
        self.pending.clear()
        self.cancel()
