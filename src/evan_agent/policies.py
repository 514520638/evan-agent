"""私有保障原件与索引分离于公开知识库；只允许单主人访问。"""
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo
import os
import shutil
import tempfile
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from uuid import uuid4
from langchain.tools import tool, ToolRuntime
from evan_agent.auth import AuthContext, require_owner
from evan_agent.conversation_db import private_connection
from evan_agent.policy_extract import FORMATS

DISK_RESERVE = 256 * 1024 * 1024
GROUPS = [
    ('头晕','眩晕','头昏','晕车','晕厥'), ('摔倒','摔伤','跌倒','骨折','意外伤害'),
    ('撞车','追尾','交通事故','车祸'), ('住院','住院医疗','入院'), ('门诊','就诊','看病'),
    ('学历','学位','毕业','院校','大学','专业'), ('公司合同','劳动合同','劳动协议','聘用','试用期'),
    ('旅行','旅游','旅途','出游'), ('航班取消','航班延误','飞机晚点'),
]
SIGNALS = ('保险责任','保单','保险条款','保险合同','附加险','被保险人','投保人','保险金','承保','insurance policy')


def asks_for_projects(query):
    return any(term in query.lower() for term in ('项目', '作品集', '做过什么', 'project', 'portfolio'))


def validity(start,end):
    today=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    if end and end<today:return '已过期'
    if start and start>today:return '未生效'
    if start and end:return '在记录的有效期内'
    return '有效期信息不完整'


class Policies:
    def __init__(self, path):
        self.path=Path(path)
        self.originals=self.path.parent / 'archive_originals'
        self.originals.mkdir(mode=0o700,parents=True,exist_ok=True)
        with closing(private_connection(self.path)) as db,db:
            db.execute('''CREATE TABLE IF NOT EXISTS policies(
                id TEXT PRIMARY KEY, digest TEXT UNIQUE, name TEXT, title TEXT,
                state TEXT, passages TEXT, original BLOB, note TEXT DEFAULT '')''')

            # 旧档案的历史更新时间未知，留空，不编造导入日期。
            columns={r[1] for r in db.execute('PRAGMA table_info(policies)')}
            if 'visibility' not in columns:
                db.execute("ALTER TABLE policies ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private' CHECK(visibility IN ('private','public'))")
            for field in ('updated_at','effective_on','expires_on','insurer','category'):
                if field not in columns:
                    db.execute(f'ALTER TABLE policies ADD COLUMN {field} TEXT')

    def validate_name(self,name):
        name=Path(name.replace('\\','/')).name
        if Path(name).suffix.lower() not in FORMATS or len(name)>200:
            raise ValueError('文件类型不支持或文件名过长')
        return name

    def staging(self):
        return tempfile.NamedTemporaryFile(dir=self.originals,prefix='.upload-',delete=False)

    def append_chunk(self,stream,digest,chunk):
        # 给数据库与同机服务预留空间。流式写入不随文件大小增长内存。
        if shutil.disk_usage(self.originals).free < DISK_RESERVE + len(chunk):
            raise OSError(28,'磁盘剩余空间不足')
        stream.write(chunk)
        digest.update(chunk)

    def import_file(self,user,name,data):
        require_owner(user)
        name=self.validate_name(name)
        tmp=self.staging()
        digest=hashlib.sha256()
        try:
            with tmp:self.append_chunk(tmp,digest,data)
            return self.finish(user,name,Path(tmp.name),digest.hexdigest())
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def finish(self,user,name,path,digest):
        require_owner(user)
        if not path.stat().st_size:raise ValueError('文档不能为空')
        ext=Path(name).suffix.lower()
        with closing(private_connection(self.path)) as db:
            existing=db.execute('SELECT id,passages FROM policies WHERE digest=?',(digest,)).fetchone()
        if existing:
            rows=json.loads(existing[1])
            return self.receipt(existing[0],rows,True)
        rows=self.extract_path(path,ext)
        key=uuid4().hex
        target=self.originals/key
        try:
            with closing(private_connection(self.path)) as db,db:
                db.execute('BEGIN IMMEDIATE')
                require_owner(user)
                existing=db.execute('SELECT id,passages FROM policies WHERE digest=?',(digest,)).fetchone()
                if existing:return self.receipt(existing[0],json.loads(existing[1]),True)
                os.replace(path,target)
                db.execute('INSERT INTO policies(id,digest,name,title,state,passages,original,note,updated_at) VALUES (?,?,?,?,?,?,NULL,?,CURRENT_TIMESTAMP)',
                           (key,digest,name,Path(name).stem,'draft',json.dumps(rows,ensure_ascii=False),''))
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        return self.receipt(key,rows,False)

    @staticmethod
    def extract_path(path,ext):
        # 同一进程组覆盖解析器及 OCR 子进程，超时可收回渲染和识别资源。
        import signal
        with subprocess.Popen([sys.executable,'-m','evan_agent.policy_extract',ext,str(path)],
                              stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,start_new_session=True) as proc:
            try: output,_=proc.communicate(timeout=150)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid,signal.SIGKILL)
                proc.communicate()
                return []
            return json.loads(output) if proc.returncode==0 else []

    @staticmethod
    def receipt(key,rows,duplicate):
        recognized=any(any(term in txt.lower() for term in SIGNALS) for _,txt in rows)
        return {'id':key,'recognized':recognized,'readable':bool(rows),'duplicate':duplicate}

    def list(self,user):
        require_owner(user)
        with closing(private_connection(self.path)) as db:
            db.row_factory=sqlite3.Row
            return [dict(r,validity=validity(r["effective_on"],r["expires_on"])) for r in db.execute('SELECT id,name,title,state,note,updated_at,effective_on,expires_on,insurer,category,visibility FROM policies ORDER BY rowid DESC')]

    def preview(self,user,key):
        """给本人展示从原件实际读到的内容，方便在确认前检查解析质量。"""
        require_owner(user)
        with closing(private_connection(self.path)) as db:
            row=db.execute('SELECT passages FROM policies WHERE id=?',(key,)).fetchone()
        if not row:raise LookupError()
        passages=json.loads(row[0])
        selected=[(loc,text) for loc,text in passages if any(w in text.lower() for w in
                  (*SIGNALS,'附加','赠送','除外责任','免责','等待期'))]
        return {'count':len(passages),'sample':[[loc,text[:800]] for loc,text in (selected or passages)[:6]]}

    def contents(self,user,key):
        """一次读取指定档案的索引，不把其他原件或附件读入内存。"""
        require_owner(user)
        with closing(private_connection(self.path)) as db:
            row=db.execute('SELECT name,title,state,passages,note,effective_on,expires_on,insurer,category FROM policies WHERE id=?',(key,)).fetchone()
        if not row:raise LookupError()
        name,title,state,raw,note,start,end,insurer,category=row
        passages=json.loads(raw)
        metadata=' · '.join(f'{k}：{v}' for k,v in [('分类',category),('生效日期',start),('到期日期',end),('保险人',insurer)] if v)
        if metadata:passages.insert(0,['本人确认的信息',metadata])
        if note:passages.append(['本人补录',note])
        return name,title,state,passages

    def catalog(self,user,query,offset):
        require_owner(user)
        term='%'+query.replace('!', '!!').replace('%','!%').replace('_','!_')+'%'
        with closing(private_connection(self.path)) as db:
            db.row_factory=sqlite3.Row
            rows=db.execute("""
                SELECT id,name,title,state,effective_on,expires_on,insurer,category FROM policies
                WHERE title LIKE ? ESCAPE '!' OR name LIKE ? ESCAPE '!'
                ORDER BY rowid DESC LIMIT 21 OFFSET ?
            """,(term,term,max(offset,0))).fetchall()
        return {'files':[dict(r) for r in rows[:20]],'next_offset':offset+20 if len(rows)>20 else None}

    def read(self,user,key,offset):
        name,title,state,passages=self.contents(user,key)
        if state!='confirmed':
            return {'name':name,'status':'draft','message':'请先在个人档案核对并确认，之后可在聊天中读取正文。'}
        text='\n'.join(f'【{loc}】{content}' for loc,content in passages)
        offset=max(offset,0)
        end=offset+6000
        return {'name':name,'title':title,'content':text[offset:end],
                'readable':bool(text),'next_offset':end if end<len(text) else None}

    def document(self,user,key):
        require_owner(user)
        with closing(private_connection(self.path)) as db:
            row=db.execute('SELECT name,original FROM policies WHERE id=?',(key,)).fetchone()
        if not row:raise LookupError()
        return (row[0], self.originals/key if row[1] is None else row[1])

    def reindex(self,user,key):
        name,source=self.document(user,key)
        if Path(name).suffix.lower()!='.pdf':
            raise ValueError('重新识别适用于 PDF 原件')
        if isinstance(source,Path):
            rows=self.extract_path(source,'.pdf')
        else:
            with tempfile.NamedTemporaryFile(dir=self.originals) as tmp:
                tmp.write(source)
                tmp.flush()
                rows=self.extract_path(Path(tmp.name),'.pdf')
        if not rows:raise ValueError('未能识别文字，请确认 PDF 未加密、扫描清晰，或手动补录。')
        require_owner(user)
        with closing(private_connection(self.path)) as db,db:
            if not db.execute('UPDATE policies SET passages=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',
                              (json.dumps(rows,ensure_ascii=False),key)).rowcount:raise LookupError()
        return self.preview(user,key)

    def confirm(self,user,key,title,note,effective_on=None,expires_on=None,insurer=None,category=None,visibility=None):
        require_owner(user)
        if effective_on and expires_on and effective_on>expires_on:
            raise ValueError('到期日期不能早于生效日期')
        with closing(private_connection(self.path)) as db,db:
            row=db.execute('SELECT passages FROM policies WHERE id=?',(key,)).fetchone()
            if not row:raise LookupError()
            if not title.strip() or (not json.loads(row[0]) and not note.strip()):
                raise ValueError('请填写名称；未提取到文字的文件还需补录条款')
            db.execute("UPDATE policies SET title=?,note=?,effective_on=?,expires_on=?,insurer=?,category=?,visibility=COALESCE(?,visibility),updated_at=CURRENT_TIMESTAMP,state='confirmed' WHERE id=?",(title.strip(),note.strip(),effective_on,expires_on,insurer,category,visibility,key))

    def remove(self,user,key):
        require_owner(user)
        with closing(private_connection(self.path)) as db,db:
            removed=db.execute('DELETE FROM policies WHERE id=?',(key,)).rowcount
        if removed:(self.originals/key).unlink(missing_ok=True)

    def match(self,user,query):
        guest = user.role == 'guest'
        if not guest:
            require_owner(user)
        terms={w for group in GROUPS if any(w in query for w in group) for w in group}
        terms.update(re.findall(r'[a-z0-9]{2,}',query.lower()))
        terms.update(query[i:i+2] for i in range(len(query)-1) if re.fullmatch('[一-龥]{2}',query[i:i+2]))
        projects = asks_for_projects(query)
        if projects:
            terms.update(('项目', '项目经历', '项目经验', '项目职责', '项目描述', '项目负责人', 'portfolio', 'project'))
        hits=[]
        with closing(private_connection(self.path)) as db:
            for key,title,raw,note,start,end in db.execute("SELECT id,title,passages,note,effective_on,expires_on FROM policies WHERE state='confirmed' AND (? = 0 OR visibility='public')", (int(guest),)):
                candidates=[]
                for loc,text in [*json.loads(raw),('本人补录',note),('档案名称',title)]:
                    # 项目名称、职责、成果常在相邻段落；列表问题保留更多上下文。
                    width, stride = (1400, 1200) if projects else (420, 320)
                    for offset in range(0,len(text),stride):
                        chunk=text[offset:offset+width]
                        score=sum(len(t) for t in terms if t in chunk.lower())
                        if score:
                            candidates.append((score,loc,chunk))
                candidates.sort(key=lambda item: -item[0])
                for score,loc,chunk in candidates[:6 if projects else 1]:
                    hits.append((score,dict(id=key,policy=title,effective_on=start,expires_on=end,validity=validity(start,end),source=loc,excerpt=chunk)))
        hits.sort(key=lambda pair:-pair[0])
        return {'matches':[h for _,h in hits[:12]],'total_candidates':len({hit['id'] for _,hit in hits})}


def benefits_tool(store):
    @tool
    def search_personal_archive(event: str,runtime: ToolRuntime[AuthContext]) -> dict:
        """查询当前身份可见的已确认档案（访客仅可检索公开档案），如毕业证、学历、劳动合同、保险及补充记录。当档案能帮助本人获取个性化建议时主动按主题和近义词查询，引用原文位置。"""
        return store.match(runtime.context,event[:500])
    @tool
    def list_archive_files(runtime: ToolRuntime[AuthContext], filename: str = "", offset: int = 0) -> dict:
        """按原文件名或档案名称找文件；留空按最近上传排序，返回 ID 和确认状态。"""
        return store.catalog(runtime.context,filename,offset)

    @tool
    def read_archive_file(file_id: str,runtime: ToolRuntime[AuthContext],offset: int=0) -> dict:
        """按文件 ID 分页读已确认档案原文。需要完整阅读时按 next_offset 继续。"""
        try:return store.read(runtime.context,file_id,offset)
        except LookupError:return {'error':'未找到这份档案'}
    return [search_personal_archive,list_archive_files,read_archive_file]
