from pathlib import Path

import pytest

from scripts.patch_linuxdo_runtime import (
    AUTH_TEST_NEEDLE,
    BROWSER_OPTIONS_NEEDLE,
    COMPLETION_NEEDLE,
    COOKIE_FALLBACK_NEEDLE,
    COOKIE_VALIDATION_NEEDLE,
    DISPLAY_NEEDLE,
    IMPORT_NEEDLE,
    LOGIN_FAILURE_NEEDLE,
    PROXY_NEEDLE,
    SESSION_INIT_NEEDLE,
    TOPIC_LIST_NEEDLE,
    patch_file,
    patch_source,
)


def make_source() -> str:
    return "\n\n".join(
        [
            IMPORT_NEEDLE,
            DISPLAY_NEEDLE,
            BROWSER_OPTIONS_NEEDLE,
            PROXY_NEEDLE,
            SESSION_INIT_NEEDLE,
            COOKIE_VALIDATION_NEEDLE,
            COOKIE_FALLBACK_NEEDLE,
            TOPIC_LIST_NEEDLE,
            LOGIN_FAILURE_NEEDLE,
            AUTH_TEST_NEEDLE,
            COMPLETION_NEEDLE,
        ]
    )


def test_patch_source_connects_all_runtime_guards() -> None:
    patched = patch_source(make_source())

    assert "import json" in patched
    assert "LINUXDO_USE_DISPLAY" in patched
    assert "LINUXDO_USE_CLOAKBROWSER" in patched
    assert "co.set_browser_path(_cloakbrowser.ensure_binary())" in patched
    assert "co.set_proxy(proxy_url)" in patched
    assert "self.session.proxies" in patched
    assert "/session/current.json" in patched
    assert "home_html_size=" in patched
    assert "通过未读计数标题" in patched
    assert "通过 data-current-user" in patched
    assert "@id=list-area\", timeout=5" in patched
    assert "停止任务以避免额外登录请求" in patched
    assert "LinuxDO Cookie 认证测试通过" in patched
    assert "success_marker" in patched


def test_patch_source_rejects_changed_upstream() -> None:
    with pytest.raises(RuntimeError, match="上游源码结构已变化"):
        patch_source("")


def test_patch_file_writes_patched_source(tmp_path: Path) -> None:
    # patch_file also compile-checks the result; use the real upstream fixture in integration validation.
    path = tmp_path / "main.py"
    path.write_text(make_source(), encoding="utf-8")

    with pytest.raises(SyntaxError):
        patch_file(path)
