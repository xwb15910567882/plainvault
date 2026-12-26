"""Public personal-profile cold-start guidance contract; no private data."""
from pathlib import Path
import unittest
ROOT=Path(__file__).resolve().parents[2]
def content(path):return (ROOT/path).read_text(encoding='utf-8')
class ProfileEntryDocsTests(unittest.TestCase):
    def test_authorized_dual_entry_and_no_full_profile(self):
        text=content('vault/AGENTS.md')
        self.assertLessEqual(len(text.splitlines()),30)
        for phrase in ('首次接入','个人档案','L1 标题地图','按需','普通问答','禁止全文'):
            self.assertIn(phrase,text)
    def test_copy_prompt_has_explicit_profile_path_and_auth(self):
        text=content('vault/COPY_TO_YOUR_AGENT.md')
        for phrase in ('个人档案','L1 标题地图','按需','普通问答','MANUAL_CONTEXT','禁止全文'):
            self.assertIn(phrase,text)
    def test_workflow_demonstrates_safe_subset_and_candidate_pipeline(self):
        text=content('docs/workflow.md')
        for phrase in ('python -B -m ops read-user --root vault','--section','非敏感个人背景','AI使用习惯','工作方式与协作偏好','不自动入库','主动导出'):
            self.assertIn(phrase,text)
    def test_policy_explicitly_limits_new_categories_and_identity(self):
        text=content('vault/AI-POLICY.md')
        for phrase in ('真实身份标识','非敏感个人背景','AI使用习惯','工作方式与协作偏好','旧档案','不猜分级'):
            self.assertIn(phrase,text)
    def test_skill_does_not_mandate_profile_loading(self):
        text=content('skills/knowledge-system-workflow/SKILL.md')
        for phrase in ('首次接入','确需个人','L1 标题地图','普通问答'):
            self.assertIn(phrase,text)
if __name__=='__main__':unittest.main()
