"""Offline tests for CrudFilterPaginationSuite against a loopback REST store."""

from __future__ import annotations

import json
import threading
import urllib.parse
import uuid
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import patch

import pytest

from penguin_pytest.api import (
    CrudFilterPaginationSuite,
    CrudResourceSpec,
    HttpClient,
    HttpResponse,
)
from penguin_pytest.core import CheckStatus


class _CrudStore:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        for idx, (status, kind) in enumerate(
            [("active", "a"), ("active", "b"), ("inactive", "a"), ("active", "a")]
        ):
            pid = str(uuid.uuid4())
            self.rows[pid] = {
                "public_id": pid,
                "name": f"item-{idx}",
                "status": status,
                "kind": kind,
            }
        self.expose_int_id = False
        self.overlap_page2 = False
        self.ignore_bad_limit = False
        self.unbounded_limit = False


def _make_handler(store: _CrudStore) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Any) -> None:
            raw = b"" if code == 204 else json.dumps(payload).encode("utf-8")
            self.send_response(code)
            if code != 204:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

        def do_GET(self) -> None:
            parts = urllib.parse.urlsplit(self.path)
            if parts.path == "/api/v1/widgets":
                qs = dict(urllib.parse.parse_qsl(parts.query))
                if "bad_field" in qs:
                    self._send_json(400, {"error": "invalid filter"})
                    return
                limit = int(qs.get("limit", "10"))
                if limit <= 0 and not store.ignore_bad_limit:
                    self._send_json(422, {"error": "limit must be positive"})
                    return
                if limit > 100 and not store.unbounded_limit:
                    limit = 100
                rows = list(store.rows.values())
                for key in ("status", "kind"):
                    if key in qs:
                        rows = [r for r in rows if r[key] == qs[key]]
                offset = int(qs.get("cursor", "0"))
                if offset > 0 and store.overlap_page2:
                    offset = 0
                sliced = rows[offset : offset + limit]
                next_cur = str(offset + limit) if offset + limit < len(rows) else None
                self._send_json(200, {"items": sliced, "next_cursor": next_cur})
                return
            if parts.path.startswith("/api/v1/widgets/"):
                pid = parts.path.rsplit("/", 1)[1]
                row = store.rows.get(pid)
                if row is None:
                    self._send_json(404, {"error": "not found"})
                else:
                    self._send_json(200, row)
                return
            self._send_json(404, {"error": "unknown"})

        def do_POST(self) -> None:
            if self.path != "/api/v1/widgets":
                self._send_json(404, {"error": "unknown"})
                return
            body = self._read_json()
            pid = str(uuid.uuid4())
            row: dict[str, Any] = {"public_id": pid, **body}
            if store.expose_int_id:
                row["id"] = 123
            store.rows[pid] = row
            self._send_json(201, row)

        def do_PATCH(self) -> None:
            pid = self.path.rsplit("/", 1)[1]
            row = store.rows.get(pid)
            if row is None:
                self._send_json(404, {"error": "not found"})
                return
            row.update(self._read_json())
            self._send_json(200, row)

        def do_DELETE(self) -> None:
            pid = self.path.rsplit("/", 1)[1]
            if pid not in store.rows:
                self._send_json(404, {"error": "not found"})
                return
            del store.rows[pid]
            self._send_json(204, None)

    return _Handler


@pytest.fixture
def crud_server() -> Generator[tuple[str, _CrudStore]]:
    store = _CrudStore()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(store))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", store
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _spec() -> CrudResourceSpec:
    return CrudResourceSpec(
        name="widgets",
        collection_path="/api/v1/widgets",
        create_payload={"name": "new", "status": "active", "kind": "a"},
        update_payload={"name": "renamed"},
        single_filters={"status": "active"},
        combo_filters={"status": "active", "kind": "a"},
        empty_filters={"status": "archived"},
        invalid_filters=({"bad_field": "x"},),
        expected_fields=("public_id", "name", "status", "kind"),
    )


def test_crud_filters_and_pagination_pass(crud_server: tuple[str, _CrudStore]) -> None:
    base_url, _ = crud_server
    suite = CrudFilterPaginationSuite(
        HttpClient(base_url, environ={}),
        headers={"X-Test": "1"},
    )
    report = suite.run(_spec(), page_size=2)
    assert report.passed is True
    assert report.total_items_checked >= 13


def test_crud_filters_and_pagination_failures(crud_server: tuple[str, _CrudStore]) -> None:
    base_url, store = crud_server
    suite = CrudFilterPaginationSuite(HttpClient(base_url, environ={}))

    store.expose_int_id = True
    assert suite.check_crud_lifecycle(_spec()).status is CheckStatus.FAIL
    store.expose_int_id = False

    empty_spec = CrudResourceSpec(
        name="bare",
        collection_path="/api/v1/widgets",
        create_payload={"name": "a"},
        update_payload={"name": "b"},
    )
    no_filters = suite.check_filters(empty_spec)
    assert no_filters.status is CheckStatus.FAIL
    assert no_filters.items_checked == 0

    store.overlap_page2 = True
    store.ignore_bad_limit = True
    bad_page = suite.check_pagination(_spec(), page_size=2)
    assert bad_page.status is CheckStatus.FAIL
    assert "overlap" in bad_page.message
    assert "limit=0" in bad_page.message
    store.overlap_page2 = False
    store.ignore_bad_limit = False

    with pytest.raises(ValueError, match=">= 1"):
        suite.check_pagination(_spec(), page_size=0)

    bad_route_spec = CrudResourceSpec(
        name="missing",
        collection_path="/api/v1/nope",
        create_payload={"name": "a"},
        update_payload={"name": "b"},
        single_filters={"status": "active"},
        empty_filters={"status": "none"},
        invalid_filters=({"bad": "1"},),
    )
    assert suite.check_crud_lifecycle(bad_route_spec).status is CheckStatus.FAIL
    assert suite.check_filters(bad_route_spec).status is CheckStatus.FAIL
    assert suite.check_pagination(bad_route_spec).status is CheckStatus.FAIL

    store.unbounded_limit = True
    extra_pid = str(uuid.uuid4())
    for idx in range(105):
        pid = str(uuid.uuid4())
        store.rows[pid] = {
            "public_id": pid,
            "name": f"bulk-{idx}",
            "status": "active",
            "kind": "a",
        }
    unbounded_res = suite.check_pagination(_spec(), page_size=2)
    assert unbounded_res.status is CheckStatus.FAIL
    assert "max 100" in unbounded_res.message
    store.unbounded_limit = False

    # Exercise envelope extraction helpers directly for non-standard shapes.
    from penguin_pytest.api.crud_filters import _extract_cursor, _extract_items

    assert _extract_items([{"public_id": extra_pid}], None) == [{"public_id": extra_pid}]
    assert _extract_cursor([], "next_cursor") is None
    with pytest.raises(ValueError, match="envelope key"):
        _extract_items({}, "items")
    with pytest.raises(ValueError, match="JSON list or envelope"):
        _extract_items("nope", None)
    with pytest.raises(ValueError, match="JSON object"):
        _extract_items(["bad"], None)


def _fake_resp(method: str, path: str, code: int, body: Any) -> HttpResponse:
    return HttpResponse(
        method=method,
        url=f"http://127.0.0.1{path}",
        status_code=code,
        headers={"content-type": "application/json"},
        body=json.dumps(body).encode("utf-8"),
        duration_ms=1.0,
    )


def test_crud_filters_pagination_edge_branches() -> None:
    client = HttpClient("http://127.0.0.1:9999", environ={})
    suite = CrudFilterPaginationSuite(client)
    uid = str(uuid.uuid4())
    other_uid = str(uuid.uuid4())
    spec = CrudResourceSpec(
        name="edges",
        collection_path="/api/v1/edges",
        create_payload={"name": "a"},
        update_payload={"name": "b"},
        single_filters={"status": "active"},
        combo_filters={"status": "active", "kind": "x"},
        empty_filters={"status": "none"},
        invalid_filters=({"bad": "1"},),
    )

    with patch.object(client, "post", return_value=_fake_resp("POST", "/api/v1/edges", 201, [])):
        non_obj = suite.check_crud_lifecycle(spec)
        assert non_obj.status is CheckStatus.FAIL
        assert "JSON object" in non_obj.message

    # GET mismatch, PATCH mismatch, DELETE failure (+ cleanup), GET-after-DELETE 200.
    with (
        patch.object(
            client,
            "post",
            return_value=_fake_resp("POST", "/api/v1/edges", 201, {"public_id": uid, "name": "a"}),
        ),
        patch.object(
            client,
            "get",
            side_effect=[
                _fake_resp("GET", f"/api/v1/edges/{uid}", 200, {"public_id": other_uid}),
                _fake_resp("GET", f"/api/v1/edges/{uid}", 200, {"public_id": uid}),
            ],
        ),
        patch.object(
            client,
            "patch",
            return_value=_fake_resp("PATCH", f"/api/v1/edges/{uid}", 200, {"name": "wrong"}),
        ),
        patch.object(
            client,
            "delete",
            side_effect=[
                _fake_resp("DELETE", f"/api/v1/edges/{uid}", 500, {}),
                _fake_resp("DELETE", f"/api/v1/edges/{uid}", 204, {}),
            ],
        ),
    ):
        res = suite.check_crud_lifecycle(spec)
        assert res.status is CheckStatus.FAIL
        assert "mismatched public_id" in res.message
        assert "PATCH field 'name' mismatch" in res.message
        assert "DELETE" in res.message
        assert "GET deleted" in res.message

    # GET 500 and PATCH 500 branches.
    with (
        patch.object(
            client,
            "post",
            return_value=_fake_resp("POST", "/api/v1/edges", 201, {"public_id": uid, "name": "a"}),
        ),
        patch.object(
            client,
            "get",
            side_effect=[
                _fake_resp("GET", f"/api/v1/edges/{uid}", 500, {}),
                _fake_resp("GET", f"/api/v1/edges/{uid}", 404, {}),
            ],
        ),
        patch.object(
            client,
            "patch",
            return_value=_fake_resp("PATCH", f"/api/v1/edges/{uid}", 500, {}),
        ),
        patch.object(
            client,
            "delete",
            return_value=_fake_resp("DELETE", f"/api/v1/edges/{uid}", 204, {}),
        ),
    ):
        res500 = suite.check_crud_lifecycle(spec)
        assert res500.status is CheckStatus.FAIL
        assert "returned 500" in res500.message

    # Filter mismatch and non-empty empty_filters branches.
    with patch.object(
        client,
        "get",
        side_effect=[
            _fake_resp(
                "GET", "/api/v1/edges", 200, {"items": [{"public_id": uid, "status": "inactive"}]}
            ),
            _fake_resp(
                "GET",
                "/api/v1/edges",
                200,
                {"items": [{"public_id": uid, "status": "active", "kind": "y"}]},
            ),
            _fake_resp("GET", "/api/v1/edges", 200, {"items": [{"public_id": uid}]}),
            _fake_resp("GET", "/api/v1/edges", 422, {}),
        ],
    ):
        flt_res = suite.check_filters(spec)
        assert flt_res.status is CheckStatus.FAIL
        assert "single filter" in flt_res.message
        assert "combo filter" in flt_res.message
        assert "expected 0 items" in flt_res.message

    # Combo filter non-200 branch.
    combo_only = CrudResourceSpec(
        name="combo",
        collection_path="/api/v1/edges",
        create_payload={},
        update_payload={},
        combo_filters={"status": "active"},
    )
    with patch.object(client, "get", return_value=_fake_resp("GET", "/api/v1/edges", 500, {})):
        assert "combo filters returned 500" in suite.check_filters(combo_only).message

    # Pagination edge branches: oversize page 1, int PK on page 1, page 2 500, bad over-limit.
    with patch.object(
        client,
        "get",
        side_effect=[
            _fake_resp(
                "GET",
                "/api/v1/edges",
                200,
                {
                    "items": [{"public_id": 1}, {"public_id": uid}, {"public_id": other_uid}],
                    "next_cursor": "c2",
                },
            ),
            _fake_resp("GET", "/api/v1/edges", 500, {}),
            _fake_resp("GET", "/api/v1/edges", 422, {}),
            _fake_resp("GET", "/api/v1/edges", 422, {}),
            _fake_resp("GET", "/api/v1/edges", 500, {}),
        ],
    ):
        pg_res = suite.check_pagination(spec, page_size=2)
        assert pg_res.status is CheckStatus.FAIL
        assert "page 1 returned 3 items > limit 2" in pg_res.message
        assert "page 1" in pg_res.message
        assert "page 2 returned 500" in pg_res.message
        assert "limit=101 returned 500" in pg_res.message

    # Pagination page 2 oversize branch + no cursor branch + 422 over-limit branch.
    with patch.object(
        client,
        "get",
        side_effect=[
            _fake_resp(
                "GET",
                "/api/v1/edges",
                200,
                {"items": [{"public_id": uid}], "next_cursor": "c2"},
            ),
            _fake_resp(
                "GET",
                "/api/v1/edges",
                200,
                {"items": [{"public_id": other_uid}, {"public_id": str(uuid.uuid4())}]},
            ),
            _fake_resp("GET", "/api/v1/edges", 400, {}),
            _fake_resp("GET", "/api/v1/edges", 400, {}),
            _fake_resp("GET", "/api/v1/edges", 422, {}),
        ],
    ):
        pg2 = suite.check_pagination(spec, page_size=1)
        assert pg2.status is CheckStatus.FAIL
        assert "page 2 returned 2 items > limit 1" in pg2.message

    with patch.object(
        client,
        "get",
        side_effect=[
            _fake_resp("GET", "/api/v1/edges", 200, {"items": [{"public_id": uid}]}),
            _fake_resp("GET", "/api/v1/edges", 400, {}),
            _fake_resp("GET", "/api/v1/edges", 400, {}),
            _fake_resp("GET", "/api/v1/edges", 400, {}),
        ],
    ):
        assert suite.check_pagination(spec, page_size=2).passed is True
