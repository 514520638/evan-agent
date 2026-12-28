"""本地 FastAPI 接口：Cookie 认证、SSE 聊天与跨请求人工审批。

默认监听 127.0.0.1:8001。当前会话和 checkpoint 使用 SQLite，仍为单进程，不能启用多个 worker。
"""

from datetime import date, datetime, timedelta
from dataclasses import asdict, replace
from contextlib import asynccontextmanager
import json
import asyncio
import os
from threading import BoundedSemaphore
from typing import Literal

from langgraph.errors import GraphRecursionError

import anyio
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from evan_agent.reply_stream import ReplyStream
from evan_agent import monitor, voice
from evan_agent.blog_identity import BlogIdentity
from evan_agent.guest_questions import GuestQuestions
from evan_agent.auth import AuthContext, AuthenticationError, require_owner
from evan_agent.http_auth import WebSessions, RequestLimits
from evan_agent.service import AgentService
from evan_agent.sessions import SessionBusyError
from evan_agent.images import MAX_UPLOAD, image_capacity
from PIL import Image
from evan_agent.knowledge import EntryNotFoundError
from evan_agent.blog_author import BLOG_COOKIE, blog_session
from evan_agent.maintenance import Maintenance
from evan_agent.middleware import DEFAULT_AUDIT_DIR

PREFIX = '/agent-api'
COOKIE = 'evan_agent_session'


class NarrationBody(BaseModel):
    text: str = Field(min_length=1, max_length=1400)


class PolicyApproval(BaseModel):
    visibility: Literal["private", "public"] | None = None
    effective_on: date | None = None
    expires_on: date | None = None
    insurer: str | None = Field(default=None,max_length=200)
    category: Literal['保险','合同','证书','其他'] | None = None
    title: str = Field(min_length=1, max_length=200)
    note: str = Field(default='', max_length=20000)


class ProfileBody(BaseModel):
    """管理表单仅接受资料字段；归属和来源由服务端决定。"""
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    content: str = Field(min_length=1, max_length=20000)
    category: str = Field(min_length=1, max_length=100)
    visibility: Literal['public', 'private'] = 'public'
    status: Literal['draft', 'published', 'archived'] = 'published'


class LoginBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    password: SecretStr = Field(min_length=1, max_length=256)


class ConversationTitle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=60)


class MessageBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    message: str = Field(min_length=1)
    retry_of: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    temporary_document: str | None = Field(default=None,max_length=120000)
    archive_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    image_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class ReviewDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    type: Literal['approve', 'edit', 'reject']
    changes: dict[str, str] = Field(default_factory=dict, max_length=4)


class ReviewBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    decisions: list[ReviewDecision] = Field(min_length=1, max_length=8)


def create_app(service=None):
    load_dotenv('.env')
    # 小内存服务器可将同时执行的聊天降为 1；超过容量立即返回 busy，不在内存排队。
    concurrent_requests = int(os.getenv('AGENT_MAX_CONCURRENT_REQUESTS', '2'))
    if not 1 <= concurrent_requests <= 16:
        raise ValueError('AGENT_MAX_CONCURRENT_REQUESTS 须为 1 到 16 的整数。')
    legacy_web_login = os.getenv('AGENT_ALLOW_LEGACY_WEB_LOGIN', 'false').lower() == 'true'
    managed_service = service is None
    service = service if service is not None else AgentService()
    sessions = WebSessions(service.sessions)
    limits = RequestLimits()
    blog_identity = BlogIdentity()
    questions = GuestQuestions(service.knowledge.path.parent / 'guest_questions.sqlite3')
    reply_jobs = set()
    voice_slots = BoundedSemaphore(3)
    capacity = BoundedSemaphore(concurrent_requests)
    origins = [v.strip() for v in os.getenv('AGENT_ALLOWED_ORIGINS',
        'http://127.0.0.1:8081,http://localhost:8081,http://127.0.0.1:8001,http://localhost:8001').split(',') if v.strip()]
    if '*' in origins:
        raise ValueError('凭据接口不能使用通配 CORS 来源。')
    secure = os.getenv('AGENT_COOKIE_SECURE', 'false').lower() == 'true'
    @asynccontextmanager
    async def lifespan(app):
        maintenance = Maintenance(sessions, service.knowledge, DEFAULT_AUDIT_DIR)
        maintenance.start()
        questions.start()
        indexing = asyncio.create_task(asyncio.to_thread(policies.rebuild_legacy_indexes))
        from evan_agent.archive_wiki import maintain_wiki
        wiki = asyncio.create_task(maintain_wiki(policies.path)) if managed_service and os.getenv('MINIMAX_API_KEY') else None
        try:
            yield
        finally:
            if wiki:
                wiki.cancel()
                await asyncio.gather(wiki,return_exceptions=True)
            await indexing
            if reply_jobs:
                await asyncio.gather(*tuple(reply_jobs), return_exceptions=True)
            await anyio.to_thread.run_sync(questions.close)
            await anyio.to_thread.run_sync(maintenance.close)
            if managed_service:
                service.sessions.close()

    app = FastAPI(lifespan=lifespan, title='Evan Agent API', version='0.1.0', docs_url=PREFIX + '/docs', openapi_url=PREFIX + '/openapi.json')
    app.state.service = service
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=True,
                       allow_methods=['GET', 'POST', 'PATCH', 'DELETE'], allow_headers=['Content-Type', 'X-Agent-Request'])

    @app.middleware('http')
    async def request_boundary(request, call_next):
        # 自定义请求头阻止跨站表单写入，Origin 白名单阻止恶意网页携带 Cookie。
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            if request.headers.get('X-Agent-Request') != '1':
                return JSONResponse({'detail': '缺少 X-Agent-Request: 1。'}, status_code=403)
            origin = request.headers.get('origin')
            if origin and origin not in origins:
                return JSONResponse({'detail': '请求来源不允许。'}, status_code=403)
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.exception_handler(PermissionError)
    async def permission_error(request, error):
        return JSONResponse({'detail': str(error)}, status_code=403)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        # 默认校验响应可能包含原始输入；认证接口不能回显密码。
        return JSONResponse({'detail': '请求参数不符合接口格式。',
                             'fields': [list(item['loc']) for item in error.errors()]}, status_code=422)

    @app.exception_handler(SessionBusyError)
    async def conflict(request, error):
        return JSONResponse({'detail': str(error)}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid(request, error):
        return JSONResponse({'detail': str(error)}, status_code=400)

    def identity(request):
        cookie = request.cookies.get(BLOG_COOKIE)
        if cookie:
            return blog_identity.resolve(cookie)
        try:
            user = sessions.require(request.cookies.get(COOKIE))
            if user.session_id.startswith('blog:') or (user.is_owner and not legacy_web_login):
                sessions.revoke(request.cookies.get(COOKIE))
                raise PermissionError('博客登录已退出，请重新登录。')
            return user
        except PermissionError as error:
            raise HTTPException(401, str(error)) from None

    @app.exception_handler(EntryNotFoundError)
    async def missing_profile(request, error):
        return JSONResponse({'detail': '资料不存在。'}, status_code=404)

    @app.get(PREFIX + '/profiles')
    def profiles(request: Request, offset: int = 0, limit: int = 20, visibility: Literal["public", "private"] | None = None, q: str = ""):
        user = identity(request)
        require_owner(user)
        if not 1 <= limit <= 100 or offset < 0:
            raise HTTPException(400, '分页参数无效。')
        if len(q)>200:
            raise HTTPException(400,"搜索词最多 200 字符")
        items = service.knowledge.list_entries(user, query=q, visibility=visibility, limit=limit + 1, offset=offset)
        return {'items': [asdict(item) for item in items[:limit]], 'has_more': len(items) > limit}

    @app.post(PREFIX + '/profiles', status_code=201)
    def add_profile(body: ProfileBody, request: Request):
        user = identity(request)
        require_owner(user)
        return asdict(service.knowledge.create(user, source='manual', **body.model_dump()))

    @app.patch(PREFIX + '/profiles/{entry_id}')
    def edit_profile(entry_id: str, body: ProfileBody, request: Request):
        user = identity(request)
        require_owner(user)
        return asdict(service.knowledge.update(user, entry_id, **body.model_dump()))

    @app.delete(PREFIX + '/profiles/{entry_id}')
    def delete_profile(entry_id: str, request: Request):
        user = identity(request)
        require_owner(user)
        service.knowledge.delete(user, entry_id)
        return {'status': 'deleted'}

    def throttle(request, kind, limit):
        peer = request.client.host if request.client else 'unknown'
        if not limits.check((kind, peer), limit):
            raise HTTPException(429, '请求过于频繁，请稍后重试。', headers={'Retry-After': '60'})

    def issue(response, user):
        token, age = sessions.issue(user)
        response.set_cookie(COOKIE, token, max_age=age, httponly=True, secure=secure,
                            samesite='lax', path=PREFIX)
        return {'role': user.role, 'expires_in': age}

    @app.get(PREFIX + '/guest-questions')
    def guest_questions(request: Request, offset: int = 0, limit: int = 30):
        require_owner(identity(request))
        if not 1 <= limit <= 100 or offset < 0:
            raise HTTPException(400, '分页参数无效。')
        return questions.list(offset, limit)

    @app.get(PREFIX + '/health')
    def health():
        return {'status': 'ok'}

    @app.post(PREFIX + '/auth/guest')
    def guest(request: Request, response: Response):
        throttle(request, 'guest', 20)
        sessions.revoke(request.cookies.get(COOKIE))
        user = AuthContext.guest()
        if request.cookies.get(BLOG_COOKIE):
            try:
                user = identity(request)
            except HTTPException as error:
                if error.status_code != 401:
                    raise
                response.delete_cookie(BLOG_COOKIE, path='/', secure=secure, httponly=True, samesite='lax')
        return issue(response, user)

    @app.post(PREFIX + '/auth/login')
    def login(body: LoginBody, request: Request, response: Response):
        if not legacy_web_login:
            raise HTTPException(400, '请使用博客管理员账号登录，Agent 已启用统一登录。')
        throttle(request, 'login', 10)
        try:
            user = service.auth.login(body.password.get_secret_value())
        except AuthenticationError as error:
            raise HTTPException(401, str(error)) from None
        sessions.revoke(request.cookies.get(COOKIE))
        return issue(response, user)

    @app.get(PREFIX + '/auth/me')
    def me(request: Request, response: Response):
        user = identity(request)
        if request.cookies.get(BLOG_COOKIE):
            try:
                current = sessions.require(request.cookies.get(COOKIE))
            except PermissionError:
                current = None
            if current is None or current.session_id != user.session_id:
                sessions.revoke(request.cookies.get(COOKIE))
                issue(response, user)
        return {'role': user.role, 'user_id': user.user_id}

    @app.post(PREFIX + '/auth/logout')
    def logout(request: Request, response: Response):
        blog_identity.logout(request.cookies.get(BLOG_COOKIE))
        response.delete_cookie(BLOG_COOKIE, path='/', secure=secure, httponly=True, samesite='lax')
        sessions.revoke(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE, path=PREFIX, secure=secure, httponly=True, samesite='lax')
        return {'status': 'logged_out'}

    @app.post(PREFIX + '/conversations')
    def create_conversation(request: Request):
        user = identity(request)
        return {'conversation_id': service.sessions.create(user)}

    @app.get(PREFIX + '/conversations')
    def conversations(request: Request):
        return {'items': [asdict(item) for item in service.sessions.list_for(identity(request))]}

    @app.patch(PREFIX + '/conversations/{conversation_id}')
    def rename_conversation(conversation_id: str, body: ConversationTitle, request: Request):
        return {'title': service.sessions.rename(identity(request), conversation_id, body.title)}

    @app.get(PREFIX + '/conversations/{conversation_id}')
    def conversation(conversation_id: str, request: Request):
        user = identity(request)
        return {'conversation_id': conversation_id,
                'messages': service.sessions.visible_history(user, conversation_id),
                'pending': service.sessions.pending_for(user, conversation_id),
                **service.sessions.operation_for(user, conversation_id)}

    @app.get(PREFIX + '/conversations/{conversation_id}/status')
    def conversation_status(conversation_id: str, request: Request):
        return service.sessions.operation_for(identity(request), conversation_id, summary=True)

    @app.delete(PREFIX + '/conversations/{conversation_id}/messages')
    def clear(conversation_id: str, request: Request):
        service.sessions.clear(identity(request), conversation_id)
        return {'status': 'cleared'}

    @app.delete(PREFIX + '/conversations/{conversation_id}')
    def delete_conversation(conversation_id: str, request: Request):
        service.sessions.delete(identity(request), conversation_id)
        return {'status': 'deleted'}

    def stream(request, user, conversation_id, **kwargs):
        # 先验证归属，尽量在发送 SSE 响应头之前返回 HTTP 错误。
        service.sessions.history(user, conversation_id)
        token = request.cookies.get(COOKIE)
        admin_cookie = request.cookies.get(BLOG_COOKIE) if user.is_owner else None
        throttle(request, 'chat', 30)
        agent = service.agent
        def encode(event):
            return f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
        async def generate():
            with monitor.trace(service.knowledge.path.parent, user.role, kwargs.get('prompt') or '审批处理',
                               actor=user.session_id):
                async for frame in execute():
                    yield frame

        async def execute():
            if not capacity.acquire(blocking=False):
                yield encode({'type': 'error', 'code': 'busy', 'message': '当前请求较多，请稍后再试。'})
                return
            if not user.is_owner and kwargs.get('prompt') and not kwargs.get('retry_of'):
                try:
                    monitor.current.get()['question'] = await anyio.to_thread.run_sync(questions.add, kwargs['prompt'].split('\n\n![上传的图片]')[0], request.client.host if request.client else None)
                except Exception:
                    capacity.release()
                    yield encode({'type': 'error', 'code': 'storage', 'message': '消息保存暂不可用，请稍后重试。'})
                    return
            iterator = service.sessions.events(agent, user, conversation_id, **kwargs)
            advancing = None
            sentinel = object()
            def authorize():
                if admin_cookie:
                    blog_identity.check_stream(admin_cookie, user)
                else:
                    sessions.require(token)

            def advance():
                authorize()
                scope = blog_session.set(admin_cookie)
                try:
                    return next(iterator, sentinel)
                finally:
                    blog_session.reset(scope)
            try:
                while True:
                    advancing = asyncio.create_task(anyio.to_thread.run_sync(advance))
                    while not advancing.done():
                        done, _ = await asyncio.wait({advancing}, timeout=15)
                        if not done:
                            await anyio.to_thread.run_sync(authorize)
                            # SSE 注释保活，不会被前端当成模型文本。
                            yield ': heartbeat\n\n'
                    event = advancing.result()
                    advancing = None
                    if event is sentinel:
                        break
                    await anyio.to_thread.run_sync(authorize)
                    yield encode(event)
            except Exception as error:
                code = 'unauthorized' if isinstance(error, PermissionError) else 'conflict' if isinstance(error, SessionBusyError) else 'agent_error'
                # 不把服务端堆栈、模型异常原文或密钥发送到浏览器。
                detail = '请求未完成，请检查身份或待审批事项后重试。'
                if isinstance(error,monitor.BudgetReached):
                    code,detail='budget',str(error)
                description = str(error).lower()
                if getattr(error, 'status_code', None) == 413 or any(term in description for term in
                        ('context length', 'context window', 'input is too long', 'prompt is too long', 'maximum context', '上下文长度')):
                    code, detail = 'context_limit', '内容超过模型上下文容量。请拆成几段分析；如果已有较长对话，也可以新开会话。'
                elif isinstance(error, GraphRecursionError):
                    code, detail = 'step_limit', '本轮已达到处理步数上限。请缩小分析范围后继续。'
                yield encode({'type': 'error', 'code': code, 'message': detail})
            finally:
                # 执行终止后释放并发名额与 checkpoint。
                with anyio.CancelScope(shield=True):
                    if advancing is not None:
                        try:
                            await advancing
                        except Exception:
                            pass
                    await anyio.to_thread.run_sync(iterator.close)
                capacity.release()
        return ReplyStream(generate(), reply_jobs)

    @app.post(PREFIX + '/conversations/{conversation_id}/voice/transcribe')
    async def transcribe(conversation_id: str, request: Request, preview: bool = False):
        user = identity(request)
        service.sessions.history(user, conversation_id)
        throttle(request, 'voice-preview' if preview else 'voice-input', 30 if preview else 12)
        if not voice_slots.acquire(blocking=False):
            raise HTTPException(429, '语音服务繁忙，请稍后再试。')
        try:
            content = bytearray()
            async for chunk in request.stream():
                if len(content) + len(chunk) > 2_100_000:
                    raise HTTPException(413, '录音过长，请分段输入。')
                content.extend(chunk)
            with monitor.trace(service.knowledge.path.parent,user.role,'语音预览' if preview else '语音输入',actor=user.session_id):
                return {'text': await voice.transcribe(bytes(content))}
        finally:
            voice_slots.release()

    @app.post(PREFIX + '/conversations/{conversation_id}/voice/read')
    async def read_reply(conversation_id: str, body: NarrationBody, request: Request):
        user = identity(request)
        history = service.sessions.visible_history(user, conversation_id)
        # 仅朗读当前身份能查看的助手回复，禁止把接口当作任意文本配音服务。
        if not any(m['role'] == 'assistant' and body.text in m['content'] for m in history):
            raise HTTPException(404, '未找到可朗读的回复，请刷新会话。')
        throttle(request, 'voice-output', 30)
        if not voice_slots.acquire(blocking=False):
            raise HTTPException(429, '语音服务繁忙，请稍后再试。')
        try:
            with monitor.trace(service.knowledge.path.parent,user.role,'语音朗读',actor=user.session_id):
                return Response(await voice.narrate(body.text), media_type='audio/mpeg')
        finally:
            voice_slots.release()

    @app.post(PREFIX + '/conversations/{conversation_id}/images')
    async def upload_image(conversation_id: str, request: Request):
        user = identity(request)
        service.sessions.history(user, conversation_id)
        throttle(request, 'image-upload', 10)
        if not image_capacity.acquire(blocking=False):
            raise HTTPException(429, '图片服务忙，请稍后重试。')
        try:
            # 原始二进制请求有严格上限，最多在内存暂存 2MB。
            content = bytearray()
            async for chunk in request.stream():
                if len(content) + len(chunk) > MAX_UPLOAD:
                    raise HTTPException(413, '图片压缩后须小于 2MB。')
                content.extend(chunk)
            try:
                return await anyio.to_thread.run_sync(service.images.save, user, conversation_id, bytes(content))
            except (ValueError, OSError, Image.DecompressionBombError) as error:
                raise HTTPException(400, '请上传有效的 JPEG、PNG 或 WebP 图片，最多 400 万像素。') from error
        finally:
            image_capacity.release()

    @app.get(PREFIX + '/conversations/{conversation_id}/images/{image_id}')
    def get_image(conversation_id: str, image_id: str, request: Request):
        user = identity(request)
        try:
            path, mime = service.images.get(user, conversation_id, image_id)
            return FileResponse(path, media_type=mime,
                                  headers={'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'no-store'})
        except (LookupError, FileNotFoundError):
            raise HTTPException(410, '图片已过期或不可访问。') from None

    @app.post(PREFIX + '/conversations/{conversation_id}/messages')
    def message(conversation_id: str, body: MessageBody, request: Request):
        user = identity(request)
        if not body.message.strip():
            raise HTTPException(422, '消息不能为空。')
        if service.sessions.pending_for(user, conversation_id):
            raise HTTPException(409, '请先确认或取消待审批事项。')
        prompt = body.message
        if body.temporary_document:
            require_owner(user)
            user=replace(user,temporary_document=body.temporary_document)
        if body.archive_id:
            require_owner(user)
            try:
                page = policies.read(user,body.archive_id,0)
            except LookupError:
                raise HTTPException(404,'所选档案已被删除，请重新选择') from None
            if page.get('status')=='draft':
                raise HTTPException(409,'请先核对并确认该档案')
            if not page['readable']:
                raise HTTPException(422,'该文件暂无可读文字，请在个人档案补录或上传文字版')
            prompt += f'\n\n[本轮档案](/agent-api/policies/{body.archive_id}/view)'
        if body.image_id:
            try:
                service.images.get(user, conversation_id, body.image_id)
            except (LookupError, OSError):
                raise HTTPException(410, '图片已过期，请重新上传。') from None
            prompt += f'\n\n![上传的图片](/agent-api/conversations/{conversation_id}/images/{body.image_id})'
        return stream(request, user, conversation_id, prompt=prompt, retry_of=body.retry_of)

    @app.post(PREFIX + '/conversations/{conversation_id}/approvals/{approval_id}')
    def approve(conversation_id: str, approval_id: str, body: ReviewBody, request: Request):
        user = identity(request)
        decision = service.prepare_review(user, conversation_id, approval_id,
                                          [item.model_dump() for item in body.decisions])
        return stream(request, user, conversation_id, approval_id=approval_id, decision=decision)

    @app.patch(PREFIX + '/conversations/{conversation_id}/approvals/{approval_id}/draft')
    def review_draft(conversation_id: str, approval_id: str, body: ReviewBody, request: Request):
        user = identity(request)
        decisions = [item.model_dump() for item in body.decisions]
        service.prepare_review(user, conversation_id, approval_id, decisions)
        service.sessions.save_review_draft(user, conversation_id, approval_id, decisions)
        return {'status': 'draft_saved'}

    @app.delete(PREFIX + '/conversations/{conversation_id}/approvals/{approval_id}')
    def cancel(conversation_id: str, approval_id: str, request: Request):
        user = identity(request)
        require_owner(user)
        service.sessions.cancel_pending(user, conversation_id, approval_id)
        return {'status': 'cancelled'}

    from urllib.parse import quote
    from evan_agent.policies import Policies
    from pathlib import Path
    import hashlib
    import errno
    policies = Policies(service.knowledge.path.parent / 'policies.sqlite3')
    document_slot = BoundedSemaphore(1)

    @app.get(PREFIX + '/usage/details')
    def usage_details(request: Request,feature: str='',days: Literal['1','7','30']='7',day: date|None=None,
                      offset:int=0,trace_id:str=''):
        require_owner(identity(request))
        today=datetime.now(monitor.ZONE).date()
        start=day or today-timedelta(days=int(days)-1)
        return monitor.details(service.knowledge.path.parent,feature,str(start),str(day or today),max(0,offset),trace_id)

    @app.post(PREFIX + '/usage/limits')
    def save_limits(request: Request,changes:dict[str,int]):
        require_owner(identity(request))
        return monitor.configure(service.knowledge.path.parent,changes)

    @app.post(PREFIX + '/usage/wiki/{key}/cancel')
    def cancel_wiki(key:str,request:Request):
        if not policies.cancel_wiki(identity(request),key):
            raise HTTPException(409,'任务状态已变化')
        return {'status':'cancelled'}

    @app.post(PREFIX + '/usage/models')
    def update_models(request: Request, changes: dict[str,str]):
        from evan_agent.model_settings import save_models
        require_owner(identity(request))
        selected = save_models(changes)
        service.reset_models()
        return {'models':selected}

    @app.get(PREFIX + '/usage')
    def usage_report(request: Request, days: Literal['1','7','30']='7'):
        from evan_agent.usage import report, quota
        user=identity(request)
        require_owner(user)
        throttle(request,'usage',20)
        from evan_agent.model_settings import settings, OPTIONS
        root = service.knowledge.path.parent
        paused = policies.paused_wiki(user)
        for task in paused:
            history = monitor.details(root,'','','',0,task['trace'])
            task['total'] = history['total']
            task['failed'] = history['failed']
        return {'monitor':monitor.overview(root), **report(int(days)), 'models':settings(),
                'options':OPTIONS, 'quota':quota(), 'paused':paused}

    @app.post(PREFIX + '/usage/wiki/{key}/resume')
    def retry_wiki(key: str, request: Request):
        if not policies.resume_wiki(identity(request),key):
            raise HTTPException(409,'任务状态已经改变，请刷新。')
        return {'status':'queued'}

    @app.get(PREFIX + '/policies/wiki')
    def archive_wiki(request: Request):
        user=identity(request)
        require_owner(user)
        return {'topics':policies.wiki_topics(user)}

    @app.get(PREFIX + '/policies')
    def list_policies(request: Request):
        return {'items': policies.list(identity(request))}

    @app.post(PREFIX + '/policies')
    async def import_policy(request: Request, name: str, transient: bool=False):
        user = identity(request)
        require_owner(user)
        if not document_slot.acquire(blocking=False):
            raise HTTPException(429, '正在解析另一份原件，请稍后再试')
        try:
            name=policies.validate_name(name)
            tmp=policies.staging()
            path=Path(tmp.name)
            try:
                digest=hashlib.sha256()
                with tmp:
                    async for chunk in request.stream():
                        require_owner(user)
                        await anyio.to_thread.run_sync(policies.append_chunk,tmp,digest,chunk)
                if transient:
                    rows=await anyio.to_thread.run_sync(policies.extract_path,path,Path(name).suffix.lower())
                    require_owner(user)
                    content='\n'.join(f'【{loc}】{text}' for loc,text in rows)
                    if not content:raise HTTPException(422,'未读取到文字，请使用清晰且未加密的文档')
                    if len(content)>120000:raise HTTPException(422,'全文超过单次临时解读容量，请按章节拆分')
                    return {'content':content}
                return await anyio.to_thread.run_sync(policies.finish,user,name,path,digest.hexdigest())
            finally:
                path.unlink(missing_ok=True)
        except OSError as error:
            if error.errno==errno.ENOSPC:
                raise HTTPException(507,'个人档案存储空间不足，请整理文件后再试') from None
            raise
        finally:
            document_slot.release()

    @app.post(PREFIX + '/policies/{key}/confirm')
    def confirm_policy(key: str, body: PolicyApproval, request: Request):
        try: policies.confirm(identity(request),key,body.title,body.note,
                             body.effective_on and body.effective_on.isoformat(),body.expires_on and body.expires_on.isoformat(),body.insurer,body.category,body.visibility)
        except LookupError: raise HTTPException(404,'原件不存在') from None
        return {'status':'confirmed'}

    @app.post(PREFIX + '/policies/{key}/reindex')
    def reindex_policy(key: str, request: Request):
        user=identity(request)
        require_owner(user)
        if not document_slot.acquire(blocking=False):
            raise HTTPException(429,'正在解析其他原件，请稍后重试')
        try:return policies.reindex(user,key)
        except LookupError:raise HTTPException(404,'原件不存在') from None
        finally:document_slot.release()

    @app.get(PREFIX + '/policies/{key}/preview')
    def preview_policy(key: str, request: Request, section: int = 0):
        try: return policies.preview(identity(request),key,section)
        except LookupError: raise HTTPException(404,'原件不存在') from None

    @app.get(PREFIX + '/policies/{key}/view')
    def view_archive(key: str, request: Request):
        from html import escape
        user=identity(request)
        try:
            name,title,_,passages=policies.contents(user,key)
        except LookupError:
            raise HTTPException(404,'原件不存在') from None
        mime={'.pdf':'application/pdf','.png':'image/png','.jpg':'image/jpeg',
              '.jpeg':'image/jpeg','.webp':'image/webp'}.get(Path(name).suffix.lower())
        headers={'X-Content-Type-Options':'nosniff','Cache-Control':'private, no-store',
                 'Content-Security-Policy':"sandbox; default-src 'none'; style-src 'unsafe-inline'",
                 'Referrer-Policy':'no-referrer'}
        if mime:
            _,data=policies.document(user,key)
            headers['Content-Disposition']="inline; filename*=UTF-8''"+quote(name,safe='')
            if mime == 'application/pdf':
                from evan_agent.pdf_preview import corrected_preview
                from starlette.background import BackgroundTask
                preview_file = corrected_preview(data, name, policies.originals)
                if preview_file:
                    return FileResponse(preview_file,media_type=mime,headers=headers,
                                        background=BackgroundTask(preview_file.unlink,missing_ok=True))
            if isinstance(data,Path):return FileResponse(data,media_type=mime,headers=headers)
            return Response(data,media_type=mime,headers=headers)
        # Office 与文本文件展示本地提取的文字，不将私人原件发给第三方预览服务。
        sections=''.join(f'<section><small>{escape(loc)}</small><p>{escape(text)}</p></section>' for loc,text in passages)
        page=('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
              '<meta name="viewport" content="width=device-width,initial-scale=1">'
              '<style>:root{color-scheme:light dark}body{max-width:50rem;margin:2rem auto;padding:0 1rem;'
              'font:16px/1.7 system-ui;overflow-wrap:anywhere}p{white-space:pre-wrap;margin:.25em 0 1em}'
              'small{opacity:.7}</style><title>'+escape(title)+'</title><h1>'+escape(title)+'</h1>'
              '<p>文档文字预览 · '+escape(name)+'</p>'+(sections or '<p>未提取到文字，可返回个人档案补录内容。</p>')+'</html>')
        return Response(page,media_type='text/html',headers=headers)

    @app.get(PREFIX + '/policies/{key}/original')
    def download_policy(key: str, request: Request):
        try: name,data=policies.document(identity(request),key)
        except LookupError: raise HTTPException(404,'原件不存在') from None
        if isinstance(data,Path):
            return FileResponse(data,filename=name,media_type='application/octet-stream',headers={'X-Content-Type-Options':'nosniff'})
        return Response(data,media_type='application/octet-stream',headers={
            'Content-Disposition': "attachment; filename*=UTF-8''"+quote(name,safe=''),
            'X-Content-Type-Options':'nosniff'})

    @app.delete(PREFIX + '/policies/{key}')
    def delete_policy(key: str, request: Request):
        policies.remove(identity(request),key)
        return {'status':'deleted'}

    return app


def main():
    import uvicorn
    uvicorn.run('evan_agent.api:create_app', factory=True, host='127.0.0.1', port=8001, workers=1)
