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

    def test_old_empty_pdf_is_repaired_and_incident_finds_source_page(self):
        import sqlite3
        from unittest.mock import patch
        with TemporaryDirectory() as root:
            owner = AuthContext('test','owner','owner',time.monotonic()+120)
            store = Policies(Path(root)/'test.db')
            with patch.object(store, 'extract_path', return_value=[]):
                key = store.import_file(owner,'保单.pdf',b'fixture')['id']
            store.confirm(owner,key,'赠险','随车赠送')
            with sqlite3.connect(store.path) as db:
                db.execute('UPDATE policies SET clause_index=NULL WHERE id=?',(key,))
            with patch.object(store,'extract_path',return_value=[['第4页','意外医疗：骨折可申请保险金。']]):
                store.rebuild_legacy_indexes()
            hit = store.match(owner,'我昨天崴脚了')['matches'][0]
            self.assertEqual(hit['source'],'第4页')
            self.assertIn('骨折',hit['excerpt'])
            self.assertFalse(store.match(AuthContext.guest(),'崴脚')['matches'])

    def test_reader_preserves_full_section_and_neighboring_exception(self):
        with TemporaryDirectory() as root:
            owner=AuthContext('test','owner','owner',time.monotonic()+120)
            store=Policies(Path(root)/'test.db')
            lines=['示例正文']*7+['第八处'+('甲'*900)+'末尾金额','续条：责任免除']
            key=store.import_file(owner,'条款.txt','\n'.join(lines).encode())['id']
            store.confirm(owner,key,'条款','')
            page=store.preview(owner,key,7)
            self.assertEqual(page['current'],['第8行',lines[7]])
            text=store.read(owner,key,0,'第8行')['content']
            self.assertIn('末尾金额',text)
            self.assertIn('续条：责任免除',text)

    def test_word_and_excel_extract_locations(self):
        for ext,filename,xml in [
            ('.docx','word/document.xml','<doc><p><r><t>保险责任</t></r></p></doc>'),
            ('.xlsx','xl/worksheets/sheet1.xml','<sheet><row r="2"><c t="inlineStr"><is><t>保险责任</t></is></c></row></sheet>')]:
            buf=BytesIO()
            with zipfile.ZipFile(buf,'w') as z:z.writestr(filename,xml)
            self.assertIn('保险责任',extract(buf.getvalue(),ext)[0][1])
