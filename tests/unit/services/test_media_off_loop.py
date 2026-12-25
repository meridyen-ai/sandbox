"""Conversions of stored files run beside the event loop, once per file, into a
cache with a size limit."""
from __future__ import annotations

import asyncio
import os
import stat
import time

import httpx
import pandas as pd
import pytest

from sandbox.services import rest_api

SPACE = "space-1"

FFPROBE = """#!/bin/sh
case "$*" in *a:0*) echo aac ;; *) echo hevc ;; esac
"""
# Writes half, waits, writes the rest: a reader of the final name must never see half.
FFMPEG = """#!/bin/sh
for out; do :; done
echo run >> "$SBX_FFMPEG_LOG"
printf 'half' > "$out"
sleep 1
printf '+done' >> "$out"
"""


@pytest.fixture
def app(tmp_path, monkeypatch):
    for name, script in (("ffprobe", FFPROBE), ("ffmpeg", FFMPEG)):
        path = tmp_path / name
        path.write_text(script)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SBX_FFMPEG_LOG", str(tmp_path / "ffmpeg.log"))
    monkeypatch.setenv("SANDBOX_VIDEO_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(rest_api, "_DOCUMENTS_DIR", tmp_path / "documents")
    (tmp_path / "documents" / SPACE).mkdir(parents=True)
    application = rest_api.create_rest_app()
    application.dependency_overrides[rest_api.verify_sandbox_token] = lambda: {"sub": "t"}
    application.state.tmp = tmp_path
    return application


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def store(app, name, data=b"video"):
    path = app.state.tmp / "documents" / SPACE / name
    path.write_bytes(data)
    return path


async def fetch(c, file_id):
    return await c.get(f"/api/v1/documents/file/{file_id}", params={"space_id": SPACE})


async def longest_stall(work):
    """The longest the event loop went without running us while ``work`` ran."""
    task = asyncio.ensure_future(work)
    longest, last = 0.0, time.monotonic()
    while not task.done():
        await asyncio.sleep(0.02)
        now = time.monotonic()
        longest, last = max(longest, now - last), now
    return longest, task.result()


async def test_a_transcode_runs_once_and_off_the_loop(app):
    store(app, "aaaa.mkv")
    async with client(app) as c:
        stall, answers = await longest_stall(asyncio.gather(*(fetch(c, "aaaa") for _ in range(3))))
    assert stall < 0.8  # a blocked loop stalls a second or more
    assert [r.content for r in answers] == [b"half+done"] * 3
    assert (app.state.tmp / "ffmpeg.log").read_text().count("run") == 1


async def test_the_video_cache_has_a_size_limit(app, monkeypatch):
    monkeypatch.setenv("SANDBOX_VIDEO_CACHE_MB", "0")
    store(app, "aaaa.mkv")
    store(app, "bbbb.mkv")
    async with client(app) as c:
        assert (await fetch(c, "aaaa")).content == b"half+done"
        assert (await fetch(c, "bbbb")).content == b"half+done"
    # Only the video just made is kept when the limit holds nothing more.
    assert len(list((app.state.tmp / "cache").iterdir())) == 1


async def test_reading_a_spreadsheet_does_not_stop_the_loop(app, monkeypatch):
    store(app, "cccc.csv", b"a\n1\n")
    real = pd.read_csv

    def slow(*args, **kwargs):
        time.sleep(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(pd, "read_csv", slow)
    async with client(app) as c:
        stall, answer = await longest_stall(
            c.get("/api/v1/documents/file/cccc/sheets", params={"space_id": SPACE})
        )
    assert stall < 0.8  # a blocked loop stalls a second or more
    assert answer.json()["sheets"][0]["rows"] == [["1"]]


async def test_word_conversion_does_not_stop_the_loop(app, monkeypatch):
    import docx

    document = docx.Document()
    document.add_paragraph("merhaba")
    document.save(app.state.tmp / "documents" / SPACE / "dddd.docx")
    real = docx.Document

    def slow(*args, **kwargs):
        time.sleep(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(docx, "Document", slow)
    async with client(app) as c:
        stall, answer = await longest_stall(fetch(c, "dddd"))
    assert stall < 0.8  # a blocked loop stalls a second or more
    assert "merhaba" in answer.text


async def test_previewing_an_uploads_sheets_does_not_stop_the_loop(app, monkeypatch):
    book = app.state.tmp / "book.xlsx"
    pd.DataFrame({"a": [1]}).to_excel(book, index=False)
    real = pd.read_excel

    def slow(*args, **kwargs):
        time.sleep(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(pd, "read_excel", slow)
    async with client(app) as c:
        stall, answer = await longest_stall(
            c.post("/api/v1/upload-file/sheets", files={"file": ("book.xlsx", book.read_bytes())})
        )
    assert stall < 0.8  # a blocked loop stalls a second or more
    assert answer.json()["sheets"][0]["columns"] == ["a"]


async def test_importing_a_google_sheet_does_not_stop_the_loop(app, monkeypatch):
    import gspread
    from google.oauth2.service_account import Credentials

    from sandbox.services import file_loader

    timeouts = []

    class Sheet:
        def worksheets(self):
            return []

    class Client:
        def set_timeout(self, seconds):
            timeouts.append(seconds)

        def open_by_key(self, key):
            time.sleep(1)
            return Sheet()

    class Engine:
        def dispose(self):
            pass

    monkeypatch.setattr(Credentials, "from_service_account_info", lambda *a, **k: object())
    monkeypatch.setattr(gspread, "authorize", lambda credentials: Client())
    monkeypatch.setattr(file_loader, "create_upload_database", lambda name: (Engine(), {}))
    body = {"spreadsheet_id": "s", "credentials_json": "{}", "name": "n"}
    async with client(app) as c:
        stall, answer = await longest_stall(c.post("/api/v1/upload-gsheet", json=body))
    assert stall < 0.8  # a blocked loop stalls a second or more
    assert answer.status_code == 400 and "no worksheets" in answer.text
    assert timeouts == [60]
