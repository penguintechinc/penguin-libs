# penguin-pytest

Shared pytest fixtures, standardized drop-in test suites, and cross-language loopback mock servers for PenguinTech repositories.

## Installation

```bash
pip install penguin-pytest              # core, standard_tests, mocks, cli, asgi, grpc
pip install "penguin-pytest[dal]"       # include penguin-dal SQLAlchemy fixtures
pip install "penguin-pytest[flask]"     # include Flask app/client fixtures
pip install "penguin-pytest[http]"      # optional httpx backend
pip install "penguin-pytest[web]"       # optional Playwright smoke checks
pip install "penguin-pytest[k8s]"       # optional jsonschema validation
pip install "penguin-pytest[grpc]"      # optional grpcio client support
pip install "penguin-pytest[all]"       # all optional extras
```

Requires Python 3.13+.

## Quick Start (`standard_tests` & `ptf` CLI)

```bash
ptf list-profiles
ptf init --profile quart-service --repo-name my-service --output tests/ptf.yaml
ptf run --config tests/ptf.yaml --junit-xml report.xml
pytest --pyargs penguin_pytest.standard_tests --ptf-config tests/ptf.yaml -v
```

Every active suite fails loudly when required config paths or endpoints are unset or when zero items are examined. Exempt an inapplicable suite explicitly with a non-empty reason in `suites.not_applicable`.

## Built-in Profiles (7)

| Profile | Required Suites | Optional Suites |
|---------|----------------|-----------------|
| `quart-service` | `repo_hygiene`, `logging_conformance`, `containers`, `k8s_helm`, `workflow_policies`, `health`, `auth_tenancy`, `crud_filters`, `licensing`, `contracts`, `otel`, `web_smoke`, `css_bundle`, `coverage` | `cli`, `static_site` |
| `rust-daemon` | `repo_hygiene`, `logging_conformance`, `workflow_policies`, `cli`, `otel`, `coverage` | `containers`, `k8s_helm`, `health` |
| `go-service` | `repo_hygiene`, `logging_conformance`, `containers`, `k8s_helm`, `workflow_policies`, `health`, `auth_tenancy`, `otel`, `coverage` | `cli`, `contracts` |
| `flutter-app` | `repo_hygiene`, `logging_conformance`, `workflow_policies`, `otel`, `coverage` | `web_smoke` |
| `static-site` | `repo_hygiene`, `workflow_policies`, `static_site`, `css_bundle`, `web_smoke` | `containers` |
| `library` | `repo_hygiene`, `logging_conformance`, `workflow_policies`, `coverage` | `contracts`, `cli` |
| `admin-ops` | `repo_hygiene`, `workflow_policies`, `k8s_helm`, `containers` | `logging_conformance`, `cli`, `coverage` |

## Canonical Standard Suites (16)

`repo_hygiene`, `logging_conformance`, `containers`, `k8s_helm`, `workflow_policies`, `otel`, `health`, `auth_tenancy`, `crud_filters`, `licensing`, `contracts`, `cli`, `web_smoke`, `css_bundle`, `static_site`, `coverage`

Each maps to a runnable module `penguin_pytest.standard_tests.test_std_<suite_id>`.

## Cross-Language Mock Servers (`penguin_pytest.mocks`)

Stdlib-only loopback (`127.0.0.1:0`) doubles for testing Rust, Go, JS/TS, Dart/Flutter, C#, and Python targets from Python with ephemeral per-run keys/tokens:

| Class | Pytest Fixture | Purpose |
|-------|---------------|---------|
| `ScriptedHttpServer` | `mock_http_server` | Static/dynamic/sequential HTTP responses, latency & error injection |
| `MockOAuth2Server` | `mock_oauth2_server` | OIDC discovery, JWKS, token grants, rotation/replay revocation, DCR, `/userinfo` |
| `MockLicenseServer` | `mock_license_server` | `/api/v1/entitlements`, `/api/v1/validate`, PostHog `/decide` & `/flags`, overage & outage |
| `MockWebhookSink` | `mock_webhook_sink` | Webhook capture, HMAC-SHA256 verification, PII checks, retry sequence injection |
| `FakeBinaryDir` | `fake_bin_dir` | Executable temp-dir CLI shims with JSONL argv/stdin/env-key logs & secret hygiene checks |
| `ScriptedTcpServer` | `mock_tcp_server` | Raw TCP loopback server with scripted replies, delay, and disconnect injection |

## Legacy Fixtures (100% Backward Compatible)

| Module | Exports |
|--------|---------|
| `penguin_pytest.asgi` | `asgi_http_scope`, `asgi_send_collector`, `asgi_ok_app` |
| `penguin_pytest.grpc` | `mock_grpc_module` (fixture), `grpc_handler_call_details` |
| `penguin_pytest.dal` | `sqlite_engine`, `users_posts_engine`, `dal_db` (fixtures) |
| `penguin_pytest.flask` | `flask_app`, `flask_client` (fixtures) |
