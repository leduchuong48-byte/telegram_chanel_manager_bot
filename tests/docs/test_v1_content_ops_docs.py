from __future__ import annotations

from pathlib import Path


def test_docs_cover_v1_real_scan_console_scope() -> None:
    root = Path(__file__).resolve().parents[2]
    files = [
        root / 'README.md',
        root / 'WEB_ADMIN_README.md',
        root / 'docs/operations/2026-04-18-operations-manual-ad-scan-cleanup-center-v1.md',
        root / 'docs/plans/2026-04-18-real-webui-ad-cleaning-console-v1-implementation-plan.md',
    ]

    joined = "\n".join(p.read_text(encoding="utf-8", errors='ignore') for p in files if p.exists())

    assert '真实群' in joined
    assert '放行' in joined
    assert '拦截' in joined
    assert '确认净化' in joined
    assert '全局统一模型' in joined
    assert '/content_ops_docs' in joined
