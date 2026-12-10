"""本机提取文档文字。每段保留页码、幻灯片、工作表或段落位置。"""
import csv
import io
import json
import re
import sys
import os
import shutil
import subprocess
import time
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from defusedxml import ElementTree as ET

FORMATS = {'.pdf', '.docx', '.xlsx', '.xls', '.pptx', '.odt', '.ods', '.odp', '.txt', '.md', '.csv', '.tsv', '.doc', '.ppt', '.rtf', '.png', '.jpg', '.jpeg', '.webp', '.heic', '.heif'}
MAX_TEXT = 500_000


def scan_pages(path, numbers):
    """仅在 PDF 缺少文字层时走本地 OCR，按页限制渲染分辨率。"""
    if sys.platform=='darwin':
        helper=Path(__file__).with_name('archive_ocr.swift')
        run=subprocess.run(['swift',str(helper),str(path),*map(str,numbers)],capture_output=True,check=True,timeout=100)
        return json.loads(run.stdout)
    deadline = time.monotonic()+100
    results={}
    with tempfile.TemporaryDirectory() as folder:
        prefix=str(Path(folder)/'page')
        for n in map(str,numbers):
            if time.monotonic() >= deadline:
                break
            try:
                subprocess.run(['pdftoppm','-f',n,'-l',n,'-scale-to','2200','-gray','-singlefile',
                                str(path),prefix],timeout=min(20,max(1,deadline-time.monotonic())),check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                run=subprocess.run(['tesseract',prefix+'.pgm','stdout','-l','chi_sim+eng'],
                                   capture_output=True,check=True,timeout=min(30,max(1,deadline-time.monotonic())),env={**os.environ,'OMP_THREAD_LIMIT':'1'})
            except (subprocess.SubprocessError, OSError):
                continue
            results[n]=run.stdout.decode()
    return results


def extract(data, ext):
    rows = []
    total = 0

    def add(place, text):
        nonlocal total
        text = text.strip()
        if text:
            total += len(text)
            if total > MAX_TEXT or len(rows) >= 10000:
                raise ValueError('文件文字过多，请拆分后导入')
            rows.append([place, text])

    # PDF 与压缩文档直接从可寻址文件解析；旧调用也可传入 bytes。
    source = data if isinstance(data, Path) else io.BytesIO(data)
    if ext == '.pdf':
        from pypdf import PdfReader
        if isinstance(source, Path) and shutil.which('pdftotext'):
            # Poppler can open permissions-encrypted PDFs that allow reading without a password.
            output = subprocess.run(['pdftotext','-layout','-enc','UTF-8','-l','301',str(source),'-'],
                                    capture_output=True,check=True).stdout.decode('utf-8')
            texts = output.split('\f')
            if texts and not texts[-1].strip():
                texts.pop()
        elif isinstance(source, Path) and sys.platform == 'darwin':
            helper = Path(__file__).with_name('archive_ocr.swift')
            output = subprocess.run(['swift',str(helper),str(source),'--text'],capture_output=True,check=True)
            texts = json.loads(output.stdout)
        else:
            pdf = PdfReader(str(source) if isinstance(source,Path) else source)
            if pdf.is_encrypted and not pdf.decrypt(""):
                raise ValueError('该 PDF 需要打开密码')
            if len(pdf.pages)>300:
                raise ValueError('PDF 超过 300 页')
            texts=[page.extract_text() or '' for page in pdf.pages]
        if len(texts)>300:
            raise ValueError('PDF 超过 300 页')
        missing=[i for i,text in enumerate(texts,1) if len(re.sub(r'\s+', '', text)) < 24]
        ocr={}
        if missing and isinstance(source,Path):
            try:
                ocr=scan_pages(source,missing)
            except (OSError, subprocess.SubprocessError, ValueError):
                pass  # OCR 不可用时仍保留已有文字层。
        for i,text in enumerate(texts,1):
            recognized = ocr.get(str(i),'').strip()
            if recognized and recognized not in text:
                add(f'第{i}页（OCR）', recognized if text.strip() in recognized else text.strip()+'\n'+recognized)
            elif text.strip():
                add(f'第{i}页',text)
            else:
                rows.append([f'第{i}页',''])
        if not any(text for _,text in rows):
            return []
    elif ext in {'.txt', '.md', '.csv', '.tsv'}:
        if isinstance(data,Path):
            if data.stat().st_size>4*1024*1024: raise ValueError('文本超出自动解析预算')
            data=data.read_bytes()
        try:
            text = data.decode('utf-8-sig')
        except UnicodeError:
            text = data.decode('gb18030')
        lines = csv.reader(io.StringIO(text), delimiter=',' if ext=='.csv' else '\t') if ext in {'.tsv','.csv'} else ([line] for line in text.splitlines())
        for i, fields in enumerate(lines, 1):
            add(f'第{i}行', ' | '.join(fields))
    elif ext == '.xls':
        import xlrd
        book = xlrd.open_workbook(filename=str(data),on_demand=True) if isinstance(data,Path) else xlrd.open_workbook(file_contents=data,on_demand=True)
        for sheet in book.sheets():
            for r in range(sheet.nrows):
                add(f'{sheet.name} 第{r+1}行', ' | '.join(str(v) for v in sheet.row_values(r) if v != ''))
    elif ext in {'.doc','.ppt','.rtf','.png','.jpg','.jpeg','.webp','.heic','.heif'}:
        return []  # 旧版二进制文档作为原件保存，用户补录可检索条款。
    else:
        with zipfile.ZipFile(source) as z:
            names = z.namelist()
            if len(names)>4000 or sum(i.file_size for i in z.infolist())>32*1024*1024:
                raise ValueError('文档解压后过大')
            def xml(name):
                return ET.fromstring(z.read(name))
            def paragraphs(node, prefix):
                for n, p in enumerate(node.findall('.//{*}p'), 1):
                    add(f'{prefix}段{n}', ''.join(p.itertext()))
            if ext=='.docx':
                paragraphs(xml('word/document.xml'), '')
                for name in names:
                    if re.fullmatch(r'word/(header\d+|footer\d+|footnotes|endnotes)\.xml',name):
                        paragraphs(xml(name),PurePosixPath(name).stem+' ')
            elif ext=='.pptx':
                for name in names:
                    m=re.fullmatch(r'ppt/slides/slide(\d+)\.xml',name)
                    if m: paragraphs(xml(name),f'幻灯片{m[1]} ')
            elif ext=='.xlsx':
                strings=[''.join(si.itertext()) for si in xml('xl/sharedStrings.xml')] if 'xl/sharedStrings.xml' in names else []
                for name in names:
                    if not re.fullmatch(r'xl/worksheets/sheet\d+\.xml',name): continue
                    for row in xml(name).findall('.//{*}row'):
                        values=[]
                        for c in row.findall('{*}c'):
                            v=c.findtext('{*}v','')
                            if c.get('t')=='s': v=strings[int(v)]
                            elif c.get('t')=='inlineStr': v=''.join(c.itertext())
                            values.append(v)
                        add(f'{PurePosixPath(name).stem} 行{row.get("r","")}', ' | '.join(values))
            else:
                paragraphs(xml('content.xml'),'')
    return rows


if __name__ == '__main__':
    # 解析不可信文档的子进程限制 CPU、内存；解析失败不影响 API 进程。
    import resource
    resource.setrlimit(resource.RLIMIT_CPU,(90,90))
    if sys.platform.startswith('linux'):
        resource.setrlimit(resource.RLIMIT_AS,(256<<20,256<<20))
    print(json.dumps(extract(Path(sys.argv[2]),sys.argv[1]),ensure_ascii=False))
