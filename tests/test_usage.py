import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch, ANY

from evan_agent.archive_wiki import compile_one
from evan_agent.auth import AuthContext
from evan_agent.policies import Policies
from evan_agent.usage import report, ZONE


class UsageTests(unittest.IsolatedAsyncioTestCase):
    async def test_pause_and_resume_wiki(self):
        with tempfile.TemporaryDirectory() as tmp, patch('evan_agent.archive_wiki.record') as meter:
            store=Policies(Path(tmp)/'archive.db')
            owner=AuthContext('test','owner','owner',time.monotonic()+120)
            key=store.import_file(owner,'example.txt',b'a'*6500)['id']
            store.confirm(owner,key,'example','')
            ok=SimpleNamespace(text='[]',usage_metadata={'total_tokens':10})
            broken=SimpleNamespace(text='{',usage_metadata={'total_tokens':5})
            model=SimpleNamespace(ainvoke=AsyncMock(side_effect=[ok,broken,ok]))
            await compile_one(store.path,model)
            self.assertFalse(await compile_one(store.path,model))
            self.assertEqual(model.ainvoke.await_count,2)
            meter.assert_any_call('档案 Wiki',{'total_tokens':5},model=None,batch=2,batches=2,pages=1,characters=ANY,duration_ms=ANY)
            self.assertEqual(store.paused_wiki(owner)[0]['completed'],1)
            with self.assertRaises(PermissionError):
                store.resume_wiki(AuthContext.guest(),key)
            self.assertTrue(store.resume_wiki(owner,key))
            self.assertTrue(await compile_one(store.path,model))
            self.assertEqual(model.ainvoke.await_count,3)
            self.assertFalse(store.paused_wiki(owner))

    def test_missing_usage_is_not_billed_as_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            now=datetime.now(ZONE)
            rows=[dict(timestamp=now.isoformat(),event='model.end',role='guest',usage=usage)
                  for usage in [None,{'input_tokens':12,'output_tokens':3}]]
            (Path(tmp)/(now.date().isoformat()+'.jsonl')).write_text('\\n'.join(map(json.dumps,rows)).replace('\\n','\n'))
            row=report(1,Path(tmp))['rows'][0]
            self.assertEqual((row['total'],row['unknown'],row['calls']),(15,1,2))

    def test_trace_budget_and_reports_do_not_count_tool_steps_twice(self):
        from evan_agent import monitor
        from datetime import timedelta
        from contextlib import closing
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            today=datetime.now(ZONE).date()
            monitor.configure(root,{'daily':15,'turn':14})
            with monitor.trace(root,'guest','演示 sk-example1234',actor='test') as context:
                monitor.budget()
                monitor.capture({'event':'model.end','requested_model':'MiniMax-M4',
                                 'usage':{'input_tokens':10,'output_tokens':5,'total_tokens':15}})
                monitor.capture({'event':'tool.end','tool':'search_personal_knowledge'})
                with self.assertRaises(monitor.BudgetReached):
                    monitor.budget()
                chain=monitor.details(root,'','','',0,context['trace'])
                self.assertEqual(chain['total'],15)
                self.assertEqual(chain['count'],2)
                self.assertNotIn('sk-example1234',str(chain))
                self.assertAlmostEqual(chain['cost'],.00015)
                from evan_agent.middleware import AuditWriter, AuditMiddleware
                middleware=AuditMiddleware(AuditWriter(root/'audit'))
                request=SimpleNamespace(tool_call={'name':'lookup'},tool=SimpleNamespace(metadata={'mcp_server_name':'demo'}),
                                        runtime=SimpleNamespace(context=AuthContext.guest()),state={})
                middleware.wrap_tool_call(request,lambda req: SimpleNamespace(status='success'))
                tools=monitor.details(root,'MCP 工具',str(today),str(today),0,'')
                self.assertEqual(tools['items'][0]['extras']['mcp'],'demo')
                self.assertEqual(tools['items'][0]['trace'],context['trace'])
            self.assertEqual(len(monitor.overview(root)['alerts']),2)
            with closing(monitor.connect(root)) as db,db:
                db.execute('UPDATE events SET day=?',(str(today-timedelta(days=1)),))
            monitor.maintain(root)
            monitor.maintain(root)
            overview=monitor.overview(root)
            self.assertEqual(len(overview['reports']),2)
            daily=next(r for r in overview['reports'] if r['period'].startswith('日报'))
            self.assertEqual(daily['rows'][0]['tokens'],15)
