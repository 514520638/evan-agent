"""用虚构条款验证：识别原件、确认后匹配、拒绝访客、原件字节一致。"""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from io import BytesIO
import time
import unittest
import zipfile

from evan_agent.auth import AuthContext
from evan_agent.policies import Policies
from evan_agent.policy_extract import extract


class PolicyTests(unittest.TestCase):
    def test_rider_in_unrelated_main_policy(self):
        with TemporaryDirectory() as root:
            owner=AuthContext('test','owner','owner',time.monotonic()+120)
            store=Policies(Path(root)/'test.db')
            text='主险：机动车保险条款。\n旅行附加责任：驾驶员在旅游期间出现眩晕，须提供就诊证明。'
            imported=store.import_file(owner,'车险.txt',text.encode())
            key=imported['id']
            self.assertTrue(imported['recognized'])
            self.assertTrue(store.import_file(owner,'另一文件名.txt',text.encode())['duplicate'])
            self.assertEqual(store.match(owner,'今天有点头晕')['total_candidates'],0)
            store.confirm(owner,key,'示例车险','')
            hits=store.match(owner,'今天有点头晕')['matches']
            self.assertEqual(len(hits),1)
            self.assertEqual(hits[0]['source'],'第2行')
            self.assertIn('旅游期间',hits[0]['excerpt'])
            self.assertEqual(store.document(owner,key)[1].read_bytes(),text.encode())
            guest=AuthContext.guest()
            self.assertFalse(store.match(guest,'头晕')['matches'])
            store.confirm(owner,key,'公开测试','头晕',visibility='public')
            self.assertTrue(store.match(guest,'头晕')['matches'])
            store.confirm(owner,key,'公开测试','头晕',visibility='private')
            self.assertFalse(store.match(guest,'头晕')['matches'])
            for func,args in [(store.list,()),(store.document,(key,)),(store.confirm,(key,'x','x')),(store.remove,(key,)),(store.import_file,('x.txt',b'x'))]:
                with self.assertRaises(PermissionError):func(guest,*args)
            store.remove(owner,key)
            self.assertEqual(store.match(owner,'头晕')['total_candidates'],0)

    def test_guest_project_question_returns_multiple_public_resume_entries(self):
        with TemporaryDirectory() as root:
            owner = AuthContext('test','owner','owner',time.monotonic()+120)
            store = Policies(Path(root)/'docs.db')
            for title, visibility in [('对外简历','public'), ('内部简历','private')]:
                body = f'{title} 项目经历：课程平台。\n项目职责：交付个人博客。'
                key = store.import_file(owner,title+'.txt',body.encode())['id']
                store.confirm(owner,key,title,'',visibility=visibility)
            hits = store.match(AuthContext.guest(),'你做过哪些项目')['matches']
            self.assertEqual({h['policy'] for h in hits}, {'对外简历'})
            self.assertTrue(any('课程平台' in h['excerpt'] for h in hits))
            self.assertTrue(any('个人博客' in h['excerpt'] for h in hits))

    def test_word_and_excel_extract_locations(self):
        for ext,filename,xml in [
            ('.docx','word/document.xml','<doc><p><r><t>保险责任</t></r></p></doc>'),
            ('.xlsx','xl/worksheets/sheet1.xml','<sheet><row r="2"><c t="inlineStr"><is><t>保险责任</t></is></c></row></sheet>')]:
            buf=BytesIO()
            with zipfile.ZipFile(buf,'w') as z:z.writestr(filename,xml)
            self.assertIn('保险责任',extract(buf.getvalue(),ext)[0][1])
