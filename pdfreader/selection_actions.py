import pymupdf as fitz
from PySide6.QtCore import QEvent, QPointF, QSize, Qt, QTimer
from PySide6.QtWidgets import QFrame, QHBoxLayout

from .icons import icon, icon_button


class SelectionActions(QFrame):
    def __init__(self, window, view):
        super().__init__(view.viewport())
        self.reader = window
        self.view = view
        self.setObjectName("selectionActions")
        self.setCursor(Qt.CursorShape.ArrowCursor)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 3, 4, 3)
        layout.setSpacing(1)

        def button(name, label, action):
            item = icon_button(name, label)
            item.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            item.setIconSize(QSize(17, 17))
            item.setFixedSize(30, 30)
            item.clicked.connect(self.dismiss)
            item.clicked.connect(action)
            layout.addWidget(item)
            return item

        self.copy = button("copy", "复制所选文字", view.copy_selection)
        self.highlight = button("highlight", "高亮所选文字", window.mode_actions["highlight"].trigger)
        self.comment = button("comment", "注释所选文字", window.mode_actions["comment"].trigger)
        self.ask = button("ai", "将选区带入 AI 对话，发送前可调整范围", window.ask_selection)
        self.ask.setObjectName("askSelection")
        self.ask.setIcon(icon("ai", "#326ad5"))
        self.ask.setText("问 AI")
        self.ask.setFixedWidth(69)
        self.ask.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.delay = QTimer(self, interval=55, singleShot=True)
        self.delay.timeout.connect(self.present)
        view.selectionChanged.connect(self.selection_changed)
        view.viewport().installEventFilter(self)
        view.horizontalScrollBar().valueChanged.connect(self.dismiss)
        view.verticalScrollBar().valueChanged.connect(self.dismiss)
        view.zoomChanged.connect(self.dismiss)
        self.hide()

    def selection_changed(self, text):
        if not self.view.text_boxes:
            self.dismiss()

    def dismiss(self):
        self.delay.stop()
        self.hide()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.Resize, QEvent.Type.Hide, QEvent.Type.Wheel):
            self.dismiss()
        elif (event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton
              and self.view.mode == "select" and self.view.text_anchor is not None):
            self.delay.start()
        return super().eventFilter(watched, event)

    def present(self):
        view = self.view
        if (self.reader.view is not view or not view.isVisible() or view.mode != "select"
                or not view.text_boxes or view.dragging_text or view.inline_editor):
            return
        can_copy = bool(view.selected_text)
        can_mark = self.reader.mode_actions["highlight"].isEnabled()
        if not (can_copy or can_mark):
            return
        self.copy.setVisible(can_copy)
        self.ask.setVisible(can_copy)
        self.comment.setVisible(can_mark)
        self.highlight.setVisible(can_mark)
        self.highlight.setIcon(self.reader.mode_actions["highlight"].icon())
        self.adjustSize()
        forward = view.text_focus >= view.text_anchor
        number = next(reversed(view.text_boxes)) if forward else next(iter(view.text_boxes))
        boxes = view.text_boxes[number]
        rotation = view.document.doc[number].rotation_matrix
        edge = fitz.Rect(boxes[-1 if forward else 0]) * rotation
        origin = view.items_by_page[number].pos()
        top = view.mapFromScene(origin + QPointF(edge.x0, edge.y0))
        bottom = view.mapFromScene(origin + QPointF(edge.x1, edge.y1))
        bounds = view.viewport().rect().adjusted(6, 6, -6, -6)
        x = (top.x() + bottom.x() - self.width()) // 2
        above, below = top.y() - self.height() - 8, bottom.y() + 8
        y = below if forward else above
        if y < bounds.top():
            y = below
        if y + self.height() > bounds.bottom():
            y = above
        self.move(max(6, min(x, bounds.right() - self.width())), max(6, min(y, bounds.bottom() - self.height())))
        self.show()
        self.raise_()
