"""CLI, web/Playwright, CSS-bundle, static-site, and native bridge exports.

Re-exports all reusable black-box CLI, HTTP/Playwright web smoke, third-party
CSS completeness, static-site/a11y, and polyglot coverage-bridge utilities.
"""

from penguin_pytest.web_cli.cli_suite import (
    CliSuite,
    CliTestCase,
    check_cli_token_hygiene,
    check_metrics_parity,
    compare_golden_snapshot,
    validate_config_corpus,
)
from penguin_pytest.web_cli.css_bundle import (
    check_computed_styles,
    check_css_bundle_classes,
    check_element_dimensions,
    extract_stylesheet_urls,
)
from penguin_pytest.web_cli.native_bridge import (
    CoverageSummary,
    NativeSuiteRunner,
    check_coverage_file,
    parse_cobertura_xml,
    parse_go_coverprofile,
    parse_jest_coverage_summary,
    parse_lcov,
    parse_native_test_counts,
)
from penguin_pytest.web_cli.static_site import (
    check_data_testid_coverage,
    check_static_site,
)
from penguin_pytest.web_cli.web_smoke import (
    DEFAULT_SECURITY_HEADERS,
    PLAYWRIGHT_INSTALL_HINT,
    HttpFetcher,
    HttpResponse,
    HttpWebSmokeSuite,
    PlaywrightLocatorProtocol,
    PlaywrightPageProtocol,
    PlaywrightResponseProtocol,
    PlaywrightSmokeSuite,
    fetch_http_url,
    load_playwright_sync_api,
    playwright_artifact_dir,
    validate_http_url,
)

__all__ = [
    "DEFAULT_SECURITY_HEADERS",
    "PLAYWRIGHT_INSTALL_HINT",
    "CliSuite",
    "CliTestCase",
    "CoverageSummary",
    "HttpFetcher",
    "HttpResponse",
    "HttpWebSmokeSuite",
    "NativeSuiteRunner",
    "PlaywrightLocatorProtocol",
    "PlaywrightPageProtocol",
    "PlaywrightResponseProtocol",
    "PlaywrightSmokeSuite",
    "check_cli_token_hygiene",
    "check_computed_styles",
    "check_coverage_file",
    "check_css_bundle_classes",
    "check_data_testid_coverage",
    "check_element_dimensions",
    "check_metrics_parity",
    "check_static_site",
    "compare_golden_snapshot",
    "extract_stylesheet_urls",
    "fetch_http_url",
    "load_playwright_sync_api",
    "parse_cobertura_xml",
    "parse_go_coverprofile",
    "parse_jest_coverage_summary",
    "parse_lcov",
    "parse_native_test_counts",
    "playwright_artifact_dir",
    "validate_config_corpus",
    "validate_http_url",
]
