"""Native, offline Markdown rendering. No WebEngine, scripts or remote images."""
import html
import re
from collections import OrderedDict
import sys
from PySide6.QtCore import QByteArray
from PySide6.QtGui import QFont, QTextBlockFormat, QTextCharFormat, QTextCursor, QTextDocument
from PySide6.QtWidgets import QTextBrowser


CHAT_FONT = "PingFang SC" if sys.platform == "darwin" else "Microsoft YaHei UI"
CODE_FONT = "Menlo" if sys.platform == "darwin" else "Consolas"


class PrivateDocument(QTextDocument):
    def loadResource(self, resource_type, name):
        # Markdown must not read files, contact URLs, or load tracking pixels.
        return QByteArray()


MARKDOWN_CACHE_BYTES=8*1024*1024
_markdown_cache=OrderedDict()


def markdown_html(text):
    if text in _markdown_cache:
        _markdown_cache.move_to_end(text)
        return _markdown_cache[text][0]
    result=_render_markdown(text)
    cost=sys.getsizeof(text)+sys.getsizeof(result)
    if cost<=MARKDOWN_CACHE_BYTES:
        _markdown_cache[text]=(result,cost)
        while len(_markdown_cache)>32 or sum(item[1] for item in _markdown_cache.values())>MARKDOWN_CACHE_BYTES:
            _markdown_cache.popitem(last=False)
    return result


def _render_markdown(text):
    document = PrivateDocument()
    document.setDefaultFont(QFont(CHAT_FONT, 10))
    document.setMarkdown(text, QTextDocument.MarkdownFeature.MarkdownDialectGitHub |
                         QTextDocument.MarkdownFeature.MarkdownNoHTML)
    body = re.search(r"<body[^>]*>(.*)</body>", document.toHtml(), re.S)
    rendered = body.group(1) if body else html.escape(text)
    rendered = rendered.replace("font-family:'monospace'", f"font-family:'{CODE_FONT}'")
    rendered = rendered.replace("margin-top:6px", "margin-top:8px").replace("margin-bottom:6px", "margin-bottom:10px")
    rendered = rendered.replace('border-collapse:collapse;', 'border-collapse:collapse; border:1px solid #dfe5ee;')
    # Only the reader may create internal links for page jumps and attachments.
    rendered = re.sub(r'<a href="(?!https?://)[^"]*">', '<a>', rendered, flags=re.I)
    return re.sub(r"<img\b[^>]*>", '<span style="color:#8a929e">[图片已省略]</span>', rendered)


_PAGE_REFERENCE = re.compile(
    r"""<(?P<tag>a|pre|code)\b[^>]*>.*?</(?P=tag)>|<span [^>]*font-family:[^>]*>.*?</span>|<[^>]+>"""
    r"""|第[ \t\xa0]*(?P<cn>[1-9][0-9]{0,5})[ \t\xa0]*页|\b(?:page\s+|p\.\s*)(?P<en>[1-9][0-9]{0,5})\b""",
    re.I | re.S,
)


def answer_html(text, pages, *, streaming=False):
    rendered = _render_markdown(text) if streaming else markdown_html(text)
    if not pages:
        return rendered

    def link(match):
        page = match['cn'] or match['en']
        if not page or int(page) > pages:
            return match[0]
        return f'<a href="pdfpage:{page}" style="color:#326ad5;text-decoration:underline">{match[0]}</a>'

    return _PAGE_REFERENCE.sub(link, rendered)


def _settled_end(text):
    if len(text) < 1500:
        return 0
    fence, boundary, end = '', 0, 0
    for line in text.splitlines(keepends=True):
        end += len(line)
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ''
        elif stripped.startswith(('```', '~~~')):
            fence = stripped[:len(stripped) - len(stripped.lstrip(stripped[0]))]
        elif not stripped and line.endswith('\n'):
            boundary = end
    return boundary


class ChatView(QTextBrowser):
    def __init__(self):
        super().__init__()
        self._settled = self._plain_end = 0
        self.setDocument(PrivateDocument(self))
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setObjectName("chat")
        self.document().setDocumentMargin(6)
        self.document().setUndoRedoEnabled(False)

    def current_selection(self):
        cursor = self.textCursor()
        if cursor.hasSelection():
            return cursor.anchor(), cursor.position(), cursor.selectedText()

    def restore_selection(self, selection):
        if not selection:
            return
        anchor, position, text = selection
        if max(anchor, position) >= self.document().characterCount():
            return
        cursor = QTextCursor(self.document())
        cursor.setPosition(anchor)
        cursor.setPosition(position, QTextCursor.MoveMode.KeepAnchor)
        if cursor.selectedText() == text:
            self.setTextCursor(cursor)

    def begin_answer(self):
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
        self._answer_anchor = cursor.position()
        self._settled = self._plain_end = 0
        cursor.insertHtml('<span style="color:#8994a5">正在思考…</span>')

    def finish_paragraphs(self, text, pages):
        if not self._settled or self._plain_end or len(text) - self._settled > 8192:
            return False
        if re.search(r"(?m)^(?:[ \t]|[#>*+~-]|\d+[.)]\s)|[|\[\]<>]|```", text):
            return False
        self.stream_answer(text, pages)
        self._settled = 0
        return True

    def stream_answer(self, text, pages):
        bar = self.verticalScrollBar()
        position = bar.value()
        selection = self.current_selection()
        follow = bar.maximum() - position < 24 and not selection
        restore = selection and max(selection[:2]) > self._answer_anchor
        cursor = QTextCursor(self.document())
        cursor.beginEditBlock()
        try:
            if self._plain_end:
                cursor.movePosition(QTextCursor.MoveOperation.End)
                cursor.insertText(text[self._plain_end:])
                self._plain_end = len(text)
                return
            cursor.setPosition(self._answer_anchor)
            cursor.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            tail = text[self._settled:]
            end = _settled_end(tail)
            if end:
                cursor.insertHtml(answer_html(tail[:end], pages, streaming=True))
                cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
                self._answer_anchor = cursor.position()
                self._settled += end
                tail = tail[end:]
            # Long unbroken paragraphs or code blocks stay incremental until the final Markdown pass.
            if len(tail) > 8192:
                cursor.insertText(tail)
                self._plain_end = len(text)
            elif tail:
                cursor.insertHtml(answer_html(tail, pages, streaming=True))
        finally:
            cursor.endEditBlock()
            if restore:
                self.restore_selection(selection)
            bar.setValue(bar.maximum() if follow else position)
