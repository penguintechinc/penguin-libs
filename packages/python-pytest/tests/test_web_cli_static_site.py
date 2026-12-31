"""Offline tests for `penguin_pytest.web_cli.static_site`."""

from __future__ import annotations

from pathlib import Path

import pytest

from penguin_pytest.web_cli import check_data_testid_coverage, check_static_site


def _build_valid_site(root: Path) -> None:
    """Create a clean static site fixture passing all security, link, a11y, and SEO checks."""
    (root / "assets").mkdir(parents=True)
    (root / "fonts").mkdir(parents=True)
    (root / "about").mkdir(parents=True)
    (root / "assets" / "logo.svg").write_text("<svg></svg>", encoding="utf-8")
    (root / "assets" / "poster.png").write_bytes(b"PNG")
    (root / "fonts" / "inter.woff2").write_bytes(b"WOFF2")
    (root / "assets" / "app.css").write_text(
        "@font-face { src: url('../fonts/inter.woff2'); }\n"
        ".ext { background: url('https://cdn.example.com/bg.png'); }\n",
        encoding="utf-8",
    )
    (root / "about" / "index.html").write_text(
        """<!doctype html>
<html>
  <head>
    <title>About</title>
    <meta name="description" content="About page">
    <link rel="canonical" href="https://example.com/about/">
  </head>
  <body>
    <h1 id="top">About</h1>
    <p data-testid="about-copy">Info</p>
  </body>
</html>""",
        encoding="utf-8",
    )
    (root / "index.html").write_text(
        """<!doctype html>
<html>
  <head>
    <title>Home</title>
    <meta name="description" content="Home page">
    <link rel="canonical" href="https://example.com/">
    <link rel="stylesheet" href="/assets/app.css">
    <script type="application/ld+json">{"@context": "https://schema.org"}</script>
  </head>
  <body>
    <h1 id="hero" data-testid="hero-title">Welcome</h1>
    <h2 id="details">Details</h2>
    <a href="#details">Jump</a>
    <a href="/about#top">About</a>
    <a href="https://example.org/ext">External</a>
    <img src="/assets/logo.svg" alt="Brand logo" srcset="/assets/logo.svg 1x" />
    <img src="/assets/logo.svg" alt="" />
    <video poster="/assets/poster.png"></video>
    <form>
      <label for="email">Email</label>
      <input id="email" type="email" />
      <label><input type="checkbox" /> Accept</label>
      <input type="text" aria-label="Search" />
      <input type="hidden" name="csrf" />
      <input type="submit" value="Go" />
    </form>
  </body>
</html>""",
        encoding="utf-8",
    )


def test_check_static_site_valid_and_testids(tmp_path: Path) -> None:
    """check_static_site passes a valid site and reports positive denominators."""
    site = tmp_path / "dist"
    _build_valid_site(site)

    report = check_static_site(
        site,
        required_test_ids={"index.html": ("hero-title",), "about/index.html": ("about-copy",)},
        max_page_bytes=10_000,
    )
    assert report.passed
    assert report.total_items_checked > 10

    assert check_data_testid_coverage(site, ("hero-title", "about-copy")).passed
    assert check_data_testid_coverage(site, ("hero-title", "missing"), min_ratio=0.5).passed
    assert not check_data_testid_coverage(site, ("hero-title", "missing"), min_ratio=0.9).passed
    assert not check_data_testid_coverage(site, ("hero-title", "missing")).passed
    assert not check_data_testid_coverage(site, ()).passed


def test_check_static_site_empty_missing_and_validation(tmp_path: Path) -> None:
    """check_static_site fails closed on missing or zero-HTML directories."""
    with pytest.raises(ValueError, match="non-negative"):
        check_static_site(tmp_path, max_a11y_issues=-1)
    with pytest.raises(ValueError, match="positive"):
        check_static_site(tmp_path, max_page_bytes=0)
    with pytest.raises(ValueError, match="min_ratio"):
        check_data_testid_coverage(tmp_path, ("a",), min_ratio=1.5)

    assert not check_static_site(tmp_path / "missing").passed
    assert not check_data_testid_coverage(tmp_path / "missing", ("a",)).passed

    empty = tmp_path / "empty"
    empty.mkdir()
    assert not check_static_site(empty).passed
    assert not check_data_testid_coverage(empty, ("a",)).passed


def test_check_static_site_detects_xss_links_a11y_seo_and_size(tmp_path: Path) -> None:
    """check_static_site catches XSS, broken assets/anchors, traversal, a11y, SEO, and bloat."""
    site = tmp_path / "bad"
    site.mkdir()
    (site / "style.css").write_text(".f{src:url('/fonts/gone.woff2')}", encoding="utf-8")
    (site / "index.html").write_text(
        """<html>
  <head>
    <link rel="stylesheet" href="/style.css">
    <script>alert(1)</script>
  </head>
  <body>
    <h1 onclick="evil()">One</h1>
    <h1>Two</h1>
    <h3>Skipped</h3>
    <a href="java\tscript:alert(1)">js</a>
    <a href="data:text/html,<svg>">data</a>
    <a href="#missing-anchor">bad anchor</a>
    <a href="/other#missing-frag">bad target frag</a>
    <a href="../../etc/passwd">traversal</a>
    <img src="/nope.png" />
    <input type="text" />
  </body>
</html>""",
        encoding="utf-8",
    )
    (site / "other.html").write_text(
        "<html><head><title>O</title></head><body><h1 id='real'>Other</h1></body></html>",
        encoding="utf-8",
    )

    report = check_static_site(site, max_page_bytes=20)
    assert not report.passed
    by_name = {c.name: c for c in report.checks}
    assert not by_name["html-files-present"].passed
    assert not by_name["xss-safety"].passed
    assert len(by_name["xss-safety"].details["findings"]) == 4
    assert not by_name["internal-links-and-assets"].passed
    assert len(by_name["internal-links-and-assets"].details["broken"]) == 5
    assert not by_name["a11y-budget"].passed
    assert by_name["a11y-budget"].details["issue_count"] == 4
    assert not by_name["seo-metadata"].passed

    # Allowing inline scripts and raising a11y budget clears only those gates.
    relaxed = check_static_site(site, max_a11y_issues=4, allow_inline_scripts=True)
    r_by_name = {c.name: c for c in relaxed.checks}
    assert r_by_name["a11y-budget"].passed
    assert len(r_by_name["xss-safety"].details["findings"]) == 3
