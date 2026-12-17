from __future__ import annotations

from pathlib import Path


def test_login_page_does_not_blind_redirect_with_stale_token() -> None:
    tpl = (Path(__file__).resolve().parents[1] / 'app/templates/login.html')
    html = tpl.read_text(encoding='utf-8')
    blind_redirect_snippet = """if (token) {
                window.location.href = '/';
            }"""
    assert blind_redirect_snippet not in html
    assert '/api/users/me' in html
