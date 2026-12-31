"""Static-site integrity, XSS-escaping, link/asset, a11y, and SEO checks.

Python port of the reusable checks from `ptg-site/test/` and frontend a11y
budgets, failing closed on empty build directories, broken local assets, raw
script/javascript: XSS risks, accessibility regressions, and missing metadata.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport

_SAFE_SCRIPT_TYPES = frozenset({"application/json", "application/ld+json", "importmap"})
_SKIPPED_SCHEMES = ("http://", "https://", "mailto:", "tel:", "data:", "blob:", "//")
_CSS_URL_RE = re.compile(r"""url\(\s*["']?([^"')]+?)["']?\s*\)""", re.IGNORECASE)
_CONTROL_WS_RE = re.compile(r"[\s\x00-\x1f]+")
_EXEMPT_INPUT_TYPES = frozenset({"hidden", "submit", "button", "reset", "image"})
_URL_ATTRS = frozenset({"href", "src", "action", "formaction", "data", "poster"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})


@dataclass
class _ParsedPage:
    """Structured HTML summary extracted for XSS, link, a11y, SEO, and testid checks."""

    rel_path: str
    ids: set[str] = field(default_factory=set)
    test_ids: set[str] = field(default_factory=set)
    local_refs: list[tuple[str, str]] = field(default_factory=list)
    xss_findings: list[str] = field(default_factory=list)
    img_count: int = 0
    img_missing_alt: int = 0
    headings: list[int] = field(default_factory=list)
    controls: list[dict[str, Any]] = field(default_factory=list)
    label_fors: set[str] = field(default_factory=set)
    has_canonical: bool = False
    has_meta_description: bool = False
    title_text: str = ""
    _in_title: bool = False
    _in_script: bool = False
    _script_has_src: bool = False
    _script_type: str = ""
    _script_chunks: list[str] = field(default_factory=list)
    _label_depth: int = 0


class _StaticHtmlParser(HTMLParser):
    """Stdlib HTMLParser collecting security, link, a11y, SEO, and testid signals."""

    def __init__(self, rel_path: str, *, allow_inline_scripts: bool) -> None:
        """Initialize the parser state for one HTML document."""
        super().__init__(convert_charrefs=True)
        self.page = _ParsedPage(rel_path=rel_path)
        self._allow_inline_scripts = allow_inline_scripts

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Inspect element start tags and record relevant attributes."""
        self._process_tag(tag, attrs, self_closing=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Inspect self-closing element tags and record relevant attributes."""
        self._process_tag(tag, attrs, self_closing=True)

    def handle_endtag(self, tag: str) -> None:
        """Close tracked script, title, and label contexts on end tags."""
        lowered = tag.lower()
        if lowered == "script" and self.page._in_script:
            body = "".join(self.page._script_chunks).strip()
            if (
                body
                and not self._allow_inline_scripts
                and not self.page._script_has_src
                and self.page._script_type not in _SAFE_SCRIPT_TYPES
            ):
                self.page.xss_findings.append("inline <script> block with executable body")
            self.page._in_script = False
            self.page._script_chunks = []
        elif lowered == "title":
            self.page._in_title = False
        elif lowered == "label" and self.page._label_depth > 0:
            self.page._label_depth -= 1

    def handle_data(self, data: str) -> None:
        """Accumulate text inside `<title>` and `<script>` tags."""
        if self.page._in_title:
            self.page.title_text += data
        if self.page._in_script:
            self.page._script_chunks.append(data)

    def _process_tag(
        self,
        raw_tag: str,
        attrs: list[tuple[str, str | None]],
        *,
        self_closing: bool,
    ) -> None:
        """Extract XSS, link, a11y, SEO, and testid attributes from one tag."""
        tag = raw_tag.lower()
        attr_map: dict[str, str] = {}
        for k, v in attrs:
            key = k.lower()
            val = v or ""
            attr_map[key] = val
            if key.startswith("on") and len(key) > 2:
                self.page.xss_findings.append(f"inline event handler {key!r} on <{tag}>")
            if key in _URL_ATTRS:
                compact = _CONTROL_WS_RE.sub("", val).lower()
                if compact.startswith("javascript:"):
                    self.page.xss_findings.append(f"javascript: URI in {key} on <{tag}>")
                elif compact.startswith("data:text/html"):
                    self.page.xss_findings.append(f"data:text/html URI in {key} on <{tag}>")

        if element_id := attr_map.get("id", "").strip():
            self.page.ids.add(element_id)
        if tag == "a" and (anchor_name := attr_map.get("name", "").strip()):
            self.page.ids.add(anchor_name)
        if test_id := attr_map.get("data-testid", "").strip():
            self.page.test_ids.add(test_id)

        self._record_refs(tag, attr_map)

        if tag == "img":
            self.page.img_count += 1
            if not any(k.lower() == "alt" for k, _ in attrs):
                self.page.img_missing_alt += 1
        elif tag in _HEADING_TAGS:
            self.page.headings.append(int(tag[1]))
        elif tag == "label":
            if label_for := attr_map.get("for", "").strip():
                self.page.label_fors.add(label_for)
            if not self_closing:
                self.page._label_depth += 1
        elif tag in ("input", "select", "textarea"):
            input_type = attr_map.get("type", "text").strip().lower()
            if not (tag == "input" and input_type in _EXEMPT_INPUT_TYPES):
                self.page.controls.append(
                    {
                        "tag": tag,
                        "id": attr_map.get("id", "").strip(),
                        "wrapped": self.page._label_depth > 0,
                        "aria_label": attr_map.get("aria-label", "").strip(),
                        "aria_labelledby": attr_map.get("aria-labelledby", "").strip(),
                    }
                )
        elif tag == "link":
            rel_tokens = attr_map.get("rel", "").lower().split()
            if "canonical" in rel_tokens and attr_map.get("href", "").strip():
                self.page.has_canonical = True
        elif tag == "meta":
            if (
                attr_map.get("name", "").lower() == "description"
                and attr_map.get("content", "").strip()
            ):
                self.page.has_meta_description = True
        elif tag == "title" and not self_closing:
            self.page._in_title = True
        elif tag == "script" and not self_closing:
            self.page._in_script = True
            self.page._script_has_src = bool(attr_map.get("src", "").strip())
            self.page._script_type = attr_map.get("type", "").strip().lower()
            self.page._script_chunks = []

    def _record_refs(self, tag: str, attr_map: Mapping[str, str]) -> None:
        """Record local href/src/srcset/poster attribute values for link checks."""
        pairs: list[tuple[str, str]] = []
        if tag in ("a", "link") and (href := attr_map.get("href", "").strip()):
            pairs.append((f"<{tag} href>", href))
        if tag in ("img", "script", "source", "audio", "iframe") and (
            src := attr_map.get("src", "").strip()
        ):
            pairs.append((f"<{tag} src>", src))
        if tag == "video" and (poster := attr_map.get("poster", "").strip()):
            pairs.append(("<video poster>", poster))
        if tag in ("img", "source") and (srcset := attr_map.get("srcset", "").strip()):
            for candidate in srcset.split(","):
                url_part = candidate.strip().split()[0] if candidate.strip() else ""
                if url_part:
                    pairs.append((f"<{tag} srcset>", url_part))
        self.page.local_refs.extend(pairs)


def _parse_html_pages(
    site_root: Path,
    html_files: Sequence[Path],
    *,
    allow_inline_scripts: bool,
) -> dict[Path, _ParsedPage]:
    """Parse all discovered HTML files into structured summaries."""
    parsed: dict[Path, _ParsedPage] = {}
    for html_path in html_files:
        rel = str(html_path.relative_to(site_root))
        parser = _StaticHtmlParser(rel, allow_inline_scripts=allow_inline_scripts)
        parser.feed(html_path.read_text(encoding="utf-8"))
        parser.close()
        parsed[html_path] = parser.page
    return parsed


def _is_inside_root(candidate: Path, root: Path) -> bool:
    """Return True when resolved `candidate` stays within resolved `root`."""
    try:
        candidate.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _resolve_local_target(site_root: Path, source_file: Path, raw_path: str) -> Path | None:
    """Resolve a local link or asset path against `site_root`, supporting clean URLs."""
    decoded = urllib.parse.unquote(raw_path)
    base = (
        site_root / decoded.lstrip("/") if decoded.startswith("/") else source_file.parent / decoded
    )
    if not _is_inside_root(base, site_root):
        return None
    resolved = base.resolve()
    if resolved.is_file():
        return resolved
    if resolved.is_dir() and (resolved / "index.html").is_file():
        return (resolved / "index.html").resolve()
    html_candidate = resolved.with_suffix(".html") if not resolved.suffix else None
    if html_candidate is not None and html_candidate.is_file():
        return html_candidate.resolve()
    return None


def _check_xss(pages: Mapping[Path, _ParsedPage]) -> CheckResult:
    """Report inline scripts, event handlers, and javascript:/data:html URIs."""
    findings: list[str] = []
    for page in pages.values():
        for issue in page.xss_findings:
            findings.append(f"{page.rel_path}: {issue}")
    if findings:
        return CheckResult(
            name="xss-safety",
            status=CheckStatus.FAIL,
            items_checked=len(pages),
            message=f"Found {len(findings)} XSS/escaping violation(s): {'; '.join(findings[:10])}",
            details={"findings": findings},
        )
    return CheckResult(
        name="xss-safety",
        status=CheckStatus.PASS,
        items_checked=len(pages),
        message=f"Scanned {len(pages)} HTML file(s); 0 XSS/escaping violations",
    )


def _check_links_and_assets(site_root: Path, pages: Mapping[Path, _ParsedPage]) -> CheckResult:
    """Verify internal HTML links, fragments, local assets, and CSS url() targets."""
    broken: list[str] = []
    checked = 0
    pages_by_resolved = {p.resolve(): summary for p, summary in pages.items()}

    for html_path, page in pages.items():
        for kind, ref in page.local_refs:
            lowered = _CONTROL_WS_RE.sub("", ref).lower()
            if lowered.startswith(_SKIPPED_SCHEMES) or lowered.startswith("javascript:"):
                continue
            checked += 1
            split = urllib.parse.urlsplit(ref)
            if not split.path and split.fragment:
                if split.fragment not in page.ids:
                    broken.append(f"{page.rel_path}: broken anchor #{split.fragment}")
                continue
            target = _resolve_local_target(site_root, html_path, split.path)
            if target is None:
                broken.append(f"{page.rel_path}: broken {kind} -> {ref}")
                continue
            if (
                split.fragment
                and target in pages_by_resolved
                and (split.fragment not in pages_by_resolved[target].ids)
            ):
                broken.append(f"{page.rel_path}: broken target anchor {ref}")

    for css_path in sorted(site_root.rglob("*.css")):
        css_text = css_path.read_text(encoding="utf-8")
        rel_css = str(css_path.relative_to(site_root))
        for match in _CSS_URL_RE.finditer(css_text):
            ref = match.group(1).strip()
            lowered = ref.lower()
            if lowered.startswith(_SKIPPED_SCHEMES) or lowered.startswith("#"):
                continue
            checked += 1
            split = urllib.parse.urlsplit(ref)
            if _resolve_local_target(site_root, css_path, split.path) is None:
                broken.append(f"{rel_css}: missing CSS asset {ref}")

    items = max(checked, len(pages))
    if broken:
        return CheckResult(
            name="internal-links-and-assets",
            status=CheckStatus.FAIL,
            items_checked=items,
            message=f"Found {len(broken)} broken internal ref(s): {'; '.join(broken[:10])}",
            details={"broken": broken, "refs_checked": checked},
        )
    return CheckResult(
        name="internal-links-and-assets",
        status=CheckStatus.PASS,
        items_checked=items,
        message=f"Verified {checked} internal link/asset ref(s) across {len(pages)} page(s)",
        details={"refs_checked": checked},
    )


def _check_a11y(pages: Mapping[Path, _ParsedPage], max_a11y_issues: int) -> CheckResult:
    """Enforce img alt text, heading hierarchy, and form label accessibility budgets."""
    issues: list[str] = []
    elements_checked = len(pages)
    for page in pages.values():
        elements_checked += page.img_count + len(page.headings) + len(page.controls)
        if page.img_missing_alt:
            issues.append(f"{page.rel_path}: {page.img_missing_alt} <img> missing alt attribute")

        h1_count = sum(1 for lvl in page.headings if lvl == 1)
        if h1_count != 1:
            issues.append(f"{page.rel_path}: expected exactly 1 <h1>, found {h1_count}")
        prev = 0
        for lvl in page.headings:
            if prev and lvl > prev + 1:
                issues.append(f"{page.rel_path}: heading skipped from <h{prev}> to <h{lvl}>")
            prev = lvl

        for ctrl in page.controls:
            ctrl_id = str(ctrl["id"])
            has_for = bool(ctrl_id) and ctrl_id in page.label_fors
            has_label = bool(
                has_for or ctrl["wrapped"] or ctrl["aria_label"] or ctrl["aria_labelledby"]
            )
            if not has_label:
                issues.append(f"{page.rel_path}: unlabeled <{ctrl['tag']}> control")

    details = {"issues": issues, "issue_count": len(issues), "max_a11y_issues": max_a11y_issues}
    if len(issues) > max_a11y_issues:
        return CheckResult(
            name="a11y-budget",
            status=CheckStatus.FAIL,
            items_checked=elements_checked,
            message=(
                f"a11y issues {len(issues)} exceeded budget {max_a11y_issues}: "
                f"{'; '.join(issues[:10])}"
            ),
            details=details,
        )
    return CheckResult(
        name="a11y-budget",
        status=CheckStatus.PASS,
        items_checked=elements_checked,
        message=(
            f"a11y budget passed ({len(issues)}/{max_a11y_issues} issue(s) across "
            f"{elements_checked} item(s))"
        ),
        details=details,
    )


def _check_seo(pages: Mapping[Path, _ParsedPage]) -> CheckResult:
    """Verify every HTML page defines canonical link, meta description, and title."""
    issues: list[str] = []
    for page in pages.values():
        if not page.title_text.strip():
            issues.append(f"{page.rel_path}: missing or empty <title>")
        if not page.has_canonical:
            issues.append(f"{page.rel_path}: missing <link rel='canonical'>")
        if not page.has_meta_description:
            issues.append(f"{page.rel_path}: missing <meta name='description'>")
    if issues:
        return CheckResult(
            name="seo-metadata",
            status=CheckStatus.FAIL,
            items_checked=len(pages),
            message=f"SEO metadata issues ({len(issues)}): {'; '.join(issues[:10])}",
            details={"issues": issues},
        )
    return CheckResult(
        name="seo-metadata",
        status=CheckStatus.PASS,
        items_checked=len(pages),
        message=f"Verified canonical, description, and title on {len(pages)} page(s)",
    )


def check_data_testid_coverage(
    site_dir: str | Path,
    required_test_ids: Mapping[str, Sequence[str]] | Sequence[str],
    *,
    min_ratio: float | None = None,
    check_name: str = "data-testid-coverage",
) -> CheckResult:
    """Verify `data-testid` coverage globally or per relative HTML page path.

    Fails closed on missing directories, zero HTML files, or empty required IDs.
    """
    if min_ratio is not None and (isinstance(min_ratio, bool) or not 0.0 < min_ratio <= 1.0):
        raise ValueError(f"min_ratio must be in (0, 1], got {min_ratio!r}")
    root = Path(site_dir)
    if not root.is_dir():
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=0,
            message=f"Site directory does not exist: {root}",
        )
    html_files = sorted(p for p in root.rglob("*.html") if p.is_file()) + sorted(
        p for p in root.rglob("*.htm") if p.is_file()
    )
    if not html_files:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=0,
            message=f"No HTML files found in {root}",
        )
    pages = _parse_html_pages(root, html_files, allow_inline_scripts=True)
    by_rel = {page.rel_path: page.test_ids for page in pages.values()}

    missing: list[str] = []
    total = 0
    found = 0
    if isinstance(required_test_ids, Mapping):
        for rel_path, ids in required_test_ids.items():
            page_ids = by_rel.get(rel_path)
            for test_id in ids:
                total += 1
                if page_ids is not None and test_id in page_ids:
                    found += 1
                else:
                    missing.append(f"{rel_path}:{test_id}")
    else:
        all_ids: set[str] = set()
        for page_ids in by_rel.values():
            all_ids.update(page_ids)
        for test_id in required_test_ids:
            total += 1
            if test_id in all_ids:
                found += 1
            else:
                missing.append(test_id)

    if total == 0:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=0,
            message="No required data-testid markers supplied",
        )
    ratio = found / total
    details = {"found": found, "total": total, "ratio": round(ratio, 4), "missing": missing}
    threshold_ok = ratio >= min_ratio if min_ratio is not None else not missing
    if not threshold_ok:
        return CheckResult(
            name=check_name,
            status=CheckStatus.FAIL,
            items_checked=total,
            message=f"data-testid coverage {found}/{total} ({ratio:.1%}); missing={missing}",
            details=details,
        )
    return CheckResult(
        name=check_name,
        status=CheckStatus.PASS,
        items_checked=total,
        message=f"data-testid coverage {found}/{total} ({ratio:.1%})",
        details=details,
    )


def check_static_site(
    site_dir: str | Path,
    *,
    max_a11y_issues: int = 0,
    allow_inline_scripts: bool = False,
    required_test_ids: Mapping[str, Sequence[str]] | Sequence[str] | None = None,
    max_page_bytes: int | None = None,
    gate_name: str = "static-site",
) -> GateReport:
    """Audit a built static site directory across XSS, links, a11y, and SEO gates.

    Fails closed when `site_dir` is missing or contains zero HTML files, and
    returns a GateReport summarizing every examined file and element count.
    """
    if isinstance(max_a11y_issues, bool) or max_a11y_issues < 0:
        raise ValueError(f"max_a11y_issues must be non-negative, got {max_a11y_issues!r}")
    if max_page_bytes is not None and (isinstance(max_page_bytes, bool) or max_page_bytes <= 0):
        raise ValueError(f"max_page_bytes must be positive, got {max_page_bytes!r}")

    root = Path(site_dir)
    report = GateReport(gate=gate_name, metadata={"site_dir": str(root)})
    if not root.is_dir():
        report.add(
            CheckResult(
                name="html-files-present",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"Site directory does not exist: {root}",
            )
        )
        return report

    html_files = sorted(p for p in root.rglob("*.html") if p.is_file()) + sorted(
        p for p in root.rglob("*.htm") if p.is_file()
    )
    if not html_files:
        report.add(
            CheckResult(
                name="html-files-present",
                status=CheckStatus.FAIL,
                items_checked=0,
                message=f"Zero HTML files found under {root}",
            )
        )
        return report

    oversized: list[str] = []
    if max_page_bytes is not None:
        for html_file in html_files:
            size = html_file.stat().st_size
            if size > max_page_bytes:
                oversized.append(f"{html_file.relative_to(root)} ({size} > {max_page_bytes} bytes)")

    if oversized:
        report.add(
            CheckResult(
                name="html-files-present",
                status=CheckStatus.FAIL,
                items_checked=len(html_files),
                message=f"Oversized HTML page(s): {'; '.join(oversized)}",
                details={"oversized": oversized},
            )
        )
    else:
        report.add(
            CheckResult(
                name="html-files-present",
                status=CheckStatus.PASS,
                items_checked=len(html_files),
                message=f"Found {len(html_files)} HTML file(s) in {root}",
            )
        )

    pages = _parse_html_pages(root, html_files, allow_inline_scripts=allow_inline_scripts)
    report.add(_check_xss(pages))
    report.add(_check_links_and_assets(root, pages))
    report.add(_check_a11y(pages, max_a11y_issues))
    report.add(_check_seo(pages))
    if required_test_ids is not None:
        report.add(check_data_testid_coverage(root, required_test_ids))
    return report
