"""Праздничная открытка доступна снаружи, без входа и без пользовательских данных."""
import re
from pathlib import Path

from fastapi.testclient import TestClient

URL = "/site/new-year-2027.html"
SITE = Path(__file__).resolve().parents[1] / "webapp" / "static"


def test_public_card_has_the_entire_message_and_local_assets():
    from webapp.server import app

    client = TestClient(app)
    response = client.get(URL)
    assert response.status_code == 200 and "text/html" in response.headers["content-type"]
    assert not response.headers.get("set-cookie")
    html = response.text.replace("&nbsp;", " ")
    assert 'id="thanks">Спасибо за этот год' in html
    assert "Мне очень приятно, что вы пользуетесь «Капибарой». Надеюсь, с ней учиться стало чуть легче." in html
    assert "С наступающим!" in html
    assert "<script" not in html and "<form" not in html and "<iframe" not in html
    assert 'href="/app"' in html and 'alt="Капибара' in html
    resources = re.findall(r'(?:src|href)="([^"]+)"', html)
    assert resources and all(v.startswith("/site/") or v == "/app" for v in resources)
    for path in set(resources) - {"/app"}:
        assert client.get(path).status_code == 200, path
    art = client.get("/site/new-year-2027.webp")
    assert art.content[:4] == b"RIFF" and art.content[8:12] == b"WEBP"
    assert len(art.content) < 500_000


def test_static_media_types_do_not_depend_on_the_operating_system(monkeypatch):
    from starlette import responses
    from webapp.server import app

    # В минимальном образе без системного справочника оба типа были text/plain.
    monkeypatch.setattr(responses, "guess_type", lambda *args, **kwargs: (None, None))
    c = TestClient(app)
    for url, mime in (("/site/new-year-2027.webp", "image/webp"),
                      ("/site/fonts/serif-cyrillic.woff2", "font/woff2")):
        r = c.get(url)
        assert r.status_code == 200 and r.headers["content-type"] == mime
        assert r.headers["x-content-type-options"] == "nosniff"
        assert not r.headers.get("set-cookie")
        assert c.head(url).headers["content-type"] == mime
        assert c.get(url, headers={"If-None-Match": r.headers["etag"]}).status_code == 304
        short = c.get(url, headers={"Range": "bytes=0-9"})
        assert short.status_code in (200, 206)
        assert short.content == (r.content[:10] if short.status_code == 206 else r.content)
        assert short.headers["content-type"] == mime
    assert c.get("/site/missing-winter-file.webp").status_code == 404


def test_card_supports_dark_mode_and_motion_control():
    html = (SITE / "site/new-year-2027.html").read_text("utf-8")
    css = (SITE / "site/new-year-2027.css").read_text("utf-8")
    assert 'type="checkbox" aria-label="Остановить снег"' in html
    assert "prefers-reduced-motion: reduce" in css
    assert "animation-play-state:paused" in css
    assert "prefers-color-scheme: dark" in css
    # При большом шрифте фотография остаётся над поздравлением.
    assert "container-type:inline-size" in css and "@container (min-width:38rem)" in css
    assert "https:" not in css and "@import" not in css


def test_inbox_opens_only_the_known_card():
    js = (SITE / "app-html/js/screens/settings.js").read_text("utf-8")
    assert 'if (tab === "newyear27") return "Открыть открытку";' in js
    assert 'if (tab === "newyear27") {' in js
    assert js.count('location.assign("' + URL + '")') == 1
    assert "location.assign(tab)" not in js
