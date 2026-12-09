"""Запуск: python -m pytest tests/live_chat_openrouter.py -q -s"""
import pytest

from tests.test_chat_openrouter import exercise


@pytest.mark.asyncio
async def test_live_chat_openrouter(db, monkeypatch):
    await exercise(db, monkeypatch, live=True)
