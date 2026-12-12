"""Isolated OCR worker; deliberately imports no GUI or network clients."""
from contextlib import nullcontext
from pathlib import Path
from time import perf_counter
import json
import sys

import pymupdf as fitz
from .paths import tessdata_path


class OcrPreparation:
    def __init__(self, document, epoch, pages, language, automatic):
        self.state = (epoch, document.state)
        self.language = language
        self.automatic = automatic
        self.requested = pages
        self.total = document.count if pages is None else len(pages)
        self.checked = 0
        self.candidates = []
        self.source = None
        self.copied = 0
        self.stream = None

    def scan(self, document):
        if self.requested is None and self.total <= 2:
            self.candidates = document.scan_candidates()
            self.checked = self.total
            return
        deadline = perf_counter() + .004
        for _ in range(min(16, self.total - self.checked)):
            if self.requested is None:
                self.candidates.extend(document.scan_candidates((self.checked,)))
            else:
                number = self.requested[self.checked]
                if len(document.doc[number].get_text().strip()) < 4:
                    self.candidates.append(number)
            self.checked += 1
            if perf_counter() >= deadline:
                break

    def begin_snapshot(self, doc, directory):
        (directory / 'pages.json').write_text(json.dumps(self.candidates), encoding='utf-8')
        # Do not query needs_pass again: it can reset an authenticated AES key.
        # The open stream preserves the original revision even if the file changed.
        if doc.stream and not doc.is_dirty and not doc.metadata.get("encryption"):
            self.source = directory / 'input.pdf'
            self.stream = self.source.open('wb')
        else:
            self.source = directory / 'pages'
            self.source.mkdir()

    def copy_chunk(self, doc):
        if self.stream is not None:
            data = memoryview(doc.stream)
            self.copied += self.stream.write(data[self.copied:self.copied + 2 * 1024 * 1024])
            if self.copied < len(data):
                return False
            self.close()
            return True
        number = self.candidates[self.copied]
        with fitz.open() as single:
            single.insert_pdf(doc, from_page=number, to_page=number, links=False, annots=False, widgets=False)
            single.save(self.source / f'{number}.pdf')
        self.copied += 1
        return self.copied == len(self.candidates)

    def close(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None


def raster_scale(rect):
    return min(240 / 72, (18_000_000 / (rect.width * rect.height)) ** .5,
               16000 / max(rect.width, rect.height))


def recognize(input_path, output_dir, pages, language="eng+chi_sim"):
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    result = []
    split = Path(input_path).is_dir()
    with (nullcontext() if split else fitz.open(input_path)) as doc:
        for index, number in enumerate(pages):
            with (fitz.open(Path(input_path) / f'{number}.pdf') if split else nullcontext(doc)) as source:
                p = source[0 if split else number]
                p.set_rotation(0)
                # Bound raster memory for oversized engineering sheets.
                scale = raster_scale(p.rect)
                pix = p.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csRGB, alpha=False, annots=False)
                dpi = max(72, round(scale * 72))
                pix.set_dpi(dpi, dpi)
            data = pix.pdfocr_tobytes(language=language, tessdata=str(tessdata_path()))
            del pix
            with fitz.open(stream=data, filetype="pdf") as layer:
                text = layer[0].get_text().strip()
                if text:
                    # Retain Tesseract's Unicode text and exact positioning,
                    # but remove the duplicate raster. The original PDF is untouched.
                    for image in layer[0].get_images():
                        layer[0].delete_image(image[0])
                    filename = output / f"layer-{number}.pdf"
                    layer.save(filename, garbage=4, deflate=True)
                    result.append([number, str(filename)])
            progress = json.dumps({"done": index + 1, "total": len(pages), "page": number + 1})
            (output / "progress.json").write_text(progress, encoding="utf-8")
            if sys.stdout is not None:
                print(progress, flush=True)
    (output / "result.json").write_text(json.dumps(result), encoding="utf-8")
    return result


def main(args):
    try:
        manifest = args[2]
        if manifest == '@pages.json':
            manifest = (Path(args[1]).parent / 'pages.json').read_text(encoding='utf-8')
        recognize(args[0], args[1], json.loads(manifest), args[3])
        return 0
    except Exception as exc:
        output = Path(args[1])
        output.mkdir(parents=True, exist_ok=True)
        (output / "error.txt").write_text(str(exc), encoding="utf-8")
        if sys.stderr is not None:
            print(str(exc), file=sys.stderr, flush=True)
        return 1
