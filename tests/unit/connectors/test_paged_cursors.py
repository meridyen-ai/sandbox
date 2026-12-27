"""Engines reached through an API fetch further pages only when they are read."""
from __future__ import annotations

from sandbox.connectors.athena import _AthenaSession
from sandbox.connectors.dremio import _DremioSession


class Dremio(_DremioSession):
    def __init__(self):
        super().__init__(None, "", [], 1, 5)
        self.pages = 0

    def call(self, method, path, **kwargs):
        if path == "/api/v3/sql":
            return {"id": "j"}
        if "results" not in path:
            return {"jobState": "COMPLETED", "rowCount": 6}
        self.pages += 1
        offset = int(path.split("offset=")[1].split("&")[0])
        return {"schema": [{"name": "n", "type": {"name": "INTEGER"}}],
                "rows": [{"n": offset}, {"n": offset + 1}]}


def test_dremio_reads_pages_as_asked():
    session = Dremio()
    cursor = session.cursor()
    cursor.execute("SELECT n")
    assert cursor.fetchmany(2) == [(0,), (1,)]
    assert session.pages == 1
    assert cursor.fetchall() == [(2,), (3,), (4,), (5,)]


class Athena:
    pages = 0

    def start_query_execution(self, **kwargs):
        return {"QueryExecutionId": "q"}

    def get_query_execution(self, **kwargs):
        return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}, "StatementType": "DML"}}

    def get_paginator(self, name):
        return self

    def paginate(self, **kwargs):
        meta = {"ColumnInfo": [{"Name": "n", "Type": "integer"}]}
        for page in (["n", "1"], ["2", "3"]):
            self.pages += 1
            yield {"ResultSet": {"ResultSetMetadata": meta,
                                 "Rows": [{"Data": [{"VarCharValue": v}]} for v in page]}}


def test_athena_skips_the_header_and_reads_pages_as_asked():
    client = Athena()
    cursor = _AthenaSession(client, {}, 5).cursor()
    cursor.execute("SELECT n")
    assert cursor.fetchmany(1) == [(1,)]
    assert client.pages == 1
    assert cursor.fetchall() == [(2,), (3,)]
