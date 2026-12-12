"""PDF operations. All access in the GUI process stays on the GUI thread.

OCR uses a separate process: MuPDF must not be used concurrently in threads.
Coordinates exposed here are unrotated PDF points, relative to the page crop.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO
import os
import math
import tempfile
import uuid

import pymupdf as fitz
from .text_edit import capture_region, replacement_plan, write_replacement, TextEditError
from .paths import canonical_document_path, same_document_path
from .pdf_files import PdfError, OpenFileLease, file_digest, read_pdf, verified_file, write_pdf


class PasswordRequired(PdfError):
    pass


@dataclass
class HistoryEntry:
    file: BinaryIO
    size: int
    state: str
    label: str
    annotation_pages: frozenset[int] | None


class PdfDocument:
    HISTORY_LIMIT = 20
    HISTORY_BYTES = 192 * 1024 * 1024

    def __init__(self):
        self.doc = None
        self.path = None
        self._lease = None
        self._saved_digest = None
        self.password = ""
        self.state = ""
        self.saved_state = ""
        self.revision = 0
        self.undo_stack = []
        self.redo_stack = []
        self.changed_annotation_pages = None

    @property
    def dirty(self):
        return self.doc is not None and self.state != self.saved_state

    @property
    def count(self):
        return len(self.doc) if self.doc is not None else 0

    def _load(self, data, password=None):
        result = fitz.open(stream=data, filetype="pdf")
        if result.needs_pass and not result.authenticate(self.password if password is None else password):
            result.close()
            raise PasswordRequired("此 PDF 需要正确的密码。")
        if not len(result):
            result.close()
            raise PdfError("PDF 中没有可显示的页面。")
        return result

    def open(self, path, password=""):
        self.open_snapshot(read_pdf(path), password)

    def open_snapshot(self, snapshot, password=""):
        path = snapshot.path
        lease = OpenFileLease.acquire(path, snapshot.stat, self._lease)
        try:
            snapshot.check_current()
            document = self._load(snapshot.data, password)
        except BaseException:
            lease.release(self._lease)
            raise
        if self.doc is not None:
            self.doc.close()
        self._bind_file(lease, snapshot.digest)
        self.doc = document
        self.path = path
        self.password = password
        self.state = uuid.uuid4().hex
        self.saved_state = self.state
        self.revision += 1
        self._clear_history()

    def _bind_file(self, lease, digest):
        if self._lease is not None:
            self._lease.release(lease)
        self._lease = lease
        self._saved_digest = digest

    def owns_file(self, path):
        if self._lease is None:
            return False
        try:
            return self._lease.owns_identity(Path(path).stat())
        except OSError:
            return False

    def matches_file(self, path):
        return self.path is not None and (canonical_document_path(self.path) == canonical_document_path(path)
                                          or self.owns_file(path))

    def follow_rename(self, path):
        target = Path(path).resolve()
        if self.path == target or self.owns_file(self.path):
            return False
        stat = target.stat()
        if not self._lease.owns_identity(stat):
            return False
        # Retain the digest of the opened revision. A sync edit made while
        # renaming must still trigger a conflict on the next save.
        lease = OpenFileLease.acquire(target, stat, self._lease)
        self._bind_file(lease, self._saved_digest)
        self.path = target
        return True

    def new(self):
        if self.doc is not None:
            self.doc.close()
        self.doc = fitz.open()
        self.doc.new_page()
        self._bind_file(None, None)
        self.path = None
        self.password = ""
        self.state = uuid.uuid4().hex
        self.saved_state = ""
        self.revision += 1
        self._clear_history()

    def snapshot(self):
        return self.doc.tobytes(encryption=fitz.PDF_ENCRYPT_KEEP)

    def _clear_history(self):
        for stack in (self.undo_stack, self.redo_stack):
            for entry in stack:
                entry.file.close()
            stack.clear()
        self.changed_annotation_pages = None

    def _history_entry(self, label, pages):
        source = self.doc.stream
        if (pages is not None and not self.password and isinstance(source, bytes)
                and 0 < len(source) <= self.HISTORY_BYTES and not self.doc.is_dirty
                and not self.doc.metadata.get("encryption") and not self.doc.is_repaired):
            return HistoryEntry(BytesIO(source), len(source), self.state, label, pages)
        # The OS removes a rolled-over temporary file when its handle closes.
        file = tempfile.SpooledTemporaryFile(max_size=self.HISTORY_BYTES, mode="w+b")
        try:
            if len(source or b"") > self.HISTORY_BYTES:
                file.rollover()
            # PyMuPDF treats objects exposing .name as paths. Supply only the
            # stream methods so that it writes to our existing private handle.
            output = SimpleNamespace(write=file.write, seek=file.seek,
                                     tell=file.tell, truncate=file.truncate)
            self.doc.save(output, encryption=fitz.PDF_ENCRYPT_KEEP)
            return HistoryEntry(file, file.seek(0, os.SEEK_END), self.state, label, pages)
        except BaseException:
            file.close()
            raise

    def _remember(self, stack, entry):
        stack.append(entry)
        stacks = (self.undo_stack, self.redo_stack)
        total = sum(item.size for history in stacks for item in history)
        while sum(map(len, stacks)) > self.HISTORY_LIMIT or total > self.HISTORY_BYTES:
            # Preserve the immediate reverse operation even if it alone is
            # larger than the entire memory budget. Its data is already on disk.
            candidates = [h for h in stacks if len(h) > (1 if h is stack else 0)]
            if not candidates:
                break
            oldest = max(candidates, key=len).pop(0)
            total -= oldest.size
            oldest.file.close()

    def _restore(self, entry):
        entry.file.seek(0)
        loaded = self._load(entry.file.read())
        self.doc.close()
        self.doc = loaded
        self.state = entry.state
        self.changed_annotation_pages = entry.annotation_pages
        self.revision += 1

    def require_permission(self, annotation=False, form=False):
        flag = (fitz.PDF_PERM_FORM | fitz.PDF_PERM_ANNOTATE) if form else fitz.PDF_PERM_ANNOTATE if annotation else fitz.PDF_PERM_MODIFY
        if not (self.doc.permissions & flag):
            raise PdfError("此 PDF 的权限限制了这项操作，请使用有编辑权限的副本。")

    @contextmanager
    def change(self, label, annotation=False, annotation_pages=None, form=False):
        self.require_permission(annotation, form)
        pages = None if annotation_pages is None else frozenset(annotation_pages)
        before = self._history_entry(label, pages)
        try:
            yield
        except Exception as edit_error:
            try:
                self._restore(before)
            except Exception as restore_error:
                before.annotation_pages = None
                self._record_change(before)
                raise PdfError(
                    f"编辑失败（{edit_error}），恢复编辑前的内容也失败了（{restore_error}）。"
                    "文档可能只修改了一部分，已标记为未保存。请先尝试撤销，或另存为副本检查。"
                ) from restore_error
            before.file.close()
            raise
        self._record_change(before)

    def _record_change(self, before):
        self.changed_annotation_pages = before.annotation_pages
        self.state = uuid.uuid4().hex
        self.revision += 1
        for entry in self.redo_stack:
            entry.file.close()
        self.redo_stack.clear()
        self._remember(self.undo_stack, before)

    def _step_history(self, source, destination):
        if not source:
            return False
        target = source[-1]
        current = self._history_entry(target.label, target.annotation_pages)
        try:
            self._restore(target)
        except BaseException:
            current.file.close()
            raise
        source.pop().file.close()
        self._remember(destination, current)
        return True

    def undo(self):
        return self._step_history(self.undo_stack, self.redo_stack)

    def redo(self):
        return self._step_history(self.redo_stack, self.undo_stack)

    def save(self, destination=None):
        target = Path(destination or self.path or "").resolve()
        if target.is_dir():
            raise PdfError("请选择 PDF 文件名。")
        # Every editor operation records a history state. MuPDF keeps its own
        # dirty flag set even after successfully saving a stream-backed PDF.
        clean = self.path is not None and not self.dirty
        if clean and (target == self.path or self.owns_file(target)):
            lease = verified_file(target, self._saved_digest, self._lease)
            self._bind_file(lease, self._saved_digest)
            self.path = target
            return
        expected = self._saved_digest if self.matches_file(target) else file_digest(target)
        clean_source = (self.path, self._saved_digest) if clean and self.path else None
        digest, lease = write_pdf(self.doc, target, expected, owner=self._lease, keep_open=True,
                                  password=self.password, clean_source=clean_source)
        self._bind_file(lease, digest)
        self.path = target
        self.saved_state = self.state

    def page_text(self, page):
        if not (self.doc.permissions & fitz.PDF_PERM_COPY):
            raise PdfError("此 PDF 禁止提取文字。")
        return self.doc[page].get_text(sort=True)

    def words(self, page, rect=None):
        words = self.doc[page].get_text("words", sort=True)
        if rect is not None:
            rect = fitz.Rect(rect)
            words = [w for w in words if rect.contains(fitz.Rect(w[:4]).tl + (fitz.Rect(w[:4]).br - fitz.Rect(w[:4]).tl) / 2)]
        return words

    def selection_text(self, page, rect):
        if not (self.doc.permissions & fitz.PDF_PERM_COPY):
            return ""
        return "\n".join(text for _, text in self.selection_parts(page, rect))

    def selection_parts(self, page, rect):
        # Glyph selection supports Chinese text without spaces and partial words.
        region = fitz.Rect(rect)
        parts = []
        for block in self.doc[page].get_text("rawdict", sort=True)["blocks"]:
            for line in block.get("lines", []):
                chars = []
                bounds = None
                for span in line["spans"]:
                    for char in span["chars"]:
                        box = fitz.Rect(char["bbox"])
                        center = (box.tl + box.br) / 2
                        if region.contains(center):
                            chars.append(char["c"])
                            bounds = box if bounds is None else bounds | box
                if chars and "".join(chars).strip():
                    parts.append((bounds, "".join(chars)))
        return parts

    def text_block_at(self, page, point):
        p = self.doc[page]
        blocks = p.get_text("blocks")
        lines = [line for block in p.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)["blocks"] for line in block.get("lines", [])]
        for line in lines:
            if fitz.Rect(line["bbox"]).contains(fitz.Point(point)):
                box = fitz.Rect(line["bbox"])
                text = "".join(s["text"] for s in line["spans"])
                if capture_region(p, box).invisible:
                    return box, text
                # A text block's bbox ends at its final glyph, not its editing
                # margin. Allow longer words in available whitespace, stopping
                # before adjacent columns, images, rules and enclosing panels.
                right = (p.rect * p.derotation_matrix).x1 - 16
                obstacles = [fitz.Rect(other["bbox"]) for other in lines if other is not line]
                obstacles.extend(fitz.Rect(b[:4]) for b in blocks if b[6] != 0)
                drawings = [fitz.Rect(d["rect"]) for d in p.get_drawings()]
                for other in obstacles + drawings:
                    if other.y0 < box.y1 and other.y1 > box.y0 and other.x0 >= box.x1 - .5:
                        right = min(right, other.x0 - 4)
                for panel in drawings:
                    if panel.contains(box) and panel.x1 > box.x1 + 5:
                        right = min(right, panel.x1 - 5)
                box.x1 = max(box.x1, right)
                return box, text
        return None

    def paragraph_at(self,page,point):
        p=self.doc[page]
        found=self.text_block_at(page,point)
        if not found: return None
        region=self.text_region(page,found[0])
        if region.invisible: return region
        all_lines=[line for block in p.get_text("dict",flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)["blocks"]
                   for line in block.get("lines",[]) if line.get("spans")]
        selected=next((line for line in all_lines if fitz.Rect(line["bbox"]).contains(fitz.Point(point))),None)
        if not selected: return region
        box=fitz.Rect(selected["bbox"]); size=selected["spans"][0]["size"]
        direction=tuple(selected.get("dir",(1,0)))
        lines=[line for line in all_lines if abs(line["bbox"][0]-box.x0)<4
               and abs(line["spans"][0]["size"]-size)<1 and tuple(line.get("dir",(1,0)))==direction]
        lines.sort(key=lambda line:line["bbox"][1])
        index=next(i for i,line in enumerate(lines) if line is selected)
        first=last=index
        def adjacent(a,b):
            x,y=fitz.Rect(a["bbox"]),fitz.Rect(b["bbox"])
            return 0<y.y0-x.y0<max(x.height,y.height)*1.65
        while first>0 and adjacent(lines[first-1],lines[first]): first-=1
        while last+1<len(lines) and adjacent(lines[last],lines[last+1]): last+=1
        if first!=last:
            box=fitz.Rect(lines[first]["bbox"])
            for line in lines[first+1:last+1]: box|=fitz.Rect(line["bbox"])
            right=found[0].x1
            selected_ids={id(line) for line in lines[first:last+1]}
            for line in all_lines:
                other=fitz.Rect(line["bbox"])
                if id(line) not in selected_ids and other.y0<box.y1 and other.y1>box.y0 and other.x0>=box.x1-.5:
                    right=min(right,other.x0-4)
            box.x1=max(box.x1,right)
            region=self.text_region(page,box)
        return region

    def edit_text_box(self,page,region,text,fontname=None,size=None,color=None,styles=None,offset=(0,0)):
        from .text_edit import reflow_replacement,editing_bounds
        if text==region.text and fontname is None and size is None and color is None and styles is None: return
        p=self.doc[page]
        try:
            if fontname is None or styles is not None:
                plan,fonts=reflow_replacement(p,region,text,size,color,styles)
                if offset!=(0,0):
                    delta=fitz.Point(offset)
                    moved=[]; bounds=p.rect*p.derotation_matrix
                    for point,char,style,name,rotation in plan:
                        point=point+delta
                        angle=math.radians(rotation)
                        direction=fitz.Point(math.cos(angle),-math.sin(angle))
                        advance=fonts[style.font].font.glyph_advance(ord(char))*style.size
                        corners=[point+fitz.Point(direction.x*x-direction.y*y,direction.y*x+direction.x*y)
                                 for x in (0,advance) for y in (-style.ascender*style.size,-style.descender*style.size)]
                        box=fitz.Rect(min(x.x for x in corners),min(x.y for x in corners),max(x.x for x in corners),max(x.y for x in corners))
                        if not char.isspace() and not bounds.contains(box): raise TextEditError("移动后的文字超出页面，请将文字框移回页内。")
                        moved.append((point,char,style,name,rotation))
                    plan=moved
                with self.change("编辑文字"): write_replacement(p,region,plan,fonts)
            else:
                from .text_layout import layout_text,write_layout
                bounds=editing_bounds(p,region)
                chosen_size=size or region.primary_style.size
                chosen_color=tuple(((color if color is not None else region.primary_style.color)>>shift & 255)/255 for shift in (16,8,0))
                layout=layout_text(text,chosen_size,fontname,bounds.width,min_width=bounds.width)
                if layout.height>bounds.height+.01: raise TextEditError("文字超出可用区域，请减少内容或调整字号。")
                with self.change("编辑文字"):
                    write_replacement(p,region,[],{})
                    if text.strip(): write_layout(p,bounds.tl,layout,chosen_size,chosen_color)
        except (TextEditError,ValueError) as exc: raise PdfError(str(exc)) from exc

    def text_region(self, page, rect):
        return capture_region(self.doc[page], rect)

    def replace_text(self, page, region, text):
        if text == region.text:
            return
        try:
            plan, fonts = replacement_plan(self.doc[page], region, text)
            with self.change("编辑文字"):
                write_replacement(self.doc[page], region, plan, fonts)
        except TextEditError as exc:
            raise PdfError(str(exc)) from exc

    def add_markup(self, page, rect, kind="highlight", color=(1, .79, .14)):
        boxes = [tuple(box) for box, text in self.selection_parts(page, rect)]
        self.add_markup_ranges({page: boxes}, kind, color)

    def add_markup_ranges(self, groups, kind="highlight", color=(1, .79, .14), content=""):
        if not any(groups.values()):
            raise PdfError("选区中没有文字。扫描页请先完成 OCR。")
        with self.change("文字标记", annotation=True, annotation_pages=(int(n) for n, boxes in groups.items() if boxes)):
            for number, boxes in groups.items():
                if not boxes:
                    continue
                p = self.doc[int(number)]
                create = {"highlight": p.add_highlight_annot, "underline": p.add_underline_annot,
                          "strike": p.add_strikeout_annot}[kind]
                annot = create([fitz.Rect(box).quad for box in boxes])
                annot.set_colors(stroke=color)
                if kind == "highlight":
                    annot.set_opacity(.45)
                quote = "\n".join(self.selection_text(int(number), box) for box in boxes)
                annot.set_info(title="我" if content else "PDF Reader", content=content,
                               subject="文字注释" if content else {"highlight": "高亮", "underline": "下划线", "strike": "删除线"}[kind])
                self.doc.xref_set_key(annot.xref, "PRQuote", fitz.get_pdf_str(quote))
                annot.update()

    def add_comment(self, page, point, text):
        with self.change("添加评论", annotation=True, annotation_pages=(page,)):
            p = self.doc[page]
            a = p.add_text_annot(point, text, icon="Comment")
            a.set_info(title="我", subject="评论")
            a.update()

    def annotations(self, page=None):
        result = []
        for p in (self.doc if page is None else (self.doc[page],)):
            for a in p.annots() or []:
                kind, quote = self.doc.xref_get_key(a.xref, "PRQuote")
                vertices = a.vertices or []
                marked_boxes = [tuple(fitz.Quad(vertices[i:i + 4]).rect) for i in range(0, len(vertices), 4)] if a.type[1] in ("Highlight", "Underline", "StrikeOut") else []
                result.append({"page": p.number, "xref": a.xref, "type": a.type[1],
                               "rect": tuple(a.rect), "text": a.info.get("content", ""),
                               "marked_boxes": marked_boxes,
                               "quote": quote if kind == "string" else "",
                               "author": a.info.get("title", ""), "subject": a.info.get("subject", "")})
        return result

    def edit_comment(self, page, xref, text):
        with self.change("修改评论", annotation=True, annotation_pages=(page,)):
            p = self.doc[page]
            a = p.load_annot(xref)
            a.set_info(content=text)
            a.update()

    def delete_annotation(self, page, xref):
        with self.change("删除批注", annotation=True, annotation_pages=(page,)):
            p = self.doc[page]
            p.delete_annot(p.load_annot(xref))

    @staticmethod
    def _font(text):
        return "china-s" if any(ord(c) > 255 for c in text) else "helv"

    def add_text(self, page, rect, text, size=12, replace=False, raster_replace=False, color=(.08, .12, .18), fontname=None):
        if not text.strip() and not replace:
            return
        with self.change("编辑文字" if replace else "添加文字"):
            p = self.doc[page]
            box = fitz.Rect(rect)
            if fontname and fontname.startswith("library:"):
                from .text_layout import layout_text, write_layout
                layout=layout_text(text,size,fontname,box.width,min_width=box.width)
                if layout.height>box.height+.01:
                    raise PdfError("文字超出选框。请调整字号、文字或选框。")
                if replace:
                    if any(a.type[0]==fitz.PDF_ANNOT_REDACT for a in (p.annots() or [])):
                        raise PdfError("本页含有尚未应用的遮盖标记，请先处理。")
                    p.add_redact_annot(box,fill=(1,1,1) if raster_replace else False)
                    p.apply_redactions(images=2 if raster_replace else 0,graphics=0,text=0)
                write_layout(p,box.tl,layout,size,color)
                return
            font = fontname or self._font(text)
            face = fitz.Font(font)
            if any(not c.isspace() and not face.has_glyph(ord(c), fallback=False) for c in text):
                raise PdfError("所选字体不包含部分字符。中文可选择“自动（中英文）”。")
            # Validate fitting before touching the actual page.
            trial = fitz.open()
            test = trial.new_page(width=p.cropbox.width, height=p.cropbox.height)
            remaining = test.insert_textbox(box, text, fontsize=size, fontname=font)
            trial.close()
            if remaining < 0:
                raise PdfError("文字超出选框，请缩小字号、减少文字或重新绘制更大的框。")
            if replace:
                if any(a.type[0] == fitz.PDF_ANNOT_REDACT for a in (p.annots() or [])):
                    raise PdfError("本页含有尚未应用的遮盖标记。请先处理这些标记，再替换文字。")
                p.add_redact_annot(box, fill=(1, 1, 1) if raster_replace else False)
                p.apply_redactions(images=2 if raster_replace else 0, graphics=0, text=0)
            p.insert_textbox(box, text, fontsize=size, fontname=font, color=color)

    def insert_text_box(self,page,point,text,size=12,fontname="library:sans-sc",color=(.08,.12,.18)):
        if not text.strip(): return
        from .text_layout import layout_text, write_layout
        p=self.doc[page]
        x,y=point
        if x<0 or y<0 or x>=p.rect.width or y>=p.rect.height:
            raise PdfError("文字框必须放在页面内。")
        layout=layout_text(text,size,fontname,p.rect.width-x)
        if y+layout.height>p.rect.height+.01:
            raise PdfError("文字已到达页面底部。请移动文字框、减少内容或调整字号；草稿已保留。")
        with self.change("添加文字"):
            write_layout(p,(x,y),layout,size,color,display_coordinates=True)
        return (x,y,x+layout.width,y+layout.height)

    def add_typed_signature(self,page,rect,text,fontname="library:handwriting",color=(.08,.16,.3)):
        from .text_layout import layout_text,write_layout,PADDING
        p=self.doc[page]; box=fitz.Rect(rect)*p.rotation_matrix
        size=min(32.,max(1.,(box.height-PADDING*2)/1.8))
        layout=layout_text(text,size,fontname,box.width,min_width=0)
        for _ in range(6):
            if layout.height<=box.height+.01 and len(layout.lines)==1: break
            size*=.75; layout=layout_text(text,size,fontname,box.width,min_width=0)
        if layout.height>box.height+.01: raise PdfError("签名区域过小，请选择更大的区域。")
        with self.change("键入签名"):
            write_layout(p,box.tl,layout,size,color,display_coordinates=True)

    def add_ink(self, page, strokes, signature=False, color=(.08,.16,.3), width=None):
        valid = [[tuple(fitz.Point(p)) for p in stroke] for stroke in strokes if len(stroke) > 1]
        if not valid:
            raise PdfError("请先绘制笔迹。")
        with self.change("手写签名" if signature else "画笔", annotation=True, annotation_pages=(page,)):
            p = self.doc[page]
            a = p.add_ink_annot(valid)
            a.set_colors(stroke=color)
            a.set_border(width=width if width is not None else 1.5 if signature else 1.1)
            a.set_info(title="我", subject="手写签名" if signature else "自由笔迹")
            a.update()

    def add_image(self, page, rect, filename):
        with self.change("插入图片"):
            self.doc[page].insert_image(fitz.Rect(rect), filename=str(filename), keep_proportion=True)

    def rotate(self, page, delta=90):
        with self.change("旋转页面"):
            p = self.doc[page]
            p.set_rotation((p.rotation + delta) % 360)

    def delete_page(self, page):
        if self.count == 1:
            raise PdfError("至少需要保留一页。")
        with self.change("删除页面"):
            self.doc.delete_page(page)

    def insert_blank(self, after):
        with self.change("插入空白页"):
            self.doc.new_page(pno=after + 1)

    def move_page(self, source, destination):
        if source == destination:
            return
        with self.change("移动页面"):
            self.doc.move_page(source, to=destination if destination < source else destination + 1)

    def merge(self, filename, after, password=""):
        other = self._load(Path(filename).read_bytes(), password)
        try:
            with self.change("合并 PDF"):
                self.doc.insert_pdf(other, start_at=after + 1)
        finally:
            other.close()

    def export_pages(self, pages, destination):
        target = Path(destination).resolve()
        if same_document_path(target, self.path):
            raise PdfError("导出页面请使用新文件名，不能覆盖当前文档。")
        expected = file_digest(target)
        result = fitz.open()
        try:
            for p in pages:
                result.insert_pdf(self.doc, from_page=p, to_page=p)
            write_pdf(result, target, expected)
        finally:
            result.close()

    def scan_candidates(self, pages=None):
        numbers = range(self.count) if pages is None else pages
        return [number for number in numbers
                if (page := self.doc[number]).get_images() and len(page.get_text().strip()) < 4]

    def apply_ocr(self, overlays):
        with self.change("OCR 文字层"):
            for number, filename in overlays:
                p = self.doc[number]
                rotation = p.rotation
                p.set_rotation(0)
                try:
                    # MuPDF may keep a grafted source alive past close(). Avoid
                    # locking temporary OCR files until the reading tab closes.
                    with fitz.open(stream=Path(filename).read_bytes(), filetype="pdf") as layer:
                        p.show_pdf_page(p.rect, layer, 0, overlay=True)
                finally:
                    p.set_rotation(rotation)

    def update_widget(self, page, xref, value):
        self.update_widgets(page, {xref: value})

    def update_widgets(self, page, values):
        self.require_permission(form=True)
        changes = {}
        p = self.doc[page]
        for xref, value in values.items():
            widget = p.load_widget(xref)
            if widget.field_flags & fitz.PDF_FIELD_IS_READ_ONLY:
                raise PdfError("此表单字段为只读，无法修改。")
            if widget.field_value != value:
                changes[xref] = value
        if not changes:
            return
        with self.change("填写表单", form=True):
            for xref, value in changes.items():
                widget = p.load_widget(xref)
                widget.field_value = value
                widget.update()

    def close(self):
        if self.doc is not None:
            self.doc.close()
            self.doc = None
        self._bind_file(None, None)
        self._clear_history()
        self.password=""


def parse_page_range(value, total):
    result = []
    for part in value.replace("，", ",").split(","):
        part = part.strip()
        if "-" in part:
            a, b = (int(n.strip()) for n in part.split("-"))
            if a > b:
                raise PdfError("页码范围应由小到大。")
            values = range(a, b + 1)
        else:
            values = [int(part)]
        for p in values:
            if not 1 <= p <= total:
                raise PdfError(f"页码必须位于 1 到 {total} 之间。")
            if p - 1 not in result:
                result.append(p - 1)
    return result
