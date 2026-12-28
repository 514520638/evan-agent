"""HTTP 边界与跨请求审批验证；临时数据库、本地模型替身，无真实 API 调用。"""

from pathlib import Path
import tempfile
import json
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from langchain.agents import create_agent
from langchain_core.messages import AIMessage

from evan_agent.api import create_app
from evan_agent.auth import AuthStore
from evan_agent.knowledge import KnowledgeStore
from evan_agent.knowledge_tools import build_knowledge_tools
from evan_agent.middleware import build_middleware, AuditWriter
from evan_agent.service import AgentService
from evan_agent.sessions import SessionStore
from test_streaming import StreamingToolModel

BASE = '/agent-api'
HEADERS = {'X-Agent-Request': '1'}


def events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        auth = AuthStore(root / 'auth.sqlite3')
        auth.initialize('test-password-only')
        knowledge = KnowledgeStore(root / 'knowledge.sqlite3')
        def factory(store, sessions):
            model = StreamingToolModel(responses=[
                AIMessage(content='', tool_calls=[{'name': 'save_personal_memory', 'args': {'content': '我在北京工作'}, 'id': 'memory', 'type': 'tool_call'}]),
                AIMessage(content='完成'),
            ])
            return create_agent(model=model, tools=build_knowledge_tools(store), context_schema=__import__('evan_agent.auth', fromlist=['AuthContext']).AuthContext,
                checkpointer=sessions.checkpointer,
                middleware=build_middleware(model, writer=AuditWriter(root / 'audit'), lifecycle_logs=False))
        self.service = AgentService(auth, knowledge, SessionStore(), factory)
        with patch('evan_agent.api.load_dotenv'), patch.dict('os.environ', {'AGENT_COOKIE_SECURE': 'false', 'AGENT_ALLOW_LEGACY_WEB_LOGIN': 'true'}):
            self.app = create_app(self.service)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def login(self):
        response = self.client.post(BASE + '/auth/login', headers=HEADERS, json={'password': 'test-password-only'})
        self.assertEqual(response.status_code, 200)
        return response

    def test_disconnect_after_first_event_finishes_same_conversation(self):
        import asyncio
        from threading import Event

        self.client.post(BASE+'/auth/guest', headers=HEADERS)
        chat = self.chat()
        user = self.service.sessions._items[chat].owner
        path = f'{BASE}/conversations/{chat}/messages'
        cookie = self.client.cookies.get('evan_agent_session')
        resume = Event()
        original = self.service.sessions.events

        def delayed(*args, **kwargs):
            for event in original(*args, **kwargs):
                yield event
                if event['type'] == 'message_start':
                    assert resume.wait(5)

        async def leave_page():
            disconnect = asyncio.Event()
            first = True

            async def receive():
                nonlocal first
                if first:
                    first = False
                    return {'type':'http.request', 'body':json.dumps({'message':'你是什么模型'}).encode()}
                await disconnect.wait()
                return {'type':'http.disconnect'}

            async def send(event):
                if b'message_start' in event.get('body', b''):
                    disconnect.set()

            scope = {'type':'http', 'asgi':{'version':'3.0','spec_version':'2.3'}, 'method':'POST',
                     'scheme':'http','path':path,'query_string':b'', 'http_version':'1.1',
                     'headers':[(b'content-type', b'application/json'), (b'x-agent-request', b'1'),
                                (b'cookie', f'evan_agent_session={cookie}'.encode())]}
            try:
                await asyncio.wait_for(self.app(scope, receive, send), 3)
                self.assertTrue(disconnect.is_set())
                self.assertTrue(self.service.sessions.operation_for(user, chat)['running'])
            finally:
                resume.set()
            for _ in range(200):
                if not self.service.sessions.operation_for(user, chat)['running']:
                    return
                await asyncio.sleep(.01)
            self.fail('Disconnected turn did not finish')

        with patch.object(self.service.sessions, 'events', delayed):
            asyncio.run(leave_page())
        base = f'{BASE}/conversations/{chat}'
        self.assertEqual(self.client.get(base+'/status').json()['operation']['status'], 'completed')
        messages = self.client.get(base).json()['messages']
        self.assertEqual([m['role'] for m in messages], ['user','assistant'])
        self.assertIn('模型', messages[1]['content'])

    def test_details_link_chat_to_tools_and_are_owner_only(self):
        self.client.post(BASE+'/auth/guest',headers=HEADERS)
        for route in ('details','limits'):
            response = self.client.request('GET' if route=='details' else 'POST',BASE+'/usage/'+route,
                                           headers=HEADERS,json={'daily':20})
            self.assertEqual(response.status_code,403)
        self.login()
        chat=self.chat()
        self.pending(chat)
        response=self.client.get(BASE+'/usage/details',params={'feature':'本人聊天'})
        self.assertEqual(response.status_code,200)
        first=response.json()['items'][0]
        self.assertEqual(first['role'],'owner')
        self.assertTrue(first['label'])
        self.assertTrue(first['trace'])
        self.assertEqual(self.client.post(BASE+'/usage/limits',headers=HEADERS,json={'daily':-1}).status_code,400)

    def test_owner_model_selection_persists_and_rejects_invalid_features(self):
        from evan_agent.model_settings import settings
        url = BASE+'/usage/models'
        with patch('evan_agent.model_settings.DATABASE',Path(self.temp.name)/'models.db'):
            self.client.post(BASE+'/auth/guest',headers=HEADERS)
            selected = {'chat':'MiniMax-M3.1-Flash','wiki':'MiniMax-M3'}
            self.assertEqual(self.client.post(url,headers=HEADERS,json=selected).status_code,403)
            self.login()
            self.assertEqual(self.client.post(url,headers=HEADERS,json=selected).status_code,200)
            self.assertEqual(settings()['wiki'],'MiniMax-M3')
            self.assertEqual(self.client.post(url,headers=HEADERS,json={'chat':'MiniMax-H3-Image'}).status_code,400)
            self.assertEqual(settings()['chat'],'MiniMax-M3.1-Flash')

    def test_voice_is_scoped_to_visible_replies_and_current_session(self):
        self.login()
        chat = self.chat()
        base = f'{BASE}/conversations/{chat}/voice'
        self.service.sessions._items[chat].messages.append(AIMessage(content='这是一段回复。'))
        with patch('evan_agent.voice.narrate', return_value=b'audio') as narrate:
            reply = self.client.post(base+'/read', headers=HEADERS, json={'text': '这是一段回复。'})
            self.assertEqual(reply.content, b'audio')
            self.assertEqual(reply.headers['content-type'], 'audio/mpeg')
            self.assertEqual(self.client.post(base+'/read', headers=HEADERS, json={'text':'任意文本'}).status_code, 404)
            self.assertEqual(self.client.post(base+'/transcribe', headers=HEADERS, content=b'invalid').status_code, 400)
            self.client.post(BASE+'/auth/logout', headers=HEADERS)
            self.client.post(BASE+'/auth/guest', headers=HEADERS)
            self.assertEqual(self.client.post(base+'/read', headers=HEADERS, json={'text':'这是一段回复。'}).status_code, 403)
            self.assertEqual(self.client.post(base+'/transcribe', headers=HEADERS, content=b'audio').status_code, 403)
            narrate.assert_awaited_once()

    def test_delete_chat_removes_pending_checkpoint_and_denies_cross_identity(self):
        self.login()
        chat = self.chat()
        self.pending(chat)
        item = self.service.sessions._items[chat]
        thread = item.pending['thread_id']
        self.assertTrue(list(self.service.sessions.checkpointer.list({'configurable': {'thread_id': thread}})))
        self.assertEqual(self.client.delete(BASE+'/conversations/'+chat, headers=HEADERS).status_code, 200)
        self.assertEqual(list(self.service.sessions.checkpointer.list({'configurable': {'thread_id': thread}})), [])
        self.assertEqual(self.client.get(BASE+'/conversations').json()['items'], [])
        other = self.chat()
        self.client.post(BASE+'/auth/logout', headers=HEADERS)
        self.client.post(BASE+'/auth/guest', headers=HEADERS)
        self.assertEqual(self.client.delete(BASE+'/conversations/'+other, headers=HEADERS).status_code, 403)

    def test_large_owner_archive_roundtrip(self):
        self.login()
        # 超过原 3 MB 限制，分块传输并按原始字节下载，重复上传复用原件。
        raw=b'large document'+bytes(8*1024*1024)
        base=BASE+'/policies'
        def upload():
            chunks=(raw[n:n+65536] for n in range(0,len(raw),65536))
            response=self.client.post(base,params={'name':'合同.doc'},headers=HEADERS,content=chunks)
            self.assertEqual(response.status_code,200)
            return response.json()
        key=upload()['id']
        self.assertTrue(upload()['duplicate'])
        self.assertEqual(self.client.get(f'{base}/{key}/original').content,raw)
        self.assertEqual(self.client.delete(f'{base}/{key}',headers=HEADERS).status_code,200)
        self.assertEqual(self.client.get(f'{base}/{key}/original').status_code,404)

    def test_transient_document_is_parsed_without_archiving(self):
        self.login()
        endpoint=BASE+'/policies'
        params={'name':'临时合同.txt','transient':'true'}
        response=self.client.post(endpoint,params=params,content='仅用于本轮解读'.encode(),headers=HEADERS)
        self.assertIn('仅用于本轮解读',response.json()['content'])
        self.assertEqual(self.client.get(endpoint).json()['items'],[])
        self.assertEqual(list((self.service.knowledge.path.parent/'archive_originals').iterdir()),[])
        self.client.post(BASE+'/auth/logout',headers=HEADERS)
        self.client.post(BASE+'/auth/guest',headers=HEADERS)
        self.assertEqual(self.client.post(endpoint,params=params,headers=HEADERS,content=b'x').status_code,403)

    def test_archived_metadata_and_expiry(self):
        self.login()
        base=BASE+'/policies'
        result=self.client.post(base,params={'name':'旧保险.txt'},headers=HEADERS,content='合同条款'.encode())
        url=base+'/'+result.json()['id']+'/confirm'
        metadata={'title':'保险A','note':'驾驶员保障','category':'保险','insurer':'示例保险公司',
                  'effective_on':'2020-01-01','expires_on':'2021-01-01'}
        self.assertEqual(self.client.post(url,json=metadata,headers=HEADERS).status_code,200)
        row=self.client.get(base).json()['items'][0]
        self.assertEqual(row['validity'],'已过期')
        self.assertEqual(row['insurer'],metadata['insurer'])
        self.assertTrue(row['updated_at'])
        metadata['expires_on']='2019-01-01'
        self.assertEqual(self.client.post(url,json=metadata,headers=HEADERS).status_code,400)

    def test_private_policy_review_and_original_download(self):
        self.login()
        raw='虚构保险条款：旅行附加保障，发生意外须核对原文。'.encode()
        base=BASE+'/policies'
        response=self.client.post(base,params={'name':'保障.txt'},headers=HEADERS,content=raw)
        self.assertEqual(response.status_code,200)
        doc=base+'/'+response.json()['id']
        self.assertEqual(self.client.get(doc+'/preview').json()['count'],1)
        self.assertEqual(self.client.get(doc+'/original').content,raw)
        self.assertIn(raw.decode(),self.client.get(doc+'/view').text)
        self.assertEqual(self.client.post(doc+'/confirm',headers=HEADERS,json={'title':'虚构保障','note':''}).status_code,200)
        self.assertEqual(self.client.get(base).json()['items'][0]['state'],'confirmed')
        self.client.post(BASE+'/auth/logout',headers=HEADERS)
        self.client.post(BASE+'/auth/guest',headers=HEADERS)
        for path in (base,doc+'/original',doc+'/preview',doc+'/view'):
            self.assertEqual(self.client.get(path).status_code,403)

    def test_profile_management_owner_only_and_visibility(self):
        """管理入口必须认证，修改公开范围后访客立即失去读取权限。"""
        from evan_agent.auth import AuthContext
        self.assertEqual(self.client.get(BASE + '/profiles').status_code, 401)
        self.client.post(BASE + '/auth/guest', headers=HEADERS)
        body = {'content': '测试教育经历', 'category': '教育', 'visibility': 'public', 'status': 'published'}
        self.assertEqual(self.client.get(BASE + '/profiles').status_code, 403)
        self.assertEqual(self.client.post(BASE + '/profiles', headers=HEADERS, json=body).status_code, 403)
        self.login()
        created = self.client.post(BASE + '/profiles', headers=HEADERS, json=body)
        self.assertEqual(created.status_code, 201)
        entry_id = created.json()['id']
        self.assertEqual(self.client.get(BASE + '/profiles').json()['items'][0]['id'], entry_id)
        self.assertEqual(len(self.service.knowledge.list_entries(AuthContext.guest())), 1)
        changed = self.client.patch(BASE + '/profiles/' + entry_id, headers=HEADERS, json={**body, 'visibility': 'private'})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(self.service.knowledge.list_entries(AuthContext.guest()), [])
        self.assertEqual(self.client.post(BASE + '/profiles', headers=HEADERS, json={**body, 'owner_id': 'other'}).status_code, 422)
        self.assertEqual(self.client.post(BASE + '/profiles', headers=HEADERS, json={**body, 'content': '   '}).status_code, 422)
        self.assertEqual(self.client.delete(BASE + '/profiles/' + entry_id, headers=HEADERS).status_code, 200)
        self.assertEqual(self.client.patch(BASE + '/profiles/' + entry_id, headers=HEADERS, json=body).status_code, 404)

    def chat(self):
        return self.client.post(BASE + '/conversations', headers=HEADERS).json()['conversation_id']

    def test_image_upload_isolation_expiry_and_clear(self):
        from PIL import Image
        from io import BytesIO
        from unittest.mock import patch
        self.client.post(BASE+'/auth/guest', headers=HEADERS)
        chat = self.chat()
        other = self.chat()
        encoded = BytesIO()
        Image.new('RGB', (20, 20), 'blue').save(encoded, format='PNG')
        response = self.client.post(f'{BASE}/conversations/{chat}/images', headers=HEADERS, content=encoded.getvalue())
        self.assertEqual(response.status_code, 200)
        url, key = response.json()['url'], response.json()['id']
        self.assertEqual(self.client.get(url).headers['content-type'], 'image/png')
        self.assertEqual(self.client.get(url.replace(chat, other)).status_code, 410)
        self.assertEqual(self.client.post(f'{BASE}/conversations/{chat}/images', headers=HEADERS, content=b'not image').status_code, 400)
        self.assertEqual(self.client.post(f'{BASE}/conversations/{chat}/images', headers=HEADERS, content=b'x'*(2*1024*1024+1)).status_code, 413)
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.service.images.path)) as db, db:
            db.execute('UPDATE images SET expires=0 WHERE id=?', (key,))
        self.assertEqual(self.client.get(url).status_code, 410)
        self.client.delete(f'{BASE}/conversations/{chat}/messages', headers=HEADERS)
        self.assertFalse((self.service.images.root/key).exists())
        self.client.post(BASE+'/auth/guest', headers=HEADERS)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_guest_message_is_recorded_with_time_but_owner_message_is_not(self):
        from evan_agent.guest_questions import GuestQuestions
        self.client.post(BASE+'/auth/guest', headers=HEADERS)
        chat = self.chat()
        self.client.post(f'{BASE}/conversations/{chat}/messages', headers=HEADERS, json={'message': '访客询问项目经历'})
        store = GuestQuestions(self.service.knowledge.path.parent / 'guest_questions.sqlite3')
        self.assertEqual(store.list()['items'][0]['question'], '访客询问项目经历')
        self.assertIn('created_at', store.list()['items'][0])
        self.login()
        own_chat = self.chat()
        self.client.post(f'{BASE}/conversations/{own_chat}/messages', headers=HEADERS, json={'message': '主人自己的问题'})
        self.assertEqual(len(store.list()['items']), 1)

    def test_blog_owner_session_reaches_only_java_publish_request(self):
        """验证 Cookie 穿过真实 SSE 和工具执行线程，不进入响应和聊天历史。"""
        import httpx
        from evan_agent.auth import AuthContext
        from evan_agent.blog_author import BLOG_COOKIE
        from evan_agent.blog_workflow import make_publish_tool
        from unittest.mock import Mock
        from evan_agent.persona import PersonaMiddleware
        self.login()
        bridge = patch('evan_agent.blog_identity.BlogIdentity.resolve', return_value=self.service.auth.login('test-password-only'))
        bridge.start(); self.addCleanup(bridge.stop)
        self.client.cookies.set(BLOG_COOKIE, 'sample-admin-session')
        chat = self.chat()
        args = dict(title='标题', title_en='Title', excerpt='摘要', excerpt_en='About',
                    headings=['测试'], category_id=2, tag_ids=[9])
        model = StreamingToolModel(responses=[
            AIMessage(content='', tool_calls=[dict(name='publish_blog', args=args, id='post', type='tool_call')]),
            AIMessage(content='发布完成。')])
        writer = Mock()
        writer.bind.return_value.invoke.side_effect = [
            AIMessage(content=text+'<!-- SECTION_COMPLETE -->',response_metadata={'stop_reason':'end_turn'})
            for text in ['正文','Body']]
        publish_blog = make_publish_tool(writer, self.service.knowledge.path.parent)
        self.service._agent = create_agent(model=model, tools=[publish_blog], middleware=[PersonaMiddleware()],
                                          context_schema=AuthContext, checkpointer=self.service.sessions.checkpointer)
        posts = []
        def respond(req):
            if req.url.path.endswith('/filters'):
                return httpx.Response(200, json={'categories': [{'id': 2}], 'tags': [{'id': 9}]})
            if req.method == 'GET':
                return httpx.Response(404)
            self.assertEqual(req.url.path, '/api/articles')
            self.assertEqual(req.headers.get('cookie'), BLOG_COOKIE + '=sample-admin-session')
            posts.append(json.loads(req.content))
            return httpx.Response(200, json=posts[-1])
        client_class = httpx.Client
        with patch.dict('os.environ', {'BLOG_ADMIN_USERNAME': '', 'BLOG_ADMIN_PASSWORD': ''}), patch(
                'evan_agent.blog_author.httpx.Client', side_effect=lambda **kw: client_class(
                    transport=httpx.MockTransport(respond), **kw)):
            response = self.client.post(f'{BASE}/conversations/{chat}/messages', headers=HEADERS,
                                        json={'message': '发布博客：测试 Cookie 发布'})
        self.assertEqual(events(response)[-1]['type'], 'done')
        self.assertEqual(len(posts), 1)
        self.assertNotIn('sample-admin-session', response.text)
        self.assertNotIn('sample-admin-session', str(self.service.sessions._items[chat].messages))

    def pending(self, chat):
        response = self.client.post(f'{BASE}/conversations/{chat}/messages', headers=HEADERS, json={'message': '记住我在北京工作'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('text/event-stream', response.headers['content-type'])
        data = events(response)
        self.assertEqual(data[-1]['type'], 'approval_required')
        return data[-1]

    def test_csrf_guest_cookie_and_cross_session_isolation(self):
        self.assertEqual(self.client.post(BASE + '/auth/guest').status_code, 403)
        self.assertEqual(self.client.post(BASE + '/auth/guest', headers={**HEADERS, 'Origin': 'https://evil.invalid'}).status_code, 403)
        r = self.client.post(BASE + '/auth/guest', headers=HEADERS)
        self.assertIn('HttpOnly', r.headers['set-cookie'])
        self.assertEqual(self.client.get(BASE + '/auth/me').json()['role'], 'guest')
        chat = self.chat()
        with TestClient(self.app) as other:
            other.post(BASE + '/auth/guest', headers=HEADERS)
            self.assertEqual(other.get(f'{BASE}/conversations/{chat}').status_code, 403)
        self.assertEqual(self.client.get(f'{BASE}/conversations/{chat}').status_code, 200)

    def test_login_rotation_logout_revocation(self):
        self.client.post(BASE + '/auth/guest', headers=HEADERS)
        old = self.client.cookies.get('evan_agent_session')
        self.login()
        self.assertNotEqual(old, self.client.cookies.get('evan_agent_session'))
        self.assertEqual(self.client.get(BASE + '/auth/me').json()['role'], 'owner')
        self.client.post(BASE + '/auth/logout', headers=HEADERS)
        self.assertEqual(self.client.get(BASE + '/auth/me').status_code, 401)
        self.client.cookies.set('evan_agent_session', old, path=BASE)
        self.assertEqual(self.client.get(BASE + '/auth/me').status_code, 401)

    def test_approval_pauses_without_write_then_edits_and_streams(self):
        self.login()
        chat = self.chat()
        pending = self.pending(chat)
        owner = self.service.sessions._items[chat].owner
        self.assertEqual(self.service.knowledge.list_entries(owner), [])
        self.assertEqual(self.client.get(f'{BASE}/conversations/{chat}').json()['pending']['approval_id'], pending['approval_id'])
        self.assertEqual(self.client.post(f'{BASE}/conversations/{chat}/messages', headers=HEADERS, json={'message': '新消息'}).status_code, 409)
        url = f"{BASE}/conversations/{chat}/approvals/{pending['approval_id']}"
        payload = {'decisions': [{'type': 'edit', 'changes': {'content': '我在北京工作，公司：示例公司', 'visibility': 'private', 'status': 'published'}}]}
        reply = self.client.post(url, headers=HEADERS, json=payload)
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(events(reply)[-1]['type'], 'done')
        self.assertEqual(''.join(e['text'] for e in events(reply) if e['type'] == 'delta'), '完成')
        entry = self.service.knowledge.list_entries(owner)[0]
        self.assertIn('示例公司', entry.content)
        self.assertEqual(entry.visibility, 'private')
        self.assertEqual(self.client.post(url, headers=HEADERS, json=payload).status_code, 409)

    def test_approval_tampering_and_cancellation(self):
        self.login()
        chat = self.chat()
        pending = self.pending(chat)
        url = f"{BASE}/conversations/{chat}/approvals/{pending['approval_id']}"
        r = self.client.post(url, headers=HEADERS, json={'decisions': [{'type': 'edit', 'changes': {'owner_id': 'other'}}]})
        self.assertEqual(r.status_code, 400)
        with TestClient(self.app) as other:
            other.post(BASE + '/auth/guest', headers=HEADERS)
            self.assertEqual(other.post(url, headers=HEADERS, json={'decisions': [{'type': 'approve'}]}).status_code, 403)
        self.assertEqual(self.client.delete(url, headers=HEADERS).status_code, 200)
        self.assertIsNone(self.client.get(f'{BASE}/conversations/{chat}').json()['pending'])
        self.assertEqual(list(self.service.sessions.checkpointer.list(None)), [])
        self.assertEqual(self.service.knowledge.list_entries(self.service.sessions._items[chat].owner), [])

    def test_reject_does_not_write(self):
        self.login()
        chat = self.chat()
        pending = self.pending(chat)
        r = self.client.post(f"{BASE}/conversations/{chat}/approvals/{pending['approval_id']}", headers=HEADERS,
                             json={'decisions': [{'type': 'reject'}]})
        self.assertEqual(events(r)[-1]['type'], 'done')
        self.assertEqual(self.service.knowledge.list_entries(self.service.sessions._items[chat].owner), [])

    def test_logout_clears_pending_and_blocks_old_cookie(self):
        self.login()
        chat = self.chat()
        pending = self.pending(chat)
        owner = self.service.sessions._items[chat].owner
        token = self.client.cookies.get('evan_agent_session')
        self.client.post(BASE + '/auth/logout', headers=HEADERS)
        self.assertFalse(owner.is_owner)
        self.client.cookies.set('evan_agent_session', token, path=BASE)
        r = self.client.post(f"{BASE}/conversations/{chat}/approvals/{pending['approval_id']}", headers=HEADERS,
                             json={'decisions': [{'type': 'approve'}]})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(list(self.service.sessions.checkpointer.list(None)), [])


if __name__ == '__main__':
    unittest.main()
