"""Cross-language loopback mock servers and CLI test doubles.

Re-exports all public classes, types, and constants provided by
`penguin_pytest.mocks` so Python fixtures can mock dependencies for Rust, Go,
Python, JS/TS, Dart/Flutter, and C# targets uniformly.
"""

from penguin_pytest.mocks.cli_shim import (
    FakeBinaryCall,
    FakeBinaryDir,
    FakeBinarySpec,
)
from penguin_pytest.mocks.http_server import (
    HttpHandler,
    RecordedRequest,
    ScriptedHttpServer,
    ScriptedResponse,
)
from penguin_pytest.mocks.license_server import (
    OVERAGE_AXES,
    MockLicenseServer,
)
from penguin_pytest.mocks.oauth2_server import (
    DEVICE_CODE_GRANT_TYPE,
    MockOAuth2Server,
)
from penguin_pytest.mocks.tcp_server import (
    ScriptedTcpServer,
    TcpExchange,
    TcpHandler,
)
from penguin_pytest.mocks.webhook_sink import (
    CapturedWebhook,
    MockWebhookSink,
)

__all__ = [
    "DEVICE_CODE_GRANT_TYPE",
    "OVERAGE_AXES",
    "CapturedWebhook",
    "FakeBinaryCall",
    "FakeBinaryDir",
    "FakeBinarySpec",
    "HttpHandler",
    "MockLicenseServer",
    "MockOAuth2Server",
    "MockWebhookSink",
    "RecordedRequest",
    "ScriptedHttpServer",
    "ScriptedResponse",
    "ScriptedTcpServer",
    "TcpExchange",
    "TcpHandler",
]
