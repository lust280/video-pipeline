import asyncio

import httpx

import main


def get(path):
    async def go():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path)
    return asyncio.run(go())


def test_index_is_revalidated_and_assets_carry_the_build(monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abcdef1234567890")
    res = get("/")
    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-cache, must-revalidate"
    assert 'src="app.js?v=abcdef12"' in res.text
    assert 'href="style.css?v=abcdef12"' in res.text
    assert 'id="side-profile"' in res.text and 'id="side-name"' in res.text
    assert 'Войти через Google' in res.text and 'Регистрация' in res.text
    assert 'Сменить аккаунт' in res.text and '>Выйти<' in res.text
    assert 'id="settings-button"' in res.text


def test_app_js_imports_api_with_the_build_and_is_never_cached(monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abcdef1234567890")
    res = get("/app.js?v=abcdef12")
    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-cache, must-revalidate"
    assert "from './api.js?v=abcdef12'" in res.text
    assert "sw.js?v=" in res.text
    assert "function renderSideProfile" in res.text
    assert "Баланс · Безлимит" in res.text
    assert "name.textContent = 'Гость'" in res.text
    assert "$('side-profile').onclick = openAccount" in res.text
    assert "switchAccount.hidden = false" in res.text
    assert "logoutButton.hidden = false" in res.text
    assert res.headers["content-type"].startswith("text/javascript")


def test_service_worker_css_and_spa_fallback_are_revalidated():
    for path in ("/sw.js", "/style.css", "/api.js", "/some/deep/link"):
        res = get(path)
        assert res.status_code == 200, path
        assert res.headers["cache-control"] == "no-cache, must-revalidate", path


def test_health_reports_the_same_build_id(monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abcdef1234567890")
    assert get("/api/health").json()["build"] == "abcdef12"
    assert "abcdef12" in get("/").text
