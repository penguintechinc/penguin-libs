// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Zero-trust authentication and authorization interceptor for Connect RPC.
//!
//! Enforces strict evaluation order per pRPC spec §5:
//! 1. Explicit `public` procedure opt-in (procedures are NEVER implicitly public).
//! 2. Principal verification (SPIFFE mTLS / OIDC JWT verifier hook; fail-closed).
//! 3. Tenant-first check (non-empty `tenant` claim, matching expected tenant / header).
//! 4. Deny-by-default procedure gate (procedure must be declared in policy).
//! 5. Per-procedure OIDC scope check.

use std::collections::{HashMap, HashSet};
use std::convert::Infallible;
use std::fmt;
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};

use bytes::Bytes;
use http::{header, HeaderMap, Request, Response};
use http_body_util::Full;
use penguin_h3_tower::PeerIdentity;
use tower::{Layer, Service};

use crate::error::RpcError;

/// Optional header name clients may send to declare a target tenant; when
/// present it MUST match the verified principal's `tenant` claim.
pub const TENANT_HEADER: &str = "x-tenant-id";

/// Verified caller identity attached to request extensions after authn/authz.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Principal {
    /// Subject UUID or identifier (`sub`).
    pub subject: String,
    /// Tenant identifier (`tenant`). Must be non-empty for all authenticated calls.
    pub tenant: String,
    /// Granted OAuth 2.0 / OIDC scopes (`resource:action` format).
    pub scopes: Vec<String>,
    /// Audit/display roles (never used for authorization decisions).
    pub roles: Vec<String>,
    /// Optional verified SPIFFE ID (`spiffe://...`).
    pub spiffe_id: Option<String>,
}

impl Principal {
    /// Checks whether this principal holds the required scope.
    ///
    /// Supports exact matches, universal wildcard `"*"`, resource wildcard
    /// `"*:<action>"`, and action wildcard `"<resource>:*"`.
    pub fn has_scope(&self, required: &str) -> bool {
        let req_parts = required.split_once(':');
        self.scopes.iter().any(|granted| {
            if granted == required || granted == "*" {
                return true;
            }
            if let (Some((g_res, g_act)), Some((r_res, r_act))) =
                (granted.split_once(':'), req_parts)
            {
                let res_ok = g_res == "*" || g_res == r_res;
                let act_ok = g_act == "*" || g_act == r_act;
                return res_ok && act_ok;
            }
            false
        })
    }

    /// Checks whether this principal holds all required scopes.
    pub fn has_all_scopes(&self, required: &[String]) -> bool {
        required.iter().all(|scope| self.has_scope(scope))
    }
}

/// Request metadata passed to a [`PrincipalVerifier`].
pub struct AuthContext<'a> {
    /// Connect procedure path (e.g., `"/pkg.Service/Method"`).
    pub procedure: &'a str,
    /// Incoming HTTP request headers.
    pub headers: &'a HeaderMap,
    /// Optional mTLS peer certificate chain from `penguin-h3-tower`.
    pub peer_identity: Option<&'a PeerIdentity>,
}

impl<'a> AuthContext<'a> {
    /// Extracts the bearer token from `Authorization: Bearer <token>`, if
    /// present and non-empty.
    pub fn bearer_token(&self) -> Option<&'a str> {
        let val = self.headers.get(header::AUTHORIZATION)?.to_str().ok()?;
        let token = val.strip_prefix("Bearer ")?.trim();
        if token.is_empty() {
            None
        } else {
            Some(token)
        }
    }
}

/// Async verification hook for authenticating incoming callers via OIDC JWTs,
/// SPIFFE mTLS peer identities, or both.
pub trait PrincipalVerifier: Send + Sync {
    /// Verifies caller credentials and returns a [`Principal`] or `RpcError`.
    fn verify<'a>(
        &'a self,
        ctx: &'a AuthContext<'a>,
    ) -> Pin<Box<dyn Future<Output = Result<Principal, RpcError>> + Send + 'a>>;
}

/// Zero-trust authorization policy for Connect RPC procedures.
///
/// Denies every procedure by default unless it is explicitly registered as
/// public (`allow_public`) or given required scopes (`require_scopes`).
#[derive(Clone, Default)]
pub struct AuthPolicy {
    public_procedures: HashSet<String>,
    procedure_scopes: HashMap<String, Vec<String>>,
    expected_tenant: Option<String>,
    verifier: Option<Arc<dyn PrincipalVerifier>>,
}

impl fmt::Debug for AuthPolicy {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("AuthPolicy")
            .field("public_procedures", &self.public_procedures)
            .field("procedure_scopes", &self.procedure_scopes)
            .field("expected_tenant", &self.expected_tenant)
            .field("has_verifier", &self.verifier.is_some())
            .finish()
    }
}

impl AuthPolicy {
    /// Creates an empty deny-by-default policy with no public procedures.
    pub fn new() -> Self {
        Self::default()
    }

    /// Configures the [`PrincipalVerifier`] used to authenticate callers.
    pub fn with_verifier(mut self, verifier: Arc<dyn PrincipalVerifier>) -> Self {
        self.verifier = Some(verifier);
        self
    }

    /// Explicitly marks `procedure` as public (skips authn/authz).
    pub fn allow_public(mut self, procedure: impl Into<String>) -> Self {
        self.public_procedures.insert(procedure.into());
        self
    }

    /// Declares the required OIDC scopes for `procedure`.
    pub fn require_scopes<I, S>(mut self, procedure: impl Into<String>, scopes: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        let list: Vec<String> = scopes.into_iter().map(Into::into).collect();
        self.procedure_scopes.insert(procedure.into(), list);
        self
    }

    /// Restricts all authenticated requests to a single expected tenant.
    pub fn with_expected_tenant(mut self, tenant: impl Into<String>) -> Self {
        self.expected_tenant = Some(tenant.into());
        self
    }

    /// Evaluates the zero-trust policy against `ctx` in strict order:
    /// public -> verify -> tenant-first -> deny-by-default -> scopes.
    pub async fn authorize(&self, ctx: &AuthContext<'_>) -> Result<Option<Principal>, RpcError> {
        if self.public_procedures.contains(ctx.procedure) {
            return Ok(None);
        }

        let verifier = self
            .verifier
            .as_ref()
            .ok_or_else(|| RpcError::unauthenticated("authentication verifier not configured"))?;

        let principal = verifier.verify(ctx).await?;

        // Tenant-first check (before procedure / scope checks).
        if principal.tenant.trim().is_empty() {
            return Err(RpcError::permission_denied("missing tenant claim"));
        }
        if let Some(expected) = &self.expected_tenant {
            if principal.tenant != *expected {
                return Err(RpcError::permission_denied("tenant mismatch"));
            }
        }
        if let Some(header_val) = ctx.headers.get(TENANT_HEADER) {
            let claimed = header_val
                .to_str()
                .map_err(|_| RpcError::permission_denied("invalid tenant header"))?;
            if claimed != principal.tenant {
                return Err(RpcError::permission_denied("tenant mismatch"));
            }
        }

        // Deny-by-default: undeclared procedures are rejected.
        let required_scopes = self
            .procedure_scopes
            .get(ctx.procedure)
            .ok_or_else(|| RpcError::permission_denied("permission denied"))?;

        // Scope check.
        if !principal.has_all_scopes(required_scopes) {
            return Err(RpcError::permission_denied("insufficient scope"));
        }

        Ok(Some(principal))
    }
}

/// Tower [`Layer`] applying an [`AuthPolicy`] to a Connect RPC service.
#[derive(Clone, Debug)]
pub struct AuthLayer {
    policy: Arc<AuthPolicy>,
}

impl AuthLayer {
    /// Creates a new [`AuthLayer`] backed by `policy`.
    pub fn new(policy: AuthPolicy) -> Self {
        Self {
            policy: Arc::new(policy),
        }
    }
}

impl<S> Layer<S> for AuthLayer {
    type Service = AuthService<S>;

    fn layer(&self, inner: S) -> Self::Service {
        AuthService {
            inner,
            policy: Arc::clone(&self.policy),
        }
    }
}

/// Tower [`Service`] enforcing an [`AuthPolicy`] before delegating to `inner`.
#[derive(Clone, Debug)]
pub struct AuthService<S> {
    inner: S,
    policy: Arc<AuthPolicy>,
}

impl<S> Service<Request<Bytes>> for AuthService<S>
where
    S: Service<Request<Bytes>, Response = Response<Full<Bytes>>, Error = Infallible>
        + Clone
        + Send
        + 'static,
    S::Future: Send + 'static,
{
    type Response = Response<Full<Bytes>>;
    type Error = Infallible;
    type Future = Pin<Box<dyn Future<Output = Result<Self::Response, Self::Error>> + Send>>;

    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.inner.poll_ready(cx)
    }

    fn call(&mut self, mut req: Request<Bytes>) -> Self::Future {
        let policy = Arc::clone(&self.policy);
        let mut inner = self.inner.clone();

        Box::pin(async move {
            let procedure = req.uri().path().to_string();
            let peer_identity = req.extensions().get::<PeerIdentity>().cloned();
            let auth_result = {
                let ctx = AuthContext {
                    procedure: &procedure,
                    headers: req.headers(),
                    peer_identity: peer_identity.as_ref(),
                };
                policy.authorize(&ctx).await
            };

            match auth_result {
                Ok(maybe_principal) => {
                    if let Some(principal) = maybe_principal {
                        req.extensions_mut().insert(principal);
                    }
                    inner.call(req).await
                }
                Err(rpc_err) => Ok(rpc_err.into_http_response()),
            }
        })
    }
}
