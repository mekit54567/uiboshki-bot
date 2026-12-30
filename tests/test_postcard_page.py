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


def test_card_supports_dark_mode_and_motion_control():
    html = (SITE / "site/new-year-2027.html").read_text("utf-8")
    css = (SITE / "site/new-year-2027.css").read_text("utf-8")
    assert 'type="checkbox" aria-label="Остановить снег"' in html
    assert "prefers-reduced-motion: reduce" in css
    assert "animation-play-state:paused" in css
    assert "prefers-color-scheme: dark" in css
    assert "https:" not in css and "@import" not in css


def test_inbox_opens_only_the_known_card():
    js = (SITE / "app-html/js/screens/settings.js").read_text("utf-8")
    assert 'if (tab === "newyear27") return "Открыть открытку";' in js
    assert 'if (tab === "newyear27") {' in js
    assert js.count('location.assign("' + URL + '")') == 1
    assert "location.assign(tab)" not in js
