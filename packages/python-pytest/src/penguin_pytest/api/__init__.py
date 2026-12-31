"""Reusable API, auth/tenancy, licensing, gRPC, and contract test suites.

Re-exports all public classes, protocols, constants, and helper functions
provided by `penguin_pytest.api`.
"""

from penguin_pytest.api.auth_tenancy import (
    REQUIRED_JWT_CLAIMS,
    STANDARD_SCOPE_BUNDLES,
    AuthMatrixCase,
    AuthTenancySuite,
    EphemeralJwtFactory,
    scope_allows,
)
from penguin_pytest.api.contracts import (
    DEFAULT_VOLATILE_KEYS,
    ApiGapReport,
    WebhookVerifier,
    check_frontend_api_gaps,
    compare_parity_responses,
    normalize_parity_payload,
    validate_openapi_spec,
)
from penguin_pytest.api.crud_filters import (
    CrudFilterPaginationSuite,
    CrudResourceSpec,
)
from penguin_pytest.api.grpc_suite import (
    GrpcCallError,
    GrpcChannelProtocol,
    GrpcServiceSuite,
    GrpcStatusCase,
    GrpcStatusCode,
)
from penguin_pytest.api.health import (
    DEFAULT_HEALTH_PATH,
    DEFAULT_LIVENESS_PATH,
    DEFAULT_READINESS_PATH,
    HealthProbeSuite,
)
from penguin_pytest.api.http_client import (
    DEFAULT_INTERNAL_LB_HOST,
    FORBIDDEN_RETRY_STATUSES,
    HttpClient,
    HttpResponse,
)
from penguin_pytest.api.licensing import (
    DEFAULT_BYPASS_ENV_VARS,
    DEFAULT_STATUTORY_RIGHTS,
    LICENSE_TIERS,
    TIER_RANK,
    LicensingFlagSuite,
    evaluate_dev_mode,
    is_license_bypass_domain,
)

__all__ = [
    "DEFAULT_BYPASS_ENV_VARS",
    "DEFAULT_HEALTH_PATH",
    "DEFAULT_INTERNAL_LB_HOST",
    "DEFAULT_LIVENESS_PATH",
    "DEFAULT_READINESS_PATH",
    "DEFAULT_STATUTORY_RIGHTS",
    "DEFAULT_VOLATILE_KEYS",
    "FORBIDDEN_RETRY_STATUSES",
    "LICENSE_TIERS",
    "REQUIRED_JWT_CLAIMS",
    "STANDARD_SCOPE_BUNDLES",
    "TIER_RANK",
    "ApiGapReport",
    "AuthMatrixCase",
    "AuthTenancySuite",
    "CrudFilterPaginationSuite",
    "CrudResourceSpec",
    "EphemeralJwtFactory",
    "GrpcCallError",
    "GrpcChannelProtocol",
    "GrpcServiceSuite",
    "GrpcStatusCase",
    "GrpcStatusCode",
    "HealthProbeSuite",
    "HttpClient",
    "HttpResponse",
    "LicensingFlagSuite",
    "WebhookVerifier",
    "check_frontend_api_gaps",
    "compare_parity_responses",
    "evaluate_dev_mode",
    "is_license_bypass_domain",
    "normalize_parity_payload",
    "scope_allows",
    "validate_openapi_spec",
]
