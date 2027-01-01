package authn

import (
	"bytes"
	"context"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"math/big"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	gooidc "github.com/coreos/go-oidc/v3/oidc"
	"github.com/penguintechinc/penguin-libs/packages/go-aaa/crypto"
	"golang.org/x/oauth2"
)

const maxJWKSBodySize = 1 << 20

// jwksValidatingRoundTripper wraps an http.RoundTripper to validate key strength
// on JSON responses returned from the discovered jwks_uri.
type jwksValidatingRoundTripper struct {
	base    http.RoundTripper
	mu      sync.RWMutex
	jwksURL *url.URL
}

func (rt *jwksValidatingRoundTripper) setJWKSURI(raw string) error {
	parsed, err := url.Parse(raw)
	if err != nil {
		return fmt.Errorf("oidc_rp: invalid jwks_uri %q: %w", raw, err)
	}
	rt.mu.Lock()
	rt.jwksURL = parsed
	rt.mu.Unlock()
	return nil
}

func (rt *jwksValidatingRoundTripper) matchesJWKSURI(u *url.URL) bool {
	rt.mu.RLock()
	target := rt.jwksURL
	rt.mu.RUnlock()
	if target == nil || u == nil {
		return false
	}
	return u.Scheme == target.Scheme &&
		strings.EqualFold(u.Host, target.Host) &&
		u.Path == target.Path &&
		u.RawQuery == target.RawQuery
}

func (rt *jwksValidatingRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) {
	resp, err := rt.base.RoundTrip(req)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK || !rt.matchesJWKSURI(req.URL) {
		return resp, nil
	}

	body, readErr := io.ReadAll(io.LimitReader(resp.Body, maxJWKSBodySize+1))
	_ = resp.Body.Close()
	if readErr != nil {
		return nil, fmt.Errorf("oidc_rp: failed to read JWKS response: %w", readErr)
	}
	if len(body) > maxJWKSBodySize {
		return nil, fmt.Errorf("oidc_rp: JWKS response exceeds maximum size of %d bytes", maxJWKSBodySize)
	}
	if err := validateJWKSKeyStrength(body); err != nil {
		return nil, err
	}
	resp.Body = io.NopCloser(bytes.NewReader(body))
	resp.ContentLength = int64(len(body))
	return resp, nil
}

func validateJWKSKeyStrength(body []byte) error {
	var doc struct {
		Keys []struct {
			Kty string `json:"kty"`
			Crv string `json:"crv"`
			N   string `json:"n"`
		} `json:"keys"`
	}
	if err := json.Unmarshal(body, &doc); err != nil {
		return fmt.Errorf("oidc_rp: failed to parse JWKS JSON: %w", err)
	}
	if doc.Keys == nil {
		return fmt.Errorf("oidc_rp: JWKS response missing keys array")
	}

	for i, k := range doc.Keys {
		switch k.Kty {
		case "EC":
			if k.Crv != "P-384" && k.Crv != "P-521" {
				return fmt.Errorf("oidc_rp: JWKS key[%d] uses prohibited EC curve %q; must be P-384 or P-521", i, k.Crv)
			}
		case "OKP":
			return fmt.Errorf("oidc_rp: JWKS key[%d] uses prohibited OKP key type (Ed25519/X25519)", i)
		case "RSA":
			if k.N == "" {
				return fmt.Errorf("oidc_rp: JWKS key[%d] RSA modulus n is missing", i)
			}
			nb, err := base64.RawURLEncoding.DecodeString(k.N)
			if err != nil {
				return fmt.Errorf("oidc_rp: JWKS key[%d] has invalid RSA modulus encoding: %w", i, err)
			}
			if bits := new(big.Int).SetBytes(nb).BitLen(); bits < crypto.MinRSAKeyBits {
				return fmt.Errorf("oidc_rp: JWKS key[%d] RSA key size %d bits is below minimum %d bits", i, bits, crypto.MinRSAKeyBits)
			}
		default:
			return fmt.Errorf("oidc_rp: JWKS key[%d] uses unsupported or prohibited key type %q", i, k.Kty)
		}
	}
	return nil
}

func wrapHTTPClientForJWKS(ctx context.Context) (context.Context, *jwksValidatingRoundTripper) {
	baseClient := http.DefaultClient
	if c, ok := ctx.Value(oauth2.HTTPClient).(*http.Client); ok && c != nil {
		baseClient = c
	}
	wrappedClient := *baseClient
	baseTransport := wrappedClient.Transport
	if baseTransport == nil {
		baseTransport = http.DefaultTransport
	}
	rt := &jwksValidatingRoundTripper{base: baseTransport}
	wrappedClient.Transport = rt
	return context.WithValue(ctx, oauth2.HTTPClient, &wrappedClient), rt
}

// OIDCRelyingParty validates tokens issued by an external OIDC provider and
// handles the Authorization Code flow on behalf of the application.
type OIDCRelyingParty struct {
	cfg           OIDCRPConfig
	provider      *gooidc.Provider
	verifier      *gooidc.IDTokenVerifier
	oauth2        oauth2.Config
	discovery     map[string]interface{}
	discoveryOnce sync.Once
}

// NewOIDCRelyingParty creates an OIDCRelyingParty by discovering the provider's
// OIDC configuration from cfg.IssuerURL and configuring token verification.
func NewOIDCRelyingParty(ctx context.Context, cfg OIDCRPConfig) (*OIDCRelyingParty, error) {
	if err := cfg.Validate(); err != nil {
		return nil, fmt.Errorf("oidc_rp: invalid config: %w", err)
	}

	providerCtx, jwksRT := wrapHTTPClientForJWKS(ctx)
	provider, err := gooidc.NewProvider(providerCtx, cfg.IssuerURL)
	if err != nil {
		return nil, fmt.Errorf("oidc_rp: provider discovery failed for %q: %w", cfg.IssuerURL, err)
	}
	var discovery struct {
		JWKSURI string `json:"jwks_uri"`
	}
	if err := provider.Claims(&discovery); err != nil {
		return nil, fmt.Errorf("oidc_rp: failed to read discovery document for %q: %w", cfg.IssuerURL, err)
	}
	if discovery.JWKSURI == "" {
		return nil, fmt.Errorf("oidc_rp: discovery document for %q missing jwks_uri", cfg.IssuerURL)
	}
	if err := jwksRT.setJWKSURI(discovery.JWKSURI); err != nil {
		return nil, err
	}

	verifierCfg := &gooidc.Config{
		ClientID:             cfg.ClientID,
		SupportedSigningAlgs: cfg.Algorithms,
		Now:                  time.Now,
	}
	verifier := provider.Verifier(verifierCfg)

	oauth2Cfg := oauth2.Config{
		ClientID:     cfg.ClientID,
		ClientSecret: cfg.ClientSecret,
		RedirectURL:  cfg.RedirectURL,
		Endpoint:     provider.Endpoint(),
		Scopes:       cfg.Scopes,
	}

	return &OIDCRelyingParty{
		cfg:      cfg,
		provider: provider,
		verifier: verifier,
		oauth2:   oauth2Cfg,
	}, nil
}

// ValidateToken verifies rawToken (signature, iss, aud, exp) and returns its Claims.
// It is the bearer/access-token path and carries no nonce. It enforces MaxTokenSize before parsing.
// If a nonce argument is passed it must be non-empty and must match the token's nonce claim
// (constant-time); an explicit empty nonce is rejected, never treated as "skip".
// Use ValidateIDToken for OIDC ID tokens from an Authorization Code flow.
func (rp *OIDCRelyingParty) ValidateToken(ctx context.Context, rawToken string, expectedNonce ...string) (*Claims, error) {
	if len(expectedNonce) > 0 {
		if expectedNonce[0] == "" {
			return nil, fmt.Errorf("oidc_rp: explicit empty nonce rejected; omit the argument for access tokens")
		}
		return rp.validate(ctx, rawToken, expectedNonce[0])
	}
	return rp.validate(ctx, rawToken, "")
}

// ValidateIDToken verifies an OIDC ID token and enforces the nonce binding (SEC-GO-06).
// expectedNonce is required: an empty value, a missing nonce claim, or a mismatched
// nonce all fail. The comparison is constant-time.
func (rp *OIDCRelyingParty) ValidateIDToken(ctx context.Context, rawToken string, expectedNonce string) (*Claims, error) {
	if expectedNonce == "" {
		return nil, fmt.Errorf("oidc_rp: expected nonce is required for ID token validation")
	}
	return rp.validate(ctx, rawToken, expectedNonce)
}

// validate is the shared verification core. An empty nonce means the nonce check is not requested.
func (rp *OIDCRelyingParty) validate(ctx context.Context, rawToken string, expectedNonce string) (*Claims, error) {
	if len(rawToken) > MaxTokenSize {
		return nil, fmt.Errorf("oidc_rp: token size %d exceeds maximum of %d bytes", len(rawToken), MaxTokenSize)
	}

	idToken, err := rp.verifier.Verify(ctx, rawToken)
	if err != nil {
		return nil, fmt.Errorf("oidc_rp: token verification failed: %w", err)
	}

	if expectedNonce != "" {
		var nonceClaims struct {
			Nonce string `json:"nonce"`
		}
		if err := idToken.Claims(&nonceClaims); err != nil {
			return nil, fmt.Errorf("oidc_rp: failed to extract nonce claim: %w", err)
		}
		if nonceClaims.Nonce == "" || subtle.ConstantTimeCompare([]byte(nonceClaims.Nonce), []byte(expectedNonce)) != 1 {
			return nil, fmt.Errorf("oidc_rp: nonce mismatch")
		}
	}

	var raw struct {
		Scope  []string               `json:"scope"`
		Roles  []string               `json:"roles"`
		Teams  []string               `json:"teams"`
		Tenant string                 `json:"tenant"`
		Ext    map[string]interface{} `json:"ext"`
	}
	if err := idToken.Claims(&raw); err != nil {
		return nil, fmt.Errorf("oidc_rp: failed to extract custom claims: %w", err)
	}

	claims := &Claims{
		Sub:    idToken.Subject,
		Iss:    idToken.Issuer,
		Aud:    idToken.Audience,
		Iat:    idToken.IssuedAt,
		Exp:    idToken.Expiry,
		Scope:  raw.Scope,
		Roles:  raw.Roles,
		Teams:  raw.Teams,
		Tenant: raw.Tenant,
		Ext:    raw.Ext,
	}

	if err := claims.Validate(); err != nil {
		return nil, fmt.Errorf("oidc_rp: invalid claims: %w", err)
	}

	return claims, nil
}

// AuthCodeURL returns the URL to redirect the user to for authorization.
func (rp *OIDCRelyingParty) AuthCodeURL(state string, opts ...oauth2.AuthCodeOption) string {
	return rp.oauth2.AuthCodeURL(state, opts...)
}

// Exchange exchanges the authorization code for a TokenSet.
func (rp *OIDCRelyingParty) Exchange(ctx context.Context, code string, opts ...oauth2.AuthCodeOption) (*TokenSet, error) {
	token, err := rp.oauth2.Exchange(ctx, code, opts...)
	if err != nil {
		return nil, fmt.Errorf("oidc_rp: code exchange failed: %w", err)
	}

	idTokenRaw, ok := token.Extra("id_token").(string)
	if !ok || idTokenRaw == "" {
		return nil, fmt.Errorf("oidc_rp: id_token missing or invalid in exchange response")
	}

	expiresIn := int64(0)
	if !token.Expiry.IsZero() {
		expiresIn = int64(time.Until(token.Expiry).Seconds())
	}

	return &TokenSet{
		AccessToken:  token.AccessToken,
		IDToken:      idTokenRaw,
		RefreshToken: token.RefreshToken,
		ExpiresIn:    expiresIn,
		TokenType:    token.TokenType,
	}, nil
}

// ValidateState compares the received state with the expected state using
// constant-time comparison to prevent timing attacks.
func (rp *OIDCRelyingParty) ValidateState(received, expected string) bool {
	return subtle.ConstantTimeCompare([]byte(received), []byte(expected)) == 1
}

// Refresh exchanges a refresh token for a new TokenSet.
// It calls the provider's token_endpoint with grant_type=refresh_token.
func (rp *OIDCRelyingParty) Refresh(ctx context.Context, refreshToken string) (*TokenSet, error) {
	token := &oauth2.Token{RefreshToken: refreshToken}
	tokenSource := rp.oauth2.TokenSource(ctx, token)
	newToken, err := tokenSource.Token()
	if err != nil {
		return nil, fmt.Errorf("oidc_rp: refresh failed: %w", err)
	}
	idTokenRaw, _ := newToken.Extra("id_token").(string)
	expiresIn := int64(0)
	if !newToken.Expiry.IsZero() {
		expiresIn = int64(time.Until(newToken.Expiry).Seconds())
	}
	return &TokenSet{
		AccessToken:  newToken.AccessToken,
		IDToken:      idTokenRaw,
		RefreshToken: newToken.RefreshToken,
		ExpiresIn:    expiresIn,
		TokenType:    newToken.TokenType,
	}, nil
}

// Revoke calls the provider's revocation endpoint (RFC 7009) to invalidate a token.
// tokenTypeHint is optional (e.g., "access_token" or "refresh_token").
func (rp *OIDCRelyingParty) Revoke(ctx context.Context, token string, tokenTypeHint string) error {
	discovery, err := rp.getDiscovery(ctx)
	if err != nil {
		return fmt.Errorf("oidc_rp: revoke discovery failed: %w", err)
	}
	revocationEndpoint, ok := discovery["revocation_endpoint"].(string)
	if !ok || revocationEndpoint == "" {
		return fmt.Errorf("oidc_rp: provider does not support token revocation")
	}

	params := url.Values{"token": {token}, "client_id": {rp.cfg.ClientID}}
	if tokenTypeHint != "" {
		params.Set("token_type_hint", tokenTypeHint)
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, revocationEndpoint,
		strings.NewReader(params.Encode()))
	if err != nil {
		return fmt.Errorf("oidc_rp: revoke request creation failed: %w", err)
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.SetBasicAuth(rp.cfg.ClientID, rp.cfg.ClientSecret)

	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return fmt.Errorf("oidc_rp: revoke request failed: %w", err)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode >= 400 {
		return fmt.Errorf("oidc_rp: revoke returned status %d", resp.StatusCode)
	}
	return nil
}

// Introspect calls the provider's introspection endpoint (RFC 7662).
// Returns the introspection response as a map. "active" key indicates token validity.
func (rp *OIDCRelyingParty) Introspect(ctx context.Context, token string) (map[string]interface{}, error) {
	discovery, err := rp.getDiscovery(ctx)
	if err != nil {
		return nil, fmt.Errorf("oidc_rp: introspect discovery failed: %w", err)
	}
	introspectionEndpoint, ok := discovery["introspection_endpoint"].(string)
	if !ok || introspectionEndpoint == "" {
		return nil, fmt.Errorf("oidc_rp: provider does not support token introspection")
	}

	params := url.Values{"token": {token}, "client_id": {rp.cfg.ClientID}}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, introspectionEndpoint,
		strings.NewReader(params.Encode()))
	if err != nil {
		return nil, fmt.Errorf("oidc_rp: introspect request creation failed: %w", err)
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.SetBasicAuth(rp.cfg.ClientID, rp.cfg.ClientSecret)

	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("oidc_rp: introspect request failed: %w", err)
	}
	defer func() { _ = resp.Body.Close() }()

	var result map[string]interface{}
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		return nil, fmt.Errorf("oidc_rp: introspect response decode failed: %w", err)
	}
	return result, nil
}

// getDiscovery fetches and caches the OIDC provider's discovery document.
// It is called once and the result is cached in the OIDCRelyingParty instance.
func (rp *OIDCRelyingParty) getDiscovery(ctx context.Context) (map[string]interface{}, error) {
	var discoveryErr error
	rp.discoveryOnce.Do(func() {
		endpoint := strings.TrimSuffix(rp.cfg.IssuerURL, "/") + "/.well-known/openid-configuration"
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
		if err != nil {
			discoveryErr = fmt.Errorf("failed to create discovery request: %w", err)
			return
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			discoveryErr = fmt.Errorf("failed to fetch discovery document: %w", err)
			return
		}
		defer func() { _ = resp.Body.Close() }()
		if resp.StatusCode != http.StatusOK {
			discoveryErr = fmt.Errorf("discovery request returned status %d", resp.StatusCode)
			return
		}
		if err := json.NewDecoder(resp.Body).Decode(&rp.discovery); err != nil {
			discoveryErr = fmt.Errorf("failed to decode discovery document: %w", err)
			return
		}
	})
	if discoveryErr != nil {
		return nil, discoveryErr
	}
	return rp.discovery, nil
}
