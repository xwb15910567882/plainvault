"""Synthetic six-heading profile regression; no real vault or account."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ops.governance import run_init
from ops.layout import V2_ROOTS
from ops.profile import APPROVED_L1_SECTIONS, run_read_user

REPO_ROOT=Path(__file__).resolve().parents[2]
OLD=('工作语言与输出偏好','常用工作节奏','长期关注主题')
NEW=('非敏感个人背景','AI使用习惯','工作方式与协作偏好')
ALL=OLD+NEW
SENTINEL='SYNTHETIC-L2-NOT-RETURNABLE-771'
def doc(titles,bodies=None):
    bodies=ALL if bodies is None else bodies
    return '# 虚构档案\n\n## L1 标题地图\n'+'\n'.join('- `'+t+'`' for t in titles)+'\n\n'+''.join('## '+t+'\n\n虚构内容 '+str(ALL.index(t))+'\n\n' for t in bodies)+'## L2 敏感分区\n'+SENTINEL+'\n'

class ProfileL1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='plainvault-profile-test-')
        self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name)
        self.vault=self.base/'legacy'
        self.vault.mkdir()
        (self.vault/'projects').mkdir()
        (self.vault/'personal').mkdir()
        self.user=self.vault/'personal'/'USER.md'
    def put(self,text):
        self.user.write_text(text,encoding='utf8')
    def read(self,title=None):
        r,c=run_read_user(str(self.vault),section=title)
        self.assertNotIn(SENTINEL,json.dumps(r,ensure_ascii=False))
        return r,c
    def rejected(self,title,reason=None):
        r,c=self.read(title)
        self.assertEqual(c,1,r)
        self.assertNotIn('content',r)
        if reason:self.assertEqual(r['reason'],reason,r)
    def test_six_exact_whitelist_and_six_registered_reads(self):
        self.assertEqual(APPROVED_L1_SECTIONS,frozenset(ALL))
        self.put(doc(ALL))
        before=self.user.read_bytes()
        r,c=self.read();self.assertEqual(c,0,r)
        self.assertEqual(r['l1_map'],sorted(ALL));self.assertNotIn('content',r)
        self.assertNotIn('虚构内容',json.dumps(r,ensure_ascii=False))
        for i,t in enumerate(ALL):
            with self.subTest(title=t):
                r,c=self.read(t);self.assertEqual(c,0,r)
                self.assertEqual(r['section'],t)
                self.assertEqual(r['content'],'虚构内容 '+str(i)+'\n')
        self.assertEqual(self.user.read_bytes(),before)
    def test_old_three_subset_remains_read_only_no_implicit_new_titles(self):
        self.put(doc(OLD))
        before=self.user.read_bytes()
        r,c=self.read();self.assertEqual(c,0,r);self.assertEqual(r['l1_map'],sorted(OLD))
        for t in OLD:
            self.assertEqual(self.read(t)[1],0,t)
        for t in NEW:
            self.rejected(t,'SECTION_NOT_ALLOWED')
        self.assertEqual(before,self.user.read_bytes())
    def test_exact_double_whitelist_and_missing_title(self):
        self.put(doc(ALL))
        for t in ('非敏感背景','AI使用','工作方式','工作方式与协作偏好（另）','L2 敏感分区','USER.md','*'):
            self.rejected(t,'SECTION_NOT_ALLOWED')
        for t in NEW:
            self.put(doc((t,),bodies=OLD))
            self.rejected(t,'HEADING_NOT_FOUND')
        self.put(doc(('未批准栏目',),bodies=ALL))
        self.rejected(None,'USER_L1_MAP_UNAPPROVED_ENTRY')
    def test_duplicate_map_and_duplicate_heading_rejected(self):
        for t in NEW:
            self.put(doc((t,t)))
            self.rejected(t,'USER_L1_MAP_DUPLICATE')
            self.put(doc((t,))+f'\n## {t}\n{SENTINEL}\n')
            self.rejected(t,'DUPLICATE_HEADING')
        self.put(doc(OLD)+'\n## L1 标题地图\n- AI使用习惯\n')
        self.rejected(None,'USER_L1_MAP_INVALID')
    def test_fenced_map_declaration_ignored_indented_and_nested_map_rejected(self):
        self.put('## L1 标题地图\n- 常用工作节奏\n```markdown\n- AI使用习惯\n```\n'+
                 '## 常用工作节奏\n虚构内容\n## AI使用习惯\n'+SENTINEL+'\n')
        r,c=self.read();self.assertEqual(c,0,r);self.assertEqual(r['l1_map'],['常用工作节奏'])
        self.rejected('AI使用习惯','SECTION_NOT_ALLOWED')
        for declaration in ('    - AI使用习惯','### L2个人信息\n- AI使用习惯','### 未明确归属\n- AI使用习惯'):
            self.put('## L1 标题地图\n'+declaration+'\n## AI使用习惯\n'+SENTINEL+'\n')
            self.rejected('AI使用习惯')
    def test_sensitive_ancestor_and_nested_scope_rejected(self):
        for heading in ('# L2个人信息','# L3 凭据','# 隐私资料','L2个人信息\n====='):
            self.put('## L1 标题地图\n- 非敏感个人背景\n'+heading+'\n## 非敏感个人背景\n'+SENTINEL+'\n')
            self.rejected('非敏感个人背景')
        for hidden in ('### L2个人信息','### AI使用习惯','```text\nL3 凭据'):
            self.put('## L1 标题地图\n- 非敏感个人背景\n## 非敏感个人背景\n'+hidden+'\n'+SENTINEL+'\n')
            self.rejected('非敏感个人背景')
    def test_setext_sibling_cannot_be_read_as_declared_atx_body(self):
        self.put('## L1 标题地图\n- 常用工作节奏\n## 常用工作节奏\n虚构公开内容\n\n'
                 'AI使用习惯\n---\nUNDECLARED_SECTION_BODY_887\n')
        payload,code=self.read('常用工作节奏')
        self.assertEqual(code,1,payload)
        self.assertNotIn('UNDECLARED_SECTION_BODY_887',json.dumps(payload,ensure_ascii=False))
        self.put('## L1 标题地图\n- AI使用习惯\n## AI使用习惯\n虚构公开内容\n\n'
                 'AI使用习惯\n---\nUNDECLARED_SECTION_BODY_887\n')
        self.rejected('AI使用习惯')
    def test_nonvisible_comment_or_frontmatter_cannot_declare_l1(self):
        fake='## L1 标题地图\n- AI使用习惯\n## AI使用习惯\nHIDDEN_FIXTURE_BODY_321\n'
        for hidden in ('<!--\n'+fake+'-->\n','---\n'+fake+'---\n'):
            self.put(hidden+'# 虚构资料\n')
            self.rejected('AI使用习惯')
    def test_new_install_both_layouts_actual_manifest(self):
        for layout,profile in (('legacy','personal/USER.md'),('v2',V2_ROOTS['profile']+'/USER.md')):
            with self.subTest(layout=layout):
                target=self.base/('init-'+layout)
                target.mkdir()
                p,c=run_init(str(target),layout=layout,package_root=REPO_ROOT)
                self.assertEqual(c,0,p)
                vault=target/'vault';user=vault/profile
                before=user.read_bytes()
                got,code=run_read_user(str(vault),requested_layout=layout)
                self.assertEqual(code,0,got)
                self.assertEqual(got['l1_map'],sorted(ALL))
                for title in ALL:
                    payload,status=run_read_user(str(vault),section=title,requested_layout=layout)
                    self.assertEqual(status,0,payload)
                    self.assertIn('虚构占位',payload['content'])
                    self.assertNotIn('SYNTHETIC-L2-PLACEHOLDER',payload['content'])
                self.assertEqual(before,user.read_bytes())
if __name__=='__main__':unittest.main()
