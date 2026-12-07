"""仅修正预览副本：旧版 PDF 阅读器会把缺少 BOM 的 UTF-8 标题当作 PDFDocEncoding。"""
from io import BytesIO
from pathlib import Path
import tempfile

from pypdf import PdfReader, PdfWriter


def corrected_preview(source, filename, folder):
    """返回需要临时提供的修正版路径；正常或不可处理的原件沿用原预览。"""
    size = source.stat().st_size if isinstance(source, Path) else len(source)
    if size > 32 * 1024 * 1024:
        return None
    stream = source.open('rb') if isinstance(source, Path) else BytesIO(source)
    output = None
    try:
        reader = PdfReader(stream)
        if reader.is_encrypted or not reader.metadata:
            return None
        title = reader.metadata.get('/Title')
        raw = getattr(title, 'original_bytes', b'')
        if not raw or raw.isascii() or raw.startswith((b'\xfe\xff', b'\xff\xfe', b'\xef\xbb\xbf')):
            return None
        raw.decode('utf-8')  # 仅修复确认为 UTF-8 而没有编码标识的非 ASCII 标题。
        writer = PdfWriter(reader, incremental=True)
        writer.add_metadata({'/Title': filename})
        with tempfile.NamedTemporaryFile(dir=folder, prefix='.preview-', delete=False) as tmp:
            output = Path(tmp.name)
            writer.write(tmp)
        return output
    except Exception:
        if output:
            output.unlink(missing_ok=True)
        return None
    finally:
        stream.close()
