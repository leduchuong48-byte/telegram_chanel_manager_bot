from __future__ import annotations

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class ContentOpsPageTest(unittest.TestCase):
    def test_main_has_content_ops_routes(self) -> None:
        main_py = (ROOT / 'app/main.py').read_text(encoding='utf-8')
        self.assertIn('@app.get("/content_ops"', main_py)
        self.assertIn('"content_ops.html"', main_py)
        self.assertIn('@app.get("/content_ops_docs"', main_py)
        self.assertIn('"content_ops_docs.html"', main_py)

    def test_base_nav_has_content_ops_entry(self) -> None:
        base_html = (ROOT / 'app/templates/base.html').read_text(encoding='utf-8')
        self.assertIn('href="/content_ops"', base_html)
        self.assertIn('内容治理', base_html)

    def test_content_ops_template_has_real_group_scan_console(self) -> None:
        template = (ROOT / 'app/templates/content_ops.html').read_text(encoding='utf-8')
        self.assertIn('消息风险检查', template)
        self.assertIn('V1 真实群组操作台', template)
        self.assertIn('选择群组（仅显示可维护目标）', template)
        self.assertIn('最近 50 条', template)
        self.assertIn('最近 300 条', template)
        self.assertIn('全量扫描（可访问范围）', template)
        self.assertIn('自定义条数', template)
        self.assertIn('发起真实扫描', template)
        self.assertIn('取消扫描', template)
        self.assertIn('当前群组', template)
        self.assertIn('当前范围', template)
        self.assertIn('当前阶段', template)
        self.assertIn('当前模型', template)
        self.assertNotIn('触发规则初筛', template)
        self.assertNotIn('触发 AI 二次处理', template)

    def test_content_ops_template_has_review_actions(self) -> None:
        template = (ROOT / 'app/templates/content_ops.html').read_text(encoding='utf-8')
        self.assertIn('风险判断', template)
        self.assertIn('判断原因', template)
        self.assertIn('建议处理', template)
        self.assertIn('判断把握', template)
        self.assertIn('补充说明', template)
        self.assertIn('放行', template)
        self.assertIn('拦截', template)
        self.assertIn('确认净化', template)
        self.assertIn('误伤反馈', template)
        self.assertIn('处理记录', template)

    def test_content_ops_template_has_reason_labels_for_ops(self) -> None:
        template = (ROOT / 'app/templates/content_ops.html').read_text(encoding='utf-8')
        self.assertIn('function reasonLabel', template)
        self.assertIn('adult_channel_matrix', template)
        self.assertIn('adult_variant_lure', template)
        self.assertIn('命中屏蔽词', template)

    def test_content_ops_template_has_rule_candidates_console(self) -> None:
        template = (ROOT / 'app/templates/content_ops.html').read_text(encoding='utf-8')
        self.assertIn('规则候选池', template)
        self.assertIn('候选值', template)
        self.assertIn('候选类型', template)
        self.assertIn('刷新候选', template)
        self.assertIn('候选状态：全部', template)
        self.assertIn('待处理', template)
        self.assertIn('已批准', template)
        self.assertIn('已拒绝', template)
        self.assertIn('id="ruleCandidatesCountPending"', template)
        self.assertIn('id="ruleCandidatesCountApproved"', template)
        self.assertIn('id="ruleCandidatesCountRejected"', template)
        self.assertIn('data-status-filter="pending"', template)
        self.assertIn('data-status-filter="approved"', template)
        self.assertIn('data-status-filter="rejected"', template)
        self.assertIn('updateStatusFilterFromStats', template)
        self.assertIn('showToast', template)
        self.assertIn('progress_percent', template)
        self.assertIn('eta_seconds', template)
        self.assertIn('phase', template)
        self.assertIn('批准入库', template)
        self.assertIn('拒绝', template)
        self.assertIn('id="ruleCandidatesStatusFilter"', template)
        self.assertIn('id="ruleCandidatesTableBody"', template)
        self.assertIn('候选类型不支持入黑名单', template)

    def test_content_ops_template_keeps_required_endpoints(self) -> None:
        template = (ROOT / 'app/templates/content_ops.html').read_text(encoding='utf-8')
        self.assertIn('/api/content-ops/scan-targets', template)
        self.assertIn('/api/content-ops/scan-jobs', template)
        self.assertIn('/api/content-ops/scan-jobs/', template)
        self.assertIn('/cancel', template)
        self.assertIn('/api/content-ops/result-actions', template)
        self.assertIn('/api/content-ops/ad-decisions', template)
        self.assertIn('/api/content-ops/rule-candidates', template)
        self.assertIn('/api/content-ops/rule-candidates/', template)
        self.assertIn('/api/content-ops/blacklist', template)
        self.assertIn('/api/content-ops/blacklist/export', template)
        self.assertIn('/api/content-ops/blacklist/import', template)
        self.assertIn('id="adResultTableBody"', template)
        self.assertIn('id="adActionFilter"', template)
        self.assertIn('id="adPageNextBtn"', template)
        self.assertIn('id="adPagePrevBtn"', template)
        self.assertIn('/content_ops_docs', template)


if __name__ == '__main__':
    unittest.main()
