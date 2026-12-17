from __future__ import annotations

from pathlib import Path


def test_tags_template_contains_ai_cleanup_tabs_and_controls() -> None:
    tpl = (Path(__file__).resolve().parents[1] / 'app/templates/tags.html')
    html = tpl.read_text(encoding='utf-8')
    assert '标签总览' in html
    assert '别名规则' in html
    assert 'AI 智能清理' in html
    assert 'id="tagsInput"' in html
    assert 'id="previewBtn"' in html
    assert 'id="loadSessionBtn"' in html
    assert 'id="suggestionsTable"' in html
    assert 'id="acceptSelectedBtn"' in html
    assert 'id="rejectSelectedBtn"' in html
    assert 'id="editSelectedBtn"' in html
    assert 'id="applyDryRunBtn"' in html
    assert 'id="applyWriteBtn"' in html
    assert 'id="exportJsonBtn"' in html
    assert 'id="actionFilter"' in html
    assert 'id="decisionFilter"' in html
    assert 'id="confidenceFilter"' in html
    assert 'id="categoryL1Filter"' in html
    assert 'id="categoryL2Filter"' in html
    assert 'id="ruleSourceFilter"' in html
    assert '/api/tag-cleanup/preview' in html
    assert '/api/tag-cleanup/apply' in html
    assert '/api/tag-cleanup/export' in html
    assert 'id="importCurrentGroupTagsBtn"' in html
    assert 'id="cleanupSummary"' in html
    assert 'id="cleanupSummaryText"' in html
    assert 'id="cleanupImportSource"' in html
    assert 'id="cleanupImportSection"' in html
    assert 'id="cleanupSessionSelect"' in html
    assert 'id="cleanupSessionRefreshBtn"' in html
    assert 'id="cleanupSessionLoadBtn"' in html
    assert '/api/tag-cleanup/sessions' in html
