"""Third-party CSS completeness checks ported from PenguinTech testing-app.

Implements Pattern A (pure-Python stylesheet bundle class check), Pattern B
(Playwright computed-style assertions), and Pattern C (element dimension
assertions) to catch Tailwind `@source` purge regressions in production builds.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from html.parser import HTMLParser
from typing import Any

from penguin_pytest.core.results import CheckResult, CheckStatus
from penguin_pytest.web_cli.web_smoke import (
    PlaywrightPageProtocol,
    fetch_http_url,
    validate_http_url,
)

_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_TAILWIND_SPECIAL_RE = re.compile(r"([:/\[\]%.#()!])")


class _StylesheetLinkParser(HTMLParser):
    """HTMLParser collector extracting `<link rel="stylesheet" href="...">` URLs."""

    def __init__(self) -> None:
        """Initialize the parser state with an empty stylesheet href list."""
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Collect href values from stylesheet `<link>` start tags."""
        self._inspect_link(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Collect href values from self-closing stylesheet `<link/>` tags."""
        self._inspect_link(tag, attrs)

    def _inspect_link(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Inspect attributes of a `<link>` element and record stylesheet hrefs."""
        if tag.lower() != "link":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        rel_tokens = attr_map.get("rel", "").lower().split()
        href = attr_map.get("href", "").strip()
        if "stylesheet" in rel_tokens and href:
            self.hrefs.append(href)


def extract_stylesheet_urls(html: str, base_url: str) -> list[str]:
    """Extract and resolve unique http/https stylesheet URLs from page HTML.

    Uses stdlib `HTMLParser` and ignores non-http(s) references such as `data:`
    URIs while preserving document declaration order.
    """
    validated_base = validate_http_url(base_url)
    parser = _StylesheetLinkParser()
    parser.feed(html)
    parser.close()

    urls: list[str] = []
    seen: set[str] = set()
    for href in parser.hrefs:
        resolved = urllib.parse.urljoin(validated_base, href)
        parsed = urllib.parse.urlsplit(resolved)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            continue
        if resolved not in seen:
            seen.add(resolved)
            urls.append(resolved)
    return urls


def _class_present_in_css(css_text: str, class_name: str) -> bool:
    """Check whether a CSS selector matching `class_name` exists in CSS text.

    Handles both plain utility classes (e.g. `w-64`, `left-0`) and Tailwind
    backslash-escaped selectors (e.g. `hover\\:bg-blue-500`, `w-1\\/2`).
    """
    stripped = _CSS_COMMENT_RE.sub("", css_text)
    escaped_tw = _TAILWIND_SPECIAL_RE.sub(r"\\\1", class_name)
    candidates = [escaped_tw] if escaped_tw == class_name else [escaped_tw, class_name]
    for token in candidates:
        pattern = re.compile(rf"\.{re.escape(token)}(?![A-Za-z0-9_-])")
        if pattern.search(stripped) is not None:
            return True
    return False


def check_css_bundle_classes(
    base_url: str,
    required_classes: Sequence[str],
    *,
    html: str | None = None,
    fetcher: Callable[[str], str] | None = None,
    timeout: float = 10.0,
    check_name: str = "css-bundle-classes",
) -> CheckResult:
    """Pattern A: verify required Tailwind utility classes appear in built CSS.

    Fetches the page HTML (unless passed directly) and every linked stylesheet,
    failing when zero stylesheets load or any required class selector is absent.
    """
    validated_base = validate_http_url(base_url)
    if not required_classes:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=0,
            message="No required CSS utility classes provided",
        )

    def _default_text_fetch(url: str) -> str:
        resp = fetch_http_url(url, timeout=timeout, follow_redirects=True)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code} fetching {url}")
        return resp.body

    text_fetch = fetcher or _default_text_fetch
    page_html = text_fetch(validated_base) if html is None else html
    css_urls = extract_stylesheet_urls(page_html, validated_base)
    if not css_urls:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=0,
            message=f"No http/https stylesheets found in {validated_base}",
        )

    bundle_chunks: list[str] = []
    fetch_errors: list[str] = []
    for css_url in css_urls:
        try:
            bundle_chunks.append(text_fetch(css_url))
        except Exception as exc:
            fetch_errors.append(f"{css_url}: {exc}")

    if not bundle_chunks:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=len(css_urls),
            message=f"Failed to fetch all {len(css_urls)} stylesheet(s): {'; '.join(fetch_errors)}",
            details={"stylesheet_urls": css_urls, "fetch_errors": fetch_errors},
        )

    combined_css = "\n".join(bundle_chunks)
    missing = [cls for cls in required_classes if not _class_present_in_css(combined_css, cls)]
    details: dict[str, Any] = {
        "stylesheet_urls": css_urls,
        "stylesheets_fetched": len(bundle_chunks),
        "fetch_errors": fetch_errors,
        "missing_classes": missing,
    }
    if missing:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=len(required_classes),
            message=(
                f"Built CSS bundle missing utility class(es) {missing} "
                f"(checked {len(bundle_chunks)}/{len(css_urls)} stylesheet(s)); "
                "verify Tailwind @source paths"
            ),
            details=details,
        )
    return CheckResult(
        name=check_name,
        status=CheckStatus.PASS,
        items_checked=len(required_classes),
        message=(
            f"All {len(required_classes)} required CSS class(es) found across "
            f"{len(bundle_chunks)} stylesheet(s)"
        ),
        details=details,
    )


def _camel_to_kebab(prop: str) -> str:
    """Convert a camelCase CSS property name into kebab-case."""
    return re.sub(r"([A-Z])", r"-\1", prop).lower()


def check_computed_styles(
    page: PlaywrightPageProtocol,
    selector: str,
    expected_styles: Mapping[str, str],
    *,
    check_name: str = "computed-styles",
) -> CheckResult:
    """Pattern B: assert computed CSS property values on a rendered element.

    Collects every mismatched property across `expected_styles` instead of
    stopping on the first difference.
    """
    if not expected_styles:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=0,
            message="No expected computed styles provided",
        )
    element = page.locator(selector).first
    if element.count() == 0:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=len(expected_styles),
            message=f"Element not found for selector {selector!r}",
        )
    if not element.is_visible():
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=len(expected_styles),
            message=f"Element is not visible for selector {selector!r}",
        )

    props = [_camel_to_kebab(prop) for prop in expected_styles]
    computed = element.evaluate(
        """(el, names) => {
            const cs = window.getComputedStyle(el);
            const out = {};
            for (const name of names) { out[name] = cs.getPropertyValue(name); }
            return out;
        }""",
        props,
    )
    if not isinstance(computed, Mapping):
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=len(expected_styles),
            message=f"Unexpected computed-style payload type: {type(computed).__name__}",
        )

    mismatches: list[str] = []
    for orig_prop, expected_val in expected_styles.items():
        css_prop = _camel_to_kebab(orig_prop)
        actual_raw = computed.get(css_prop, computed.get(orig_prop, ""))
        actual_val = str(actual_raw).strip()
        if actual_val != expected_val.strip():
            mismatches.append(f"{orig_prop}: got {actual_val!r}, expected {expected_val!r}")

    if mismatches:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=len(expected_styles),
            message=f"Computed style mismatch on {selector!r}: {'; '.join(mismatches)}",
            details={"selector": selector, "mismatches": mismatches},
        )
    return CheckResult(
        name=check_name,
        status=CheckStatus.PASS,
        items_checked=len(expected_styles),
        message=f"Verified {len(expected_styles)} computed style(s) on {selector!r}",
        details={"selector": selector},
    )


def _validate_dimension_bounds(
    min_val: float | None,
    max_val: float | None,
    axis: str,
) -> None:
    """Validate optional min/max pixel bounds for a layout axis."""
    for label, bound in ((f"min_{axis}", min_val), (f"max_{axis}", max_val)):
        if bound is not None and (isinstance(bound, bool) or bound < 0):
            raise ValueError(f"{label} must be a non-negative number, got {bound!r}")
    if min_val is not None and max_val is not None and min_val > max_val:
        raise ValueError(f"min_{axis} ({min_val}) cannot exceed max_{axis} ({max_val})")


def check_element_dimensions(
    page: PlaywrightPageProtocol,
    selector: str,
    *,
    min_width: float | None = None,
    max_width: float | None = None,
    min_height: float | None = None,
    max_height: float | None = None,
    check_name: str = "element-dimensions",
) -> CheckResult:
    """Pattern C: assert rendered bounding-box width/height bounds on an element.

    Catches collapsed or unstyled layout regions (such as a `w-64` sidebar that
    loses its width rule in production builds).
    """
    _validate_dimension_bounds(min_width, max_width, "width")
    _validate_dimension_bounds(min_height, max_height, "height")
    checks = [
        (name, bound)
        for name, bound in (
            ("min_width", min_width),
            ("max_width", max_width),
            ("min_height", min_height),
            ("max_height", max_height),
        )
        if bound is not None
    ]
    if not checks:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=0,
            message="No dimension bounds specified",
        )

    element = page.locator(selector).first
    if element.count() == 0:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=len(checks),
            message=f"Element not found for selector {selector!r}",
        )
    box = element.bounding_box()
    if box is None:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=len(checks),
            message=f"Element bounding box is None (hidden or detached): {selector!r}",
        )

    width = float(box["width"])
    height = float(box["height"])
    violations: list[str] = []
    if min_width is not None and width < min_width:
        violations.append(f"width {width:.1f} < min_width {min_width}")
    if max_width is not None and width > max_width:
        violations.append(f"width {width:.1f} > max_width {max_width}")
    if min_height is not None and height < min_height:
        violations.append(f"height {height:.1f} < min_height {min_height}")
    if max_height is not None and height > max_height:
        violations.append(f"height {height:.1f} > max_height {max_height}")

    details = {"selector": selector, "width": width, "height": height, "violations": violations}
    if violations:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=len(checks),
            message=f"Dimension check failed on {selector!r}: {'; '.join(violations)}",
            details=details,
        )
    return CheckResult(
        name=check_name,
        status=CheckStatus.PASS,
        items_checked=len(checks),
        message=(
            f"Dimensions ok on {selector!r} ({width:.1f}x{height:.1f}px; "
            f"{len(checks)} bound(s) checked)"
        ),
        details=details,
    )
