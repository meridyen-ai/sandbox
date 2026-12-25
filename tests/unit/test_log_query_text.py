"""A sandbox log line gives the length of a statement or script, never its words."""
import json
import logging

import pytest

from sandbox.core import logging as sandbox_logging


@pytest.fixture
def lines(monkeypatch, capsys):
    monkeypatch.delenv("SANDBOX_LOG_QUERY_TEXT", raising=False)

    def run(**fields):
        return sandbox_logging._without_query_text(logging.getLogger("t"), "info", dict(fields))
    return run


def test_query_text_becomes_its_length(lines):
    out = lines(event="execution_started", query_preview="SELECT ad FROM musteri WHERE tc='12345678901'", rows_returned=3)
    assert out == {"event": "execution_started", "query_preview": "<45 chars>", "rows_returned": 3}


def test_an_error_keeps_its_reason(lines):
    out = lines(event="x", error="Invalid column name 'Ali'.\nLINE 1: SELECT Ali FROM t")
    assert out["error"].startswith("Invalid column name") and "Ali" not in out["error"]


def test_a_traceback_loses_the_statement_only(lines):
    try:
        raise ValueError("bad: SELECT * FROM t WHERE ad='Ali'")
    except ValueError:
        out = lines(event="x", exc_info=True)
    assert "exc_info" not in out and "ValueError: bad: <statement>" in out["exception"]


def test_the_switch_puts_it_back(monkeypatch):
    monkeypatch.setenv("SANDBOX_LOG_QUERY_TEXT", "1")
    out = sandbox_logging._without_query_text(logging.getLogger("t"), "info", {"query_preview": "SELECT 1"})
    assert out["query_preview"] == "SELECT 1"


@pytest.mark.parametrize("json_format", [True, False])
def test_the_configured_logger_uses_it(monkeypatch, caplog, json_format):
    monkeypatch.delenv("SANDBOX_LOG_QUERY_TEXT", raising=False)
    sandbox_logging.setup_logging("INFO", json_format=json_format)
    with caplog.at_level(logging.INFO):
        sandbox_logging.get_logger("t.json%s" % json_format).info("execution_started", query_preview="SELECT gizli FROM t")
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "19 chars" in text and "gizli" not in text
    if json_format:
        json.loads(caplog.records[-1].getMessage())
