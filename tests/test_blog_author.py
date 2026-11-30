"""使用临时身份和模拟 Java 接口验证发布权限、文章格式与重复调用。"""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from langchain_core.messages import HumanMessage
from evan_agent.auth import AuthContext
from evan_agent.blog_author import deliver_blog, wants_publication, SEPARATOR


class BlogAuthorTests(unittest.TestCase):
    def test_intent(self):
        self.assertTrue(wants_publication('帮我发布一篇博客 用于解释工作流是什么，在agent中的作用，以及如何实现，实现原理等知识'))
        self.assertTrue(wants_publication('发布博客：工作流是什么？'))
        self.assertTrue(wants_publication('帮我写一篇 RAG 文档并发布到我的博客'))
        self.assertFalse(wants_publication('写一篇 RAG 文档'))
        self.assertFalse(wants_publication('发布博客：先不要发布这篇文章'))
        self.assertTrue(wants_publication('写一篇介绍rag原理的博客放到博客文章里面'))
        self.assertTrue(wants_publication('把刚才的文章发布到博客'))
        self.assertFalse(wants_publication('写一篇介绍rag原理的博客，不要放到博客文章里面'))
        self.assertFalse(wants_publication('如何把文章发布到博客？'))

    def test_actual_owner_request_exposes_tool(self):
        from langchain.agents import create_agent
        from langchain_core.messages import AIMessage
        from test_persona import RecordingModel
        from evan_agent.persona import PersonaMiddleware
        from evan_agent.blog_workflow import make_publish_tool
        from pathlib import Path
        model = RecordingModel(responses=[AIMessage(content='准备生成')])
        agent = create_agent(model=model, tools=[make_publish_tool(model, Path("."))], middleware=[PersonaMiddleware()], context_schema=AuthContext)
        question = HumanMessage(content='写一篇介绍rag原理的博客放到博客文章里面')
        owner = AuthContext('s', 'owner', 'owner', time.monotonic()+60)
        agent.invoke({'messages': [question]}, context=owner)
        self.assertIn('publish_blog', model.tool_names)
        model.tool_names = []
        agent.invoke({'messages': [question]}, context=AuthContext.guest())
        self.assertNotIn('publish_blog', model.tool_names)

    def test_publish_then_retry(self):
        turn = HumanMessage(content='发布博客：介绍混合检索', id='message-1')
        runtime = SimpleNamespace(context=AuthContext.guest(), state={'messages': [turn]})
        args = ('混合检索', 'Hybrid retrieval', '中文摘要', 'Summary', '中文正文', 'English body', 2, [9], runtime)
        with self.assertRaises(PermissionError):
            deliver_blog(*args)
        runtime.context = AuthContext('s', 'owner', 'owner', time.monotonic()+60)
        articles = []
        def respond(request):
            import json
            path = request.url.path
            if path.endswith('/filters'):
                return httpx.Response(200, json={'categories':[{'id':2}], 'tags':[{'id':9}]})
            if path.endswith('/login'):
                return httpx.Response(200, json={'success':True})
            if path == '/api/articles':
                articles.append(json.loads(request.content))
                return httpx.Response(200, json=articles[-1])
            return httpx.Response(200, json=articles[0]) if articles else httpx.Response(404)
        client = httpx.Client
        with patch.dict('os.environ', {'BLOG_ADMIN_USERNAME':'test','BLOG_ADMIN_PASSWORD':'test'}), patch('evan_agent.blog_author.httpx.Client', side_effect=lambda **kw: client(transport=httpx.MockTransport(respond),**kw)):
            self.assertEqual(deliver_blog(*args)['status'], 'published')
            self.assertEqual(deliver_blog(*args)['status'], 'already_published')
            self.assertEqual(len(articles), 1)
            self.assertEqual(articles[0]['content'], '中文正文'+SEPARATOR+'English body')

class ChapterWorkflowTests(unittest.TestCase):
    def test_truncated_translation_resumes_without_rewriting_chinese_or_posting_twice(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock
        from langchain_core.messages import AIMessage
        from evan_agent.blog_workflow import make_publish_tool

        source = '## 一\n原文\n\n## 二\n```python\n# 代码内的标题\n```'
        turn = HumanMessage(content='发布博客：'+source, id='first')
        ctx = AuthContext('s','owner','owner',time.monotonic()+60,conversation_id='chat')
        runtime = SimpleNamespace(context=ctx,state={'messages':[turn]})
        def reply(body, reason='end_turn'):
            return AIMessage(content=body,response_metadata={'stop_reason':reason})
        end = '<!-- SECTION_COMPLETE -->'
        writer = Mock()
        writer.bind.return_value.invoke.side_effect = [
            reply('First'+end),reply('partial','max_tokens'),TimeoutError(),
            reply('Second','max_tokens'),reply(' part'+end)]
        with TemporaryDirectory() as tmp, patch('evan_agent.blog_workflow.deliver_blog',return_value={'status':'published','url':'test'}) as send:
            def run():
                tool = make_publish_tool(writer,Path(tmp))
                return tool.func('标题','Title','摘要','Intro',[],1,[2],runtime,'current','## 一')
            self.assertIn('error',run())
            send.assert_not_called()
            runtime.state['messages']=[HumanMessage(content=turn.content,id='resend')]
            self.assertEqual(run()['status'],'published')
            self.assertEqual(run()['status'],'published')
            send.assert_called_once()
            self.assertEqual(send.call_args.args[4], source)
            self.assertEqual(send.call_args.args[5], 'First\n\nSecond part')
            self.assertEqual(writer.bind.return_value.invoke.call_count,5)
