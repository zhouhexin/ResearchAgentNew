"""定位并核验文档的本地 PDF，只返回与校验结果相同的文件快照。"""
from email.utils import formatdate
from hashlib import file_digest
from os import fstat
from pathlib import Path
import re
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

from starlette.responses import FileResponse


class PdfSourceChanged(ValueError):
    """本地 PDF 可读，但无法和已保存的文档版本对上。"""


def source_pdf_digest(source_url):
    source = urlsplit(source_url)
    filename = Path(unquote(source.path)).name
    match = re.fullmatch(r'([a-f0-9]{64})\.pdf', filename) if source.scheme == 'file' else None
    return match[1] if match else None


def pdf_digest(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def local_pdf_path(document) -> Path | None:
    if document.source_type != "pdf":
        return None
    try:
        source = urlsplit(document.source_url)
        if source.scheme.lower() != "file" or source.netloc not in ("", "localhost"):
            return None
        if source.query or source.fragment:
            return None
        path = Path(unquote(source.path))
        if not path.is_absolute():
            return None
        from storage import lab
        if lab.enabled():
            recovered = lab.state_dir() / 'restored-pdfs'
            if recovered.is_dir():
                restored = recovered / f'{document.id}.pdf'
                # A restore drill must never fall back to the original deployment's files.
                if restored.is_file() or not path.is_relative_to(lab.state_dir() / 'uploads'):
                    path = restored
        path = path.resolve(strict=True)
        if not path.is_file() or path.suffix.lower() != ".pdf":
            return None
        with path.open("rb") as stream:
            if stream.read(5) != b"%PDF-":
                return None
        return path
    except (OSError, ValueError):
        return None


def verify_pdf(document, path, *, expected=None, chunks=()):
    """核验已知字节指纹，或用旧解析协议核对历史文件的正文及页码。"""
    filename_digest = source_pdf_digest(document.source_url)
    if expected and filename_digest and expected != filename_digest:
        raise PdfSourceChanged()
    expected = expected or filename_digest
    if expected:
        actual = pdf_digest(path)
        if actual != expected:
            raise PdfSourceChanged()
        return actual

    import pymupdf
    from tools.document_parser import NATIVE_PDF_PARSERS, normalize_extracted_text

    if document.parser not in {'pymupdf', *NATIVE_PDF_PARSERS}:
        raise PdfSourceChanged()
    try:
        with pymupdf.open(path) as pdf:
            if not pdf.is_pdf or pdf.needs_pass or len(pdf) != document.page_count:
                raise PdfSourceChanged()
            offset, pages = 0, []
            locations = {}
            for page, entry in enumerate(pdf, 1):
                value = normalize_extracted_text(entry.get_text('text', sort=document.parser == 'pymupdf')).strip()
                if not value:
                    continue
                if pages:
                    offset += 2
                locations[page] = offset, offset + len(value)
                offset += len(value)
                pages.append(value)
    except (RuntimeError, ValueError) as exc:
        raise PdfSourceChanged() from exc
    if '\n\n'.join(pages) != document.content:
        raise PdfSourceChanged()
    for chunk in chunks:
        bounds = locations.get(chunk.page_number)
        if bounds is None or not bounds[0] <= chunk.start_char < chunk.end_char <= bounds[1]:
            raise PdfSourceChanged()
    return pdf_digest(path)


def pdf_preview_url(document, *, chunks=()):
    path = local_pdf_path(document)
    if path is None:
        return None
    try:
        verify_pdf(document, path, chunks=chunks)
    except (OSError, PdfSourceChanged):
        return None
    return f'/api/v1/documents/{document.id}/file'


class PdfResponse(FileResponse):
    """保留 HTTP Range，并在异常或流发送完成后清理本次验证的副本。"""

    def __init__(self, document, path, *, expected=None, chunks=()):
        self.snapshot = TemporaryDirectory(prefix='researchpilot-pdf-')
        try:
            copy = Path(self.snapshot.name) / 'source.pdf'
            with path.open('rb') as source, copy.open('xb') as target:
                modified = fstat(source.fileno()).st_mtime
                copyfileobj(source, target, length=256 * 1024)
            digest = verify_pdf(document, copy, expected=expected, chunks=chunks)
            super().__init__(copy, media_type='application/pdf', filename=f'document-{document.id}.pdf',
                content_disposition_type='inline',
                headers={'X-Content-Type-Options':'nosniff', 'ETag':f'"{digest}"',
                         'Last-Modified':formatdate(modified, usegmt=True)})
        except BaseException:
            self.snapshot.cleanup()
            raise

    async def __call__(self, scope, receive, send):
        try:
            # Send the snapshot directly, so it is no longer needed once this call ends.
            scope = {**scope, 'extensions':{**scope.get('extensions', {})}}
            scope['extensions'].pop('http.response.pathsend', None)
            await super().__call__(scope, receive, send)
        finally:
            self.snapshot.cleanup()
