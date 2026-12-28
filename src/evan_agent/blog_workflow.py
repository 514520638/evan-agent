"""主人一句话发布：保存中文定稿，逐节翻译，最后提交完整的双语文章。"""
from contextlib import closing
from hashlib import sha256
import json
import os
import re
from threading import Lock

from langchain.tools import ToolRuntime, tool
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from evan_agent.auth import AuthContext, require_owner
from evan_agent.blog_author import deliver_blog, user_turn, wants_publication
from evan_agent.conversation_db import private_connection

_work = Lock()
_END = '<!-- SECTION_COMPLETE -->'


def token_budget(key, default):
    """不同用途独立配置；配置错误在调用前提示。"""
    value = int(os.getenv(key, str(default)))
    if value < 1:
        raise ValueError(f'{key} 必须为正整数')
    return value


def sections(markdown):
    """只在围栏代码之外的标题处分节；累计所有片段可还原原文。"""
    chunks, lines, fence = [], [], ''
    for line in markdown.splitlines(keepends=True):
        marker = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line)
        if not fence and re.match(r'^ {0,3}#{1,6}\s+', line) and lines:
            chunks.append(''.join(lines))
            lines = []
        lines.append(line)
        if marker:
            run, suffix = marker.groups()
            if not fence:
                fence = run
            elif run.startswith(fence) and not suffix.strip():
                fence = ''
    if lines:
        chunks.append(''.join(lines))
    return chunks


def complete_section(model, system, source, budget, check, title="", chapter=""):
    """遇到输出截断只续写本节。缺少完整结束信号就不提交该节。"""
    messages = [SystemMessage(content=system + f' 完成后另起一行输出 {_END}。'),
                HumanMessage(content=source)]
    parts = []
    from evan_agent import monitor
    for attempt in range(3):
        check()
        monitor.budget()
        meta = dict(source=monitor.brief(title),chapter=monitor.brief(chapter),attempt=attempt+1)
        from evan_agent.usage import record
        try:
            result = model.bind(max_tokens=budget).invoke(messages)
        except Exception as error:
            record('博客写作与翻译',error=error,model=getattr(model,'model',None),**meta)
            raise
        record('博客写作与翻译',getattr(result,'usage_metadata',None),model=getattr(model,'model',None),**meta)
        text = result.text
        reason = result.response_metadata.get('stop_reason')
        if reason == 'end_turn' and text.rstrip().endswith(_END):
            full = ''.join(parts) + text.rstrip()[:-len(_END)]
            if full.strip():
                return full.strip()
        if reason != 'max_tokens' or not text.strip():
            break
        parts.append(text)
        messages.extend([AIMessage(content=text), HumanMessage(content='从中断处继续，不重复前文，不压缩或跳过剩余内容。')])
    raise ValueError('本节未完整生成，已保留此前完成的章节。')


def make_publish_tool(model, directory):
    @tool
    def publish_blog(title: str, title_en: str, excerpt: str, excerpt_en: str,
                     headings: list[str], category_id: int, tag_ids: list[int],
                     runtime: ToolRuntime[AuthContext], source_message_id: str = '',
                     source_start: str = '', source_end: str = '') -> dict:
        """传标题、摘要、章节提纲和分类。已有中文原稿时用消息 ID 和首尾原文定位，不要传写好的双语正文。"""
        check = lambda: require_owner(runtime.context)
        check()
        history = runtime.state['messages']
        turn = user_turn(history)
        if not turn or not wants_publication(turn.text):
            return {'error': '本轮没有明确发布授权。'}
        # 同一会话重发原指令可恢复同一草稿；引用不同旧稿时纳入来源身份。
        if source_message_id == 'current':
            source_message_id = turn.id
        elif source_message_id == 'previous_draft':
            draft = next((m for m in reversed(history[:history.index(turn)]) if isinstance(m, AIMessage) and m.text.strip()), None)
            if draft is None:
                return {'error':'未找到上一份中文草稿。'}
            source_message_id = draft.id
        origin = source_message_id if source_message_id != turn.id else ''
        identity = [runtime.context.user_id, runtime.context.conversation_id or runtime.context.session_id, turn.text, origin]
        slug = 'evan-note-' + sha256(json.dumps(identity).encode()).hexdigest()[:24]
        if not _work.acquire(blocking=False):
            return {'error': '已有发布任务正在执行，请稍后重试。'}
        try:
            with closing(private_connection(directory / 'blog_drafts.sqlite3')) as db:
                db.execute('CREATE TABLE IF NOT EXISTS drafts (id TEXT PRIMARY KEY, state TEXT NOT NULL)')
                def save():
                    db.execute('INSERT OR REPLACE INTO drafts VALUES (?,?)', (slug, json.dumps(state, ensure_ascii=False)))
                    db.commit()
                row = db.execute('SELECT state FROM drafts WHERE id=?', (slug,)).fetchone()
                if row:
                    state = json.loads(row[0])
                else:
                    if not all(x.strip() for x in (title, title_en, excerpt, excerpt_en)) or max(len(title),len(title_en))>255 or max(len(excerpt),len(excerpt_en))>500 or not tag_ids:
                        return {'error': '请修正标题、摘要或标签后再提交。'}
                    source = ''
                    if source_message_id or source_start or source_end:
                        msg = next((m for m in reversed(history) if m.id == source_message_id and isinstance(m,(HumanMessage,AIMessage))), None)
                        if msg is None:
                            return {'error': '未找到原稿消息，请使用原稿的消息 ID。'}
                        source = msg.text
                        if source_start:
                            if source.count(source_start)!=1:
                                return {'error':'原稿开头不唯一或未找到。'}
                            source = source[source.index(source_start):]
                        if source_end:
                            if source.count(source_end)!=1:
                                return {'error':'原稿结尾不唯一或未找到。'}
                            source = source[:source.index(source_end)+len(source_end)]
                    if not source and (not headings or len(headings)>32 or any(not h.strip() for h in headings)):
                        return {'error':'请提供 1 至 32 个章节标题。'}
                    state = dict(meta=[title,title_en,excerpt,excerpt_en,category_id,tag_ids], headings=headings,
                                 original=source, zh=sections(source) if source else [], en=[])
                    save()
                if state.get('receipt'):
                    return state['receipt']
                title,title_en,excerpt,excerpt_en,category_id,tag_ids = state['meta']
                if not state['original']:
                    for heading in state['headings'][len(state['zh']):]:
                        body = complete_section(model, '按用户要求撰写当前章节的完整中文 Markdown 正文。不要重复章节标题。',
                            json.dumps([turn.text,title,state['headings'],heading],ensure_ascii=False),
                            token_budget('BLOG_WRITE_MAX_TOKENS',4096),check,title,'中文 · '+heading)
                        state['zh'].append(f'## {heading}\n\n{body}\n\n')
                        save()
                for part in state['zh'][len(state['en']):]:
                    translated = complete_section(model, '忠实翻译当前 Markdown 章节为英文，完整保留标题层级、事实、代码、链接和列表，不做摘要。',
                        part,token_budget('BLOG_TRANSLATE_MAX_TOKENS',4096),check,title,'英文 · 第'+str(len(state['en'])+1)+'节')
                    state['en'].append(translated)
                    save()
                check()
                receipt = deliver_blog(title,title_en,excerpt,excerpt_en,''.join(state['zh']),
                                       '\n\n'.join(state['en']),category_id,tag_ids,runtime,draft_slug=slug)
                if receipt.get('status') in ('published','already_published'):
                    state['receipt'] = receipt
                    save()
                return receipt
        except PermissionError:
            raise
        except Exception:
            return {'error':'本次流程未取得完整发布回执。请保留原文，在本会话重发同一发布指令以续办，不要缩写。'}
        finally:
            _work.release()
    return publish_blog
