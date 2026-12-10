"""核对跨档案主题的出处、权限，以及修改与删除后的可见性。"""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from evan_agent.archive_wiki import compile_one
from evan_agent.auth import AuthContext
from evan_agent.policies import Policies


class Model:
    async def ainvoke(self, messages):
        passage=json.loads(messages[-1][1])[0]
        return SimpleNamespace(text=json.dumps([dict(topic='旅行意外',summary='出行时核对保障范围',
            aliases=['出差受伤'],index=0,quote=passage['text'])]))


class WikiTests(unittest.IsolatedAsyncioTestCase):
    async def test_shared_topic_respects_source_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            docs=Policies(Path(folder)/'docs.db')
            owner=AuthContext('test','owner','owner',time.monotonic()+120)
            guest=AuthContext.guest()
            keys=[]
            for visibility in ['public','private']:
                key=docs.import_file(owner,visibility+'.txt',(visibility+'条款原文').encode())['id']
                docs.confirm(owner,key,visibility,'',visibility=visibility)
                keys.append(key)
                await compile_one(docs.path,Model())
            self.assertEqual(len(docs.wiki_topics(owner)['旅行意外']),2)
            result=docs.match(guest,'出差受伤')
            self.assertEqual([h['excerpt'] for h in result['matches']],['public条款原文'])
            docs.confirm(owner,keys[0],'新标题','',visibility='private')
            self.assertFalse(docs.wiki_topics(guest))
            self.assertEqual(len(docs.wiki_topics(owner)['旅行意外']),1)
            docs.remove(owner,keys[1])
            self.assertFalse(docs.wiki_topics(owner))
