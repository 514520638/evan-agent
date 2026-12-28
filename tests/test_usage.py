import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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
            meter.assert_any_call('档案 Wiki',{'total_tokens':5},model=None)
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
