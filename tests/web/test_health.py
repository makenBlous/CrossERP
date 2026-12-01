"""首页与健康检查。"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi.testclient import TestClient
from pytest import MonkeyPatch
from typer.testing import CliRunner

from crosserp import __version__
from crosserp.cli import app
from crosserp.web.app import create_app


def test_health_ok() -> None:
    response = TestClient(create_app()).get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}
    assert "db" not in response.json()


def test_index_shows_running() -> None:
    response = TestClient(create_app()).get("/", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"].startswith("/login")


def test_htmx_static_served() -> None:
    response = TestClient(create_app()).get("/static/htmx.min.js")
    assert response.status_code == 200
    assert "htmx" in response.text


def test_serve_is_always_localhost(monkeypatch: MonkeyPatch) -> None:
    calls: list[tuple[str, int]] = []

    def fake_run(application: object, *, host: str, port: int) -> None:
        assert application is not None
        calls.append((host, port))

    monkeypatch.setattr("crosserp.cli.uvicorn.run", fake_run)
    runner = CliRunner()

    local = runner.invoke(app, ["serve"])
    assert local.exit_code == 0
    assert "对外开放前请配置 HTTPS 和登录（v0.5）" not in local.stdout  # noqa: RUF001
    assert calls == [("127.0.0.1", 8000)]

    public = runner.invoke(app, ["serve", "--port", "8000"])
    assert public.exit_code == 0
    assert calls == [("127.0.0.1", 8000), ("127.0.0.1", 8000)]


def test_legacy_jinja_disable_flag_keeps_health_and_api_only(tmp_path: Path) -> None:
    db_url = f"sqlite:///{(tmp_path / 'disabled.db').as_posix()}"
    prev_jinja = os.environ.get("CROSSERP_LEGACY_JINJA_ENABLED")
    prev_dist = os.environ.get("CROSSERP_FRONTEND_DIST_DIR")
    os.environ["CROSSERP_LEGACY_JINJA_ENABLED"] = "false"
    os.environ.pop("CROSSERP_FRONTEND_DIST_DIR", None)
    try:
        application = create_app(db_url)
        with TestClient(application) as client:
            health_resp = client.get("/health")
            assert health_resp.status_code == 200
            assert health_resp.json() == {"status": "ok", "version": __version__}
            assert health_resp.headers["content-security-policy"] == "default-src 'self'"

            api_resp = client.get("/api/v1/auth/me")
            assert api_resp.status_code == 401
            assert api_resp.headers["content-type"].startswith("application/json")

            login_resp = client.get("/login", follow_redirects=False)
            assert login_resp.status_code == 404
    finally:
        if prev_jinja is None:
            os.environ.pop("CROSSERP_LEGACY_JINJA_ENABLED", None)
        else:
            os.environ["CROSSERP_LEGACY_JINJA_ENABLED"] = prev_jinja
        if prev_dist is not None:
            os.environ["CROSSERP_FRONTEND_DIST_DIR"] = prev_dist


def test_legacy_jinja_disable_flag_mounts_spa_dist(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html><body>Vue SPA</body></html>", encoding="utf-8")
    (assets_dir / "app.js").write_text("console.log('spa');", encoding="utf-8")

    db_url = f"sqlite:///{(tmp_path / 'spa.db').as_posix()}"
    prev_jinja = os.environ.get("CROSSERP_LEGACY_JINJA_ENABLED")
    prev_dist = os.environ.get("CROSSERP_FRONTEND_DIST_DIR")
    os.environ["CROSSERP_LEGACY_JINJA_ENABLED"] = "0"
    os.environ["CROSSERP_FRONTEND_DIST_DIR"] = str(dist_dir)
    try:
        application = create_app(db_url)
        with TestClient(application) as client:
            assert client.get("/health").status_code == 200
            assert client.get("/api/v1/auth/me").status_code == 401
            index_resp = client.get("/")
            assert index_resp.status_code == 200
            assert "Vue SPA" in index_resp.text
            spa_csp = index_resp.headers["content-security-policy"]
            assert "style-src 'self' 'unsafe-inline'" in spa_csp
            assert "img-src 'self' data: blob:" in spa_csp
            fallback_resp = client.get("/orders/list")
            assert fallback_resp.status_code == 200
            assert "Vue SPA" in fallback_resp.text
            asset_resp = client.get("/assets/app.js")
            assert asset_resp.status_code == 200
            assert "console.log('spa')" in asset_resp.text
    finally:
        if prev_jinja is None:
            os.environ.pop("CROSSERP_LEGACY_JINJA_ENABLED", None)
        else:
            os.environ["CROSSERP_LEGACY_JINJA_ENABLED"] = prev_jinja
        if prev_dist is None:
            os.environ.pop("CROSSERP_FRONTEND_DIST_DIR", None)
        else:
            os.environ["CROSSERP_FRONTEND_DIST_DIR"] = prev_dist
