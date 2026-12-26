"""Synthetic regression for v1.3.1's shared privacy gate.

All token-shaped values are invented fixtures; mock transport only.
No model, server, account, client directory or real personal data is used.
"""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from closeout.privacy import (
    is_safe_for_screening, p3_safe, preview_snippet, MAX_SAFE_TEXT_LEN,
)
from closeout.routing import FullscopeSelector
from extras import local_llm


def _fullwidth(text: str) -> str:
    return ''.join(chr(ord(c)+0xFEE0) if 0x21<=ord(c)<=0x7e else c for c in text)


# Synthetic format markers, not usable credentials.
_GITLAB = 'glpat-' + 'X' * 20
_AWS_ID = 'AKIA' + 'X' * 16
_BASE64_SHAPED = 'Ab+/XyZ1' * 5
_RISK = {
    'bare_gitlab_style_pat': _GITLAB,
    'wrapped_gitlab_style_pat': 'glpat-' + ' '.join(['X'*5]*4),
    'fullwidth_gitlab_style_pat': _fullwidth(_GITLAB),
    'bare_aws_id': _AWS_ID,
    'wrapped_aws_id': 'AKIA ' + '-'.join(['X'*4]*4),
    'fullwidth_aws_id': _fullwidth(_AWS_ID),
    'temporary_aws_id': 'ASIA' + 'X'*16,
    'opaque_base64_shaped': _BASE64_SHAPED,
    'wrapped_base64_shaped': ' '.join(['Ab+/XyZ1']*5),
    'github_style_pat': 'ghp_'+'X'*24,
    'bearer_label': 'Bearer ' + 'X'*16,
    'credential_assignment': '密钥为测试专用占位值',
    'normalized_credential_assignment': 'ａｐｉ＿ｋｅｙ＝DEMOONLY',
    'synthetic_name_label': '姓名：虚构测试者',
    'synthetic_identity_name': '我叫虚构测试者',
    'synthetic_phone': '138 0000 0000',
    'fullwidth_phone': _fullwidth('138-0000-0000'),
    'synthetic_email': 'demo@example.invalid',
    'fullwidth_email': _fullwidth('demo@example.invalid'),
    'invisible_format': '普通文\u200b字',
    'lone_surrogate': '\ud800',
    'oversize': '甲' * (MAX_SAFE_TEXT_LEN + 1),
}
_SAFE = [
    '我长期偏好先给结论，再说明依据。',
    '我习惯每周整理一次学习笔记。',
    '学习时先理解问题，再做适当练习。',
    '我通常用人工智能整理公开资料。',
    '我使用ＡＩ辅助写作，最后由自己确认。',
    '今天先完成一项具体工作。',
    '虚构项目周报整理',
]


class _MockSender:
    def __init__(self):
        self.ready_calls = 0
        self.send_calls = []
    def ready(self):
        self.ready_calls += 1
    def send(self, body):
        self.send_calls.append(body)
        return json.dumps({'candidate_ids':[r['id'] for r in body],'review_ids':[]})


class SharedPrivacyTests(unittest.TestCase):
    def test_standard_risky_formats_refused_everywhere(self):
        for label,text in _RISK.items():
            with self.subTest(label=label):
                self.assertFalse(is_safe_for_screening(text))
                self.assertFalse(p3_safe(text))
                # Both normal preview and title paths must use the same gate,
                # before truncation could conceal the risk from the scan.
                self.assertEqual(preview_snippet(text),'含敏感词预览已隐藏')
                self.assertEqual(preview_snippet(text,is_title=True),'含敏感词预览已隐藏')

    def test_explicit_risk_helper_is_not_generic_p3_or_identity_validation(self):
        from closeout.privacy import has_explicit_sensitive_pattern
        for value in (_GITLAB,_AWS_ID,_BASE64_SHAPED,'姓名：虚构测试者'):
            self.assertTrue(has_explicit_sensitive_pattern(value))
        # Verified structural source IDs still require caller-side provider
        # white-list/provenance checks; this helper is not such authorization.
        self.assertFalse(has_explicit_sensitive_pattern('11111111-1111-1111-1111-111111111111'))
        self.assertFalse(has_explicit_sensitive_pattern('1234567'))
        self.assertFalse(is_safe_for_screening('1234567'))

    def test_plain_ordinary_chinese_still_safe(self):
        for text in _SAFE:
            with self.subTest(text=text):
                self.assertTrue(is_safe_for_screening(text))
                self.assertTrue(p3_safe(text))
                self.assertNotEqual(preview_snippet(text),'含敏感词预览已隐藏')

    def test_preserve_original_even_when_nfkc_used_for_detection(self):
        original='我使用ＡＩ辅助写作，最后由自己确认。'
        self.assertTrue(is_safe_for_screening(original))
        self.assertEqual(preview_snippet(original),original)
        sender=_MockSender()
        self.assertEqual(FullscopeSelector(sender)([original]),['待确认'])
        self.assertEqual(sender.send_calls[0][0]['text'],original)

    def test_selector_fully_prechecks_before_first_request(self):
        sender=_MockSender()
        with self.assertRaisesRegex(ValueError,'PRIVACY_GATE_REQUIRED'):
            FullscopeSelector(sender)(['普通中文']*6+[_GITLAB])
        self.assertEqual(sender.ready_calls,0)
        self.assertEqual(sender.send_calls,[])

    def test_bare_token_never_reaches_sender_even_with_format_normalization(self):
        for value in (_GITLAB,_fullwidth(_GITLAB),_AWS_ID,_BASE64_SHAPED):
            sender=_MockSender()
            with self.assertRaisesRegex(ValueError,'PRIVACY_GATE_REQUIRED'):
                FullscopeSelector(sender)([value])
            self.assertEqual(sender.ready_calls,0)
            self.assertEqual(sender.send_calls,[])

    def test_direct_model_send_rechecks_all_rows_with_same_gate(self):
        sender=local_llm.LoopbackOpenAISender('http://127.0.0.1:8080','dummy-model')
        with patch.object(local_llm,'loopback_request_json') as request:
            for label,value in _RISK.items():
                with self.subTest(label=label),self.assertRaisesRegex(ValueError,'PRIVACY_GATE_REQUIRED'):
                    sender.send([{'id':1,'text':'普通中文','context':''},
                                 {'id':2,'text':value,'context':''}])
            request.assert_not_called()

    def test_opaque_value_in_metadata_never_sent(self):
        sender=local_llm.LoopbackOpenAISender('http://127.0.0.1:8080','dummy-model')
        with patch.object(local_llm,'loopback_request_json') as request:
            with self.assertRaisesRegex(ValueError,'NON_EMPTY_CONTEXT_FORBIDDEN'):
                sender.send([{'id':1,'text':'普通中文','context':_GITLAB}])
            request.assert_not_called()

    def test_model_name_accidentally_filled_with_bare_token_is_blocked(self):
        with patch.object(local_llm,'loopback_request_json') as request:
            with self.assertRaisesRegex(ValueError,'INVALID_MODEL_NAME'):
                local_llm.LoopbackOpenAISender('http://127.0.0.1:8080',_GITLAB)
            request.assert_not_called()
        self.assertEqual(local_llm.LoopbackOpenAISender('http://127.0.0.1:8080','Qwen/Qwen3-4B').model,
                         'Qwen/Qwen3-4B')

    def test_model_prompt_contains_bounded_long_term_rubric_and_keeps_indices(self):
        sender=local_llm.LoopbackOpenAISender('http://127.0.0.1:8080','dummy-model')
        original='我长期使用ＡＩ辅助核对材料。'
        with patch.object(local_llm,'loopback_request_json',
            return_value={'choices':[{'message':{'content':'{"candidate_ids":[1],"review_ids":[]}'}}]}) as request:
            result=sender.send([{'id':1,'text':original}])
        self.assertEqual(json.loads(result),{'candidate_ids':[1],'review_ids':[]})
        payload=json.loads(request.call_args.kwargs['body_bytes'])
        prompt=payload['messages'][0]['content'].lower()
        for phrase in ('long-term','first-person','one-off','untrusted','do not infer','human review'):
            with self.subTest(phrase=phrase): self.assertIn(phrase,prompt)
        self.assertEqual(json.loads(payload['messages'][1]['content']),
                         [{'id':1,'text':original,'context':''}])


if __name__=='__main__':
    unittest.main()
