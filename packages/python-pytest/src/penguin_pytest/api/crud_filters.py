"""CRUD lifecycle, UUID public_id, query-filter, and pagination test suite.

Exercises full create/read/update/delete paths, enforces UUID identifiers over
enumerable integers, checks single/combined/empty/invalid filters, and validates
cursor and limit pagination bounds.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from penguin_pytest.api.http_client import HttpClient
from penguin_pytest.core.assertions import assert_exact_fields, assert_uuid_not_int
from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport


@dataclass(frozen=True)
class CrudResourceSpec:
    """Declarative specification for CRUD, filter, and pagination checks.

    Defines collection endpoint path, sample payloads, UUID identifier field,
    filter matrix cases, and pagination parameter names.
    """

    name: str
    collection_path: str
    create_payload: dict[str, Any]
    update_payload: dict[str, Any]
    id_field: str = "public_id"
    item_key: str | None = None
    single_filters: dict[str, str] = field(default_factory=dict)
    combo_filters: dict[str, str] = field(default_factory=dict)
    empty_filters: dict[str, str] = field(default_factory=dict)
    invalid_filters: tuple[dict[str, str], ...] = ()
    limit_param: str = "limit"
    cursor_param: str = "cursor"
    next_cursor_key: str = "next_cursor"
    default_max_limit: int = 100
    expected_fields: tuple[str, ...] | None = None


def _extract_items(payload: Any, item_key: str | None) -> list[dict[str, Any]]:
    """Extract object rows from either a JSON list or an envelope mapping."""
    raw: Any
    if isinstance(payload, list):
        raw = payload
    elif isinstance(payload, dict):
        key = item_key if item_key is not None else "items"
        if key not in payload or not isinstance(payload[key], list):
            raise ValueError(f"Expected list under envelope key {key!r}")
        raw = payload[key]
    else:
        raise ValueError(f"Expected JSON list or envelope object, got {type(payload).__name__}")
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"Item at index {idx} must be a JSON object")
    return list(raw)


def _extract_cursor(payload: Any, next_cursor_key: str) -> str | None:
    """Return the next-page cursor string from an envelope response if present."""
    if not isinstance(payload, dict):
        return None
    value = payload.get(next_cursor_key)
    return value if isinstance(value, str) and value else None


class CrudFilterPaginationSuite:
    """Reusable API harness covering CRUD, UUID enforcement, filters, and paging.

    Ensures created entities expose UUID public IDs instead of integer PKs,
    filters behave across valid/empty/invalid inputs, and pagination bounds
    reject invalid limits without unbounded dumps.
    """

    def __init__(
        self,
        client: HttpClient,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Bind the suite to an HttpClient and optional default request headers."""
        self._client = client
        self._headers = dict(headers) if headers else {}

    def _headers_opt(self) -> dict[str, str] | None:
        """Return a copy of configured headers when non-empty."""
        return dict(self._headers) if self._headers else None

    def check_crud_lifecycle(self, spec: CrudResourceSpec) -> CheckResult:
        """Run POST -> GET -> PATCH -> DELETE -> GET(404) and enforce UUID IDs."""
        failures: list[str] = []
        checked = 0
        total_ms = 0.0
        entity_id: str | None = None
        deleted = False

        try:
            checked += 1
            create_resp = self._client.post(
                spec.collection_path,
                headers=self._headers_opt(),
                json_body=spec.create_payload,
            )
            total_ms += create_resp.duration_ms
            if create_resp.status_code not in (200, 201):
                return CheckResult(
                    name=f"crud:{spec.name}",
                    status=CheckStatus.FAIL,
                    items_checked=checked,
                    message=(
                        f"POST {spec.collection_path} returned {create_resp.status_code}; "
                        "expected 200/201"
                    ),
                    duration_ms=total_ms,
                )
            created = create_resp.json()
            if not isinstance(created, dict):
                return CheckResult(
                    name=f"crud:{spec.name}",
                    status=CheckStatus.FAIL,
                    items_checked=checked,
                    message="POST response must be a JSON object",
                    duration_ms=total_ms,
                )
            try:
                entity_id = assert_uuid_not_int(
                    created.get(spec.id_field),
                    field_name=spec.id_field,
                    context="create",
                )
                if spec.id_field != "id" and "id" in created:
                    assert_uuid_not_int(created["id"], field_name="id", context="create")
                if spec.expected_fields is not None:
                    assert_exact_fields(created, spec.expected_fields, context="create")
            except AssertionError as exc:
                return CheckResult(
                    name=f"crud:{spec.name}",
                    status=CheckStatus.FAIL,
                    items_checked=checked,
                    message=str(exc),
                    duration_ms=total_ms,
                )

            item_path = f"{spec.collection_path.rstrip('/')}/{entity_id}"

            checked += 1
            get_resp = self._client.get(item_path, headers=self._headers_opt())
            total_ms += get_resp.duration_ms
            if get_resp.status_code != 200:
                failures.append(f"GET {item_path} returned {get_resp.status_code}; expected 200")
            else:
                fetched = get_resp.json()
                if fetched.get(spec.id_field) != entity_id:
                    failures.append(
                        f"GET returned mismatched {spec.id_field}: {fetched.get(spec.id_field)!r}"
                    )

            checked += 1
            patch_resp = self._client.patch(
                item_path,
                headers=self._headers_opt(),
                json_body=spec.update_payload,
            )
            total_ms += patch_resp.duration_ms
            if patch_resp.status_code != 200:
                failures.append(
                    f"PATCH {item_path} returned {patch_resp.status_code}; expected 200"
                )
            else:
                updated = patch_resp.json()
                for key, expected_val in spec.update_payload.items():
                    if updated.get(key) != expected_val:
                        failures.append(
                            f"PATCH field {key!r} mismatch: got {updated.get(key)!r}, "
                            f"expected {expected_val!r}"
                        )

            checked += 1
            del_resp = self._client.delete(item_path, headers=self._headers_opt())
            total_ms += del_resp.duration_ms
            if del_resp.status_code not in (200, 204):
                failures.append(
                    f"DELETE {item_path} returned {del_resp.status_code}; expected 200/204"
                )
            else:
                deleted = True

            checked += 1
            gone_resp = self._client.get(item_path, headers=self._headers_opt())
            total_ms += gone_resp.duration_ms
            if gone_resp.status_code != 404:
                failures.append(
                    f"GET deleted {item_path} returned {gone_resp.status_code}; expected 404"
                )
        finally:
            if entity_id is not None and not deleted:
                cleanup_path = f"{spec.collection_path.rstrip('/')}/{entity_id}"
                self._client.delete(cleanup_path, headers=self._headers_opt())

        if failures:
            return CheckResult(
                name=f"crud:{spec.name}",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
                details={"failures": failures},
                duration_ms=total_ms,
            )
        return CheckResult(
            name=f"crud:{spec.name}",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"CRUD lifecycle passed for {spec.name} ({checked} steps)",
            details={"entity_id": entity_id},
            duration_ms=total_ms,
        )

    def check_filters(self, spec: CrudResourceSpec) -> CheckResult:
        """Exercise single, combined, empty-result, and invalid query filters."""
        failures: list[str] = []
        checked = 0
        total_ms = 0.0

        for key, value in spec.single_filters.items():
            checked += 1
            resp = self._client.get(
                spec.collection_path,
                params={key: value},
                headers=self._headers_opt(),
            )
            total_ms += resp.duration_ms
            if resp.status_code != 200:
                failures.append(f"single filter {key}={value} returned {resp.status_code}")
                continue
            items = _extract_items(resp.json(), spec.item_key)
            for item in items:
                if key in item and str(item[key]) != value:
                    failures.append(
                        f"single filter {key}={value} returned item with {key}={item[key]!r}"
                    )

        if spec.combo_filters:
            checked += 1
            resp = self._client.get(
                spec.collection_path,
                params=spec.combo_filters,
                headers=self._headers_opt(),
            )
            total_ms += resp.duration_ms
            if resp.status_code != 200:
                failures.append(f"combo filters returned {resp.status_code}")
            else:
                items = _extract_items(resp.json(), spec.item_key)
                for item in items:
                    for key, value in spec.combo_filters.items():
                        if key in item and str(item[key]) != value:
                            failures.append(
                                f"combo filter {key}={value} mismatched item value {item[key]!r}"
                            )

        if spec.empty_filters:
            checked += 1
            resp = self._client.get(
                spec.collection_path,
                params=spec.empty_filters,
                headers=self._headers_opt(),
            )
            total_ms += resp.duration_ms
            if resp.status_code != 200:
                failures.append(f"empty filter returned {resp.status_code}; expected 200")
            else:
                items = _extract_items(resp.json(), spec.item_key)
                if items:
                    failures.append(f"empty filter expected 0 items, got {len(items)}")

        for bad_filter in spec.invalid_filters:
            checked += 1
            resp = self._client.get(
                spec.collection_path,
                params=bad_filter,
                headers=self._headers_opt(),
            )
            total_ms += resp.duration_ms
            if resp.status_code not in (400, 422):
                failures.append(
                    f"invalid filter {bad_filter!r} returned {resp.status_code}; expected 400/422"
                )

        if checked == 0:
            return CheckResult(
                name=f"filters:{spec.name}",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"no filter cases configured for {spec.name}",
            )
        if failures:
            return CheckResult(
                name=f"filters:{spec.name}",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
                details={"failures": failures},
                duration_ms=total_ms,
            )
        return CheckResult(
            name=f"filters:{spec.name}",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"all {checked} filter checks passed for {spec.name}",
            duration_ms=total_ms,
        )

    def check_pagination(
        self,
        spec: CrudResourceSpec,
        *,
        page_size: int = 2,
    ) -> CheckResult:
        """Verify page-size enforcement, non-overlapping cursors, and limit bounds."""
        if isinstance(page_size, bool) or page_size < 1:
            raise ValueError(f"page_size must be >= 1, got {page_size!r}")
        failures: list[str] = []
        checked = 0
        total_ms = 0.0

        checked += 1
        page1_resp = self._client.get(
            spec.collection_path,
            params={spec.limit_param: str(page_size)},
            headers=self._headers_opt(),
        )
        total_ms += page1_resp.duration_ms
        if page1_resp.status_code != 200:
            return CheckResult(
                name=f"pagination:{spec.name}",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message=f"page 1 returned {page1_resp.status_code}; expected 200",
                duration_ms=total_ms,
            )
        page1_payload = page1_resp.json()
        page1_items = _extract_items(page1_payload, spec.item_key)
        if len(page1_items) > page_size:
            failures.append(f"page 1 returned {len(page1_items)} items > limit {page_size}")
        page1_ids: set[str] = set()
        for item in page1_items:
            if spec.id_field in item:
                try:
                    page1_ids.add(
                        assert_uuid_not_int(item[spec.id_field], field_name=spec.id_field)
                    )
                except AssertionError as exc:
                    failures.append(f"page 1 {exc}")

        cursor = _extract_cursor(page1_payload, spec.next_cursor_key)
        if cursor is not None:
            checked += 1
            page2_resp = self._client.get(
                spec.collection_path,
                params={spec.limit_param: str(page_size), spec.cursor_param: cursor},
                headers=self._headers_opt(),
            )
            total_ms += page2_resp.duration_ms
            if page2_resp.status_code != 200:
                failures.append(f"page 2 returned {page2_resp.status_code}; expected 200")
            else:
                page2_items = _extract_items(page2_resp.json(), spec.item_key)
                if len(page2_items) > page_size:
                    failures.append(f"page 2 returned {len(page2_items)} items > limit {page_size}")
                page2_ids = {
                    str(item[spec.id_field]) for item in page2_items if spec.id_field in item
                }
                overlap = sorted(page1_ids & page2_ids)
                if overlap:
                    failures.append(f"pagination overlap between page 1 and page 2: {overlap}")

        for bad_limit in ("0", "-1"):
            checked += 1
            bad_resp = self._client.get(
                spec.collection_path,
                params={spec.limit_param: bad_limit},
                headers=self._headers_opt(),
            )
            total_ms += bad_resp.duration_ms
            if bad_resp.status_code not in (400, 422):
                failures.append(
                    f"limit={bad_limit} returned {bad_resp.status_code}; expected 400/422"
                )

        checked += 1
        over_limit = spec.default_max_limit + 1
        over_resp = self._client.get(
            spec.collection_path,
            params={spec.limit_param: str(over_limit)},
            headers=self._headers_opt(),
        )
        total_ms += over_resp.duration_ms
        if over_resp.status_code == 200:
            over_items = _extract_items(over_resp.json(), spec.item_key)
            if len(over_items) > spec.default_max_limit:
                failures.append(
                    f"limit={over_limit} returned {len(over_items)} items > "
                    f"max {spec.default_max_limit}"
                )
        elif over_resp.status_code not in (400, 422):
            failures.append(
                f"limit={over_limit} returned {over_resp.status_code}; "
                "expected 200 clamped or 400/422"
            )

        if failures:
            return CheckResult(
                name=f"pagination:{spec.name}",
                status=CheckStatus.FAIL,
                items_checked=checked,
                message="; ".join(failures),
                details={"failures": failures},
                duration_ms=total_ms,
            )
        return CheckResult(
            name=f"pagination:{spec.name}",
            status=CheckStatus.PASS,
            items_checked=checked,
            message=f"all {checked} pagination checks passed for {spec.name}",
            duration_ms=total_ms,
        )

    def run(self, spec: CrudResourceSpec, *, page_size: int = 2) -> GateReport:
        """Run CRUD lifecycle, filter coverage, and pagination checks as one gate."""
        report = GateReport(
            gate=f"api.crud.{spec.name}",
            metadata={"collection_path": spec.collection_path},
        )
        report.add(self.check_crud_lifecycle(spec))
        report.add(self.check_filters(spec))
        report.add(self.check_pagination(spec, page_size=page_size))
        return report
