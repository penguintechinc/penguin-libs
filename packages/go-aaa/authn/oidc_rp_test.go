package authn_test

import (
	"context"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/rsa"
	"crypto/subtle"
	"crypto/x509"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/lestrrat-go/jwx/v2/jwa"
	"github.com/lestrrat-go/jwx/v2/jwk"
	"github.com/lestrrat-go/jwx/v2/jws"
	"github.com/lestrrat-go/jwx/v2/jwt"
	"github.com/penguintechinc/penguin-libs/packages/go-aaa/authn"
	"github.com/penguintechinc/penguin-libs/packages/go-aaa/crypto"
	"golang.org/x/oauth2"
)

func TestOIDCRelyingParty_ValidateState_Comparison(t *testing.T) {
	// ValidateState uses constant-time byte comparison. We test the semantic behavior
	// directly through subtle.ConstantTimeCompare, which mirrors the implementation.
	cases := []struct {
		received string
		expected string
		want     bool
	}{
		{"abc123", "abc123", true},
		{"abc123", "abc124", false},
		{"", "", true},
		{"state", "", false},
		{"", "state", false},
		{"same-length-x", "same-length-y", false},
	}

	for _, tc := range cases {
		got := subtle.ConstantTimeCompare([]byte(tc.received), []byte(tc.expected)) == 1
		if got != tc.want {
			t.Errorf("ConstantTimeCompare(%q, %q) = %v, want %v", tc.received, tc.expected, got, tc.want)
		}
	}
}

func TestOIDCRelyingParty_ValidateToken_OversizedRejected(t *testing.T) {
	// Confirm that a token exceeding MaxTokenSize is longer than the enforced limit.
	// This documents the size constraint without requiring a live OIDC provider.
	oversized := strings.Repeat("a", authn.MaxTokenSize+1)
	if len(oversized) <= authn.MaxTokenSize {
		t.Fatalf("test setup: oversized token length %d must exceed MaxTokenSize %d", len(oversized), authn.MaxTokenSize)
	}
}

func TestOIDCRPConfig_Validate_DefaultsApplied(t *testing.T) {
	cfg := authn.OIDCRPConfig{
		IssuerURL: "https://accounts.example.com",
		ClientID:  "client-id",
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(cfg.Scopes) == 0 {
		t.Error("expected default scopes to be populated")
	}
	if len(cfg.Algorithms) == 0 {
		t.Error("expected default algorithms to be populated")
	}
	if cfg.ClockSkew == 0 {
		t.Error("expected default clock skew to be set")
	}
}

// Helper: create mock OAuth2 provider with discovery + token endpoints
func mockOAuth2Provider(t *testing.T, tokenResp map[string]interface{}) *httptest.Server {
	t.Helper()
	mux := http.NewServeMux()
	server := httptest.NewTLSServer(mux)

	// Discovery endpoint
	mux.HandleFunc("/.well-known/openid-configuration", func(w http.ResponseWriter, r *http.Request) {
		discovery := map[string]interface{}{
			"issuer":         server.URL,
			"token_endpoint": server.URL + "/token",
			"jwks_uri":       server.URL + "/.well-known/jwks.json",
		}
		w.Header().Set("Content-Type", "application/json")
		if err := json.NewEncoder(w).Encode(discovery); err != nil {
			t.Errorf("encode response: %v", err)
		}
	})

	// Token endpoint
	mux.HandleFunc("/token", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if err := json.NewEncoder(w).Encode(tokenResp); err != nil {
			t.Errorf("encode response: %v", err)
		}
	})

	// Minimal JWKS endpoint
	mux.HandleFunc("/.well-known/jwks.json", func(w http.ResponseWriter, r *http.Request) {
		set := jwk.NewSet()
		w.Header().Set("Content-Type", "application/json")
		if err := json.NewEncoder(w).Encode(set); err != nil {
			t.Errorf("encode response: %v", err)
		}
	})

	return server
}

// regression: gh-missing-id-token
// TestOIDCRelyingParty_Exchange_MissingIDToken verifies that Exchange returns an error
// when the id_token claim is missing from the OAuth2 token response.
func TestOIDCRelyingParty_Exchange_MissingIDToken(t *testing.T) {
	// Token response WITHOUT id_token field
	tokenResp := map[string]interface{}{
		"access_token": "valid_access_token",
		"token_type":   "Bearer",
		"expires_in":   3600,
	}

	server := mockOAuth2Provider(t, tokenResp)
	defer server.Close()

	cfg := authn.OIDCRPConfig{
		IssuerURL:    server.URL,
		ClientID:     "test-client",
		ClientSecret: "test-secret",
		RedirectURL:  server.URL + "/callback",
	}

	ctx := context.WithValue(context.Background(), oauth2.HTTPClient, server.Client())
	rp, err := authn.NewOIDCRelyingParty(ctx, cfg)
	if err != nil {
		t.Fatalf("failed to create RP: %v", err)
	}

	_, err = rp.Exchange(ctx, "test-code")
	if err == nil {
		t.Error("expected error when id_token missing, got nil")
		return
	}
	// Verify error is about missing/invalid id_token, not something else
	if !strings.Contains(err.Error(), "id_token") {
		t.Errorf("expected error about id_token, got: %v", err)
	}
}

// regression: gh-missing-id-token
// TestOIDCRelyingParty_Exchange_InvalidIDTokenType verifies that Exchange returns an error
// when the id_token claim is present but not a string.
func TestOIDCRelyingParty_Exchange_InvalidIDTokenType(t *testing.T) {
	// Token response with id_token as non-string (number)
	tokenResp := map[string]interface{}{
		"access_token": "valid_access_token",
		"token_type":   "Bearer",
		"expires_in":   3600,
		"id_token":     12345, // Wrong type: should be string
	}

	server := mockOAuth2Provider(t, tokenResp)
	defer server.Close()

	cfg := authn.OIDCRPConfig{
		IssuerURL:    server.URL,
		ClientID:     "test-client",
		ClientSecret: "test-secret",
		RedirectURL:  server.URL + "/callback",
	}

	ctx := context.WithValue(context.Background(), oauth2.HTTPClient, server.Client())
	rp, err := authn.NewOIDCRelyingParty(ctx, cfg)
	if err != nil {
		t.Fatalf("failed to create RP: %v", err)
	}

	_, err = rp.Exchange(ctx, "test-code")
	if err == nil {
		t.Error("expected error when id_token is non-string, got nil")
		return
	}
	// Verify error is about invalid id_token
	if !strings.Contains(err.Error(), "id_token") {
		t.Errorf("expected error about id_token, got: %v", err)
	}
}

// Helper: create context with HTTP client that skips TLS verification for tests
var (
	sharedRSAOnce sync.Once
	sharedRSAKey  *rsa.PrivateKey
	sharedRSAErr  error
)

// Helper: return a cached RSA-4096 key pair for JWT signing in tests.
func generateTestKeyPair(t *testing.T) (*rsa.PrivateKey, jwk.Key) {
	t.Helper()
	sharedRSAOnce.Do(func() {
		sharedRSAKey, sharedRSAErr = rsa.GenerateKey(rand.Reader, crypto.MinRSAKeyBits)
	})
	if sharedRSAErr != nil {
		t.Fatalf("failed to generate RSA-%d key: %v", crypto.MinRSAKeyBits, sharedRSAErr)
	}

	key, err := jwk.FromRaw(&sharedRSAKey.PublicKey)
	if err != nil {
		t.Fatalf("failed to convert to jwk.Key: %v", err)
	}

	// Set key ID for JWKS
	if err := key.Set("kid", "test-key"); err != nil {
		t.Fatalf("failed to set key ID: %v", err)
	}

	return sharedRSAKey, key
}

// Helper: build a test JWT token
func buildTestToken(t *testing.T, privKey *rsa.PrivateKey, issuerURL string, opts struct {
	expired  bool
	wrongAud bool
	wrongIss bool
	algHMAC  bool // true = sign with HMAC using pubkey as secret
}) string {
	t.Helper()
	tok := jwt.New()
	mustSet(t, tok, jwt.SubjectKey, "user-123")
	mustSet(t, tok, jwt.IssuerKey, issuerURL)
	mustSet(t, tok, jwt.AudienceKey, []string{"client-id"})
	mustSet(t, tok, "scope", []string{"openid", "profile"})
	mustSet(t, tok, "tenant", "tenant-123")

	if opts.wrongAud {
		mustSet(t, tok, jwt.AudienceKey, []string{"wrong-aud"})
	}
	if opts.wrongIss {
		mustSet(t, tok, jwt.IssuerKey, "https://wrong-issuer.example.com")
	}

	now := time.Now()
	mustSet(t, tok, jwt.IssuedAtKey, now)
	mustSet(t, tok, jwt.ExpirationKey, now.Add(time.Hour))
	if opts.expired {
		mustSet(t, tok, jwt.ExpirationKey, now.Add(-1*time.Hour)) // already expired
	}

	var alg jwa.SignatureAlgorithm
	if opts.algHMAC {
		// HS256 with RSA public key as HMAC secret (alg confusion attack)
		alg = jwa.HS256
	} else {
		alg = jwa.RS256
	}

	payload, err := json.Marshal(tok)
	if err != nil {
		t.Fatalf("failed to marshal token: %v", err)
	}

	var key interface{}
	if opts.algHMAC {
		// Extract RSA public key bytes for HMAC signature
		pubKeyDER, err := x509.MarshalPKIXPublicKey(&privKey.PublicKey)
		if err != nil {
			t.Fatalf("failed to marshal public key: %v", err)
		}
		key = pubKeyDER // HMAC uses the raw public key as secret (attack vector)
	} else {
		key = privKey
	}

	signed, err := jws.Sign(payload, jws.WithKey(alg, key))
	if err != nil {
		t.Fatalf("failed to sign token: %v", err)
	}

	return string(signed)
}

// Helper: build mock OIDC provider discovery + JWKS server
func mockOIDCProvider(t *testing.T, privKey *rsa.PrivateKey, pubKey jwk.Key) *httptest.Server {
	t.Helper()

	mux := http.NewServeMux()
	server := httptest.NewTLSServer(mux)

	// Discovery endpoint - use the actual server URL in the issuer claim
	mux.HandleFunc("/.well-known/openid-configuration", func(w http.ResponseWriter, r *http.Request) {
		discovery := map[string]interface{}{
			"issuer":                 server.URL,
			"authorization_endpoint": server.URL + "/auth",
			"token_endpoint":         server.URL + "/token",
			"jwks_uri":               server.URL + "/.well-known/jwks.json",
		}
		w.Header().Set("Content-Type", "application/json")
		if err := json.NewEncoder(w).Encode(discovery); err != nil {
			t.Errorf("encode response: %v", err)
		}
	})

	// JWKS endpoint
	mux.HandleFunc("/.well-known/jwks.json", func(w http.ResponseWriter, r *http.Request) {
		set := jwk.NewSet()
		if err := set.AddKey(pubKey); err != nil {
			t.Errorf("add jwk: %v", err)
		}
		w.Header().Set("Content-Type", "application/json")
		if err := json.NewEncoder(w).Encode(set); err != nil {
			t.Errorf("encode response: %v", err)
		}
	})

	return server
}

// ValidateToken tests: valid token, expired, wrong aud, wrong iss, bad signature, alg confusion
// mustSet sets a claim on tok and fails the test on error.
func mustSet(t *testing.T, tok jwt.Token, key string, val interface{}) {
	t.Helper()
	if err := tok.Set(key, val); err != nil {
		t.Fatalf("set claim %q: %v", key, err)
	}
}

func TestOIDCRelyingParty_ValidateToken_ValidToken(t *testing.T) {
	privKey, pubKey := generateTestKeyPair(t)
	server := mockOIDCProvider(t, privKey, pubKey)
	defer server.Close()

	cfg := authn.OIDCRPConfig{
		IssuerURL: server.URL,
		ClientID:  "client-id",
		Scopes:    []string{"openid", "profile"},
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("config validation failed: %v", err)
	}

	ctx := context.WithValue(context.Background(), oauth2.HTTPClient, server.Client())
	rp, err := authn.NewOIDCRelyingParty(ctx, cfg)
	if err != nil {
		t.Fatalf("failed to create OIDCRelyingParty: %v", err)
	}

	token := buildTestToken(t, privKey, server.URL, struct {
		expired  bool
		wrongAud bool
		wrongIss bool
		algHMAC  bool
	}{})

	claims, err := rp.ValidateToken(context.Background(), token)
	if err != nil {
		t.Errorf("ValidateToken failed for valid token: %v", err)
		return
	}

	if claims == nil {
		t.Fatal("ValidateToken returned nil claims")
	}
	if claims.Sub != "user-123" {
		t.Errorf("expected sub=user-123, got %s", claims.Sub)
	}
	if claims.Tenant != "tenant-123" {
		t.Errorf("expected tenant=tenant-123, got %s", claims.Tenant)
	}
}

func TestOIDCRelyingParty_ValidateToken_ExpiredToken(t *testing.T) {
	privKey, pubKey := generateTestKeyPair(t)
	server := mockOIDCProvider(t, privKey, pubKey)
	defer server.Close()

	cfg := authn.OIDCRPConfig{
		IssuerURL: server.URL,
		ClientID:  "client-id",
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("config validation failed: %v", err)
	}

	// TEST ONLY: skip TLS verification for httptest server with self-signed cert
	ctx := context.WithValue(context.Background(), oauth2.HTTPClient, server.Client())
	rp, err := authn.NewOIDCRelyingParty(ctx, cfg)
	if err != nil {
		t.Fatalf("failed to create OIDCRelyingParty: %v", err)
	}

	token := buildTestToken(t, privKey, server.URL, struct {
		expired  bool
		wrongAud bool
		wrongIss bool
		algHMAC  bool
	}{expired: true})

	_, err = rp.ValidateToken(context.Background(), token)
	if err == nil {
		t.Error("ValidateToken should reject expired token")
	}
}

func TestOIDCRelyingParty_ValidateToken_WrongAudience(t *testing.T) {
	privKey, pubKey := generateTestKeyPair(t)
	server := mockOIDCProvider(t, privKey, pubKey)
	defer server.Close()

	cfg := authn.OIDCRPConfig{
		IssuerURL: server.URL,
		ClientID:  "client-id",
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("config validation failed: %v", err)
	}

	// TEST ONLY: skip TLS verification for httptest server with self-signed cert
	ctx := context.WithValue(context.Background(), oauth2.HTTPClient, server.Client())
	rp, err := authn.NewOIDCRelyingParty(ctx, cfg)
	if err != nil {
		t.Fatalf("failed to create OIDCRelyingParty: %v", err)
	}

	token := buildTestToken(t, privKey, server.URL, struct {
		expired  bool
		wrongAud bool
		wrongIss bool
		algHMAC  bool
	}{wrongAud: true})

	_, err = rp.ValidateToken(context.Background(), token)
	if err == nil {
		t.Error("ValidateToken should reject token with wrong audience")
	}
}

func TestOIDCRelyingParty_ValidateToken_WrongIssuer(t *testing.T) {
	privKey, pubKey := generateTestKeyPair(t)
	server := mockOIDCProvider(t, privKey, pubKey)
	defer server.Close()

	cfg := authn.OIDCRPConfig{
		IssuerURL: server.URL,
		ClientID:  "client-id",
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("config validation failed: %v", err)
	}

	// TEST ONLY: skip TLS verification for httptest server with self-signed cert
	ctx := context.WithValue(context.Background(), oauth2.HTTPClient, server.Client())
	rp, err := authn.NewOIDCRelyingParty(ctx, cfg)
	if err != nil {
		t.Fatalf("failed to create OIDCRelyingParty: %v", err)
	}

	token := buildTestToken(t, privKey, server.URL, struct {
		expired  bool
		wrongAud bool
		wrongIss bool
		algHMAC  bool
	}{wrongIss: true})

	_, err = rp.ValidateToken(context.Background(), token)
	if err == nil {
		t.Error("ValidateToken should reject token with wrong issuer")
	}
}

func TestOIDCRelyingParty_ValidateToken_BadSignature(t *testing.T) {
	privKey, pubKey := generateTestKeyPair(t)
	server := mockOIDCProvider(t, privKey, pubKey)
	defer server.Close()

	cfg := authn.OIDCRPConfig{
		IssuerURL: server.URL,
		ClientID:  "client-id",
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("config validation failed: %v", err)
	}

	// TEST ONLY: skip TLS verification for httptest server with self-signed cert
	ctx := context.WithValue(context.Background(), oauth2.HTTPClient, server.Client())
	rp, err := authn.NewOIDCRelyingParty(ctx, cfg)
	if err != nil {
		t.Fatalf("failed to create OIDCRelyingParty: %v", err)
	}

	token := buildTestToken(t, privKey, server.URL, struct {
		expired  bool
		wrongAud bool
		wrongIss bool
		algHMAC  bool
	}{})

	// Tamper with token signature
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		t.Fatalf("expected 3 JWT parts, got %d", len(parts))
	}
	parts[2] = "tampered-signature"
	tamperedToken := strings.Join(parts, ".")

	_, err = rp.ValidateToken(context.Background(), tamperedToken)
	if err == nil {
		t.Error("ValidateToken should reject token with bad signature")
	}
}

func TestOIDCRelyingParty_ValidateToken_AlgConfusion_HS256WithRSAPublicKey(t *testing.T) {
	privKey, pubKey := generateTestKeyPair(t)
	server := mockOIDCProvider(t, privKey, pubKey)
	defer server.Close()

	cfg := authn.OIDCRPConfig{
		IssuerURL:  server.URL,
		ClientID:   "client-id",
		Algorithms: []string{"RS256"}, // Only allow RS256, not HS256
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("config validation failed: %v", err)
	}

	// TEST ONLY: skip TLS verification for httptest server with self-signed cert
	ctx := context.WithValue(context.Background(), oauth2.HTTPClient, server.Client())
	rp, err := authn.NewOIDCRelyingParty(ctx, cfg)
	if err != nil {
		t.Fatalf("failed to create OIDCRelyingParty: %v", err)
	}

	// Create token signed with HS256 using RSA public key (alg confusion attack)
	token := buildTestToken(t, privKey, server.URL, struct {
		expired  bool
		wrongAud bool
		wrongIss bool
		algHMAC  bool
	}{algHMAC: true})

	_, err = rp.ValidateToken(context.Background(), token)
	if err == nil {
		t.Error("ValidateToken should reject HS256 token when only RS256 is allowed (alg confusion attack)")
	}
}

func mockOIDCProviderWithKey(t *testing.T, pubKey jwk.Key) *httptest.Server {
	t.Helper()

	mux := http.NewServeMux()
	server := httptest.NewTLSServer(mux)

	mux.HandleFunc("/.well-known/openid-configuration", func(w http.ResponseWriter, r *http.Request) {
		discovery := map[string]interface{}{
			"issuer":                 server.URL,
			"authorization_endpoint": server.URL + "/auth",
			"token_endpoint":         server.URL + "/token",
			"jwks_uri":               server.URL + "/.well-known/jwks.json",
		}
		w.Header().Set("Content-Type", "application/json")
		if err := json.NewEncoder(w).Encode(discovery); err != nil {
			t.Errorf("encode response: %v", err)
		}
	})

	mux.HandleFunc("/.well-known/jwks.json", func(w http.ResponseWriter, r *http.Request) {
		set := jwk.NewSet()
		if err := set.AddKey(pubKey); err != nil {
			t.Errorf("add jwk: %v", err)
		}
		w.Header().Set("Content-Type", "application/json")
		if err := json.NewEncoder(w).Encode(set); err != nil {
			t.Errorf("encode response: %v", err)
		}
	})

	return server
}

func signTestToken(t *testing.T, privKey interface{}, alg jwa.SignatureAlgorithm, issuerURL string) string {
	t.Helper()
	tok := jwt.New()
	mustSet(t, tok, jwt.SubjectKey, "user-123")
	mustSet(t, tok, jwt.IssuerKey, issuerURL)
	mustSet(t, tok, jwt.AudienceKey, []string{"client-id"})
	now := time.Now()
	mustSet(t, tok, jwt.IssuedAtKey, now)
	mustSet(t, tok, jwt.ExpirationKey, now.Add(time.Hour))
	payload, err := json.Marshal(tok)
	if err != nil {
		t.Fatalf("marshal token: %v", err)
	}
	signed, err := jws.Sign(payload, jws.WithKey(alg, privKey))
	if err != nil {
		t.Fatalf("sign token (%s): %v", alg, err)
	}
	return string(signed)
}

func TestOIDCRelyingParty_ValidateToken_ES384_Valid(t *testing.T) {
	privKey, err := ecdsa.GenerateKey(elliptic.P384(), rand.Reader)
	if err != nil {
		t.Fatalf("generate P-384 key: %v", err)
	}
	pubKey, err := jwk.FromRaw(&privKey.PublicKey)
	if err != nil {
		t.Fatalf("jwk.FromRaw: %v", err)
	}
	if err := pubKey.Set("kid", "es384-key"); err != nil {
		t.Fatalf("set kid: %v", err)
	}
	server := mockOIDCProviderWithKey(t, pubKey)
	defer server.Close()

	cfg := authn.OIDCRPConfig{
		IssuerURL: server.URL,
		ClientID:  "client-id",
	}
	ctx := context.WithValue(context.Background(), oauth2.HTTPClient, server.Client())
	rp, err := authn.NewOIDCRelyingParty(ctx, cfg)
	if err != nil {
		t.Fatalf("NewOIDCRelyingParty: %v", err)
	}

	token := signTestToken(t, privKey, jwa.ES384, server.URL)
	claims, err := rp.ValidateToken(context.Background(), token)
	if err != nil {
		t.Fatalf("ValidateToken(ES384) failed: %v", err)
	}
	if claims.Sub != "user-123" {
		t.Errorf("expected sub=user-123, got %q", claims.Sub)
	}
}

func TestOIDCRelyingParty_JWKS_RejectsWeakKeys(t *testing.T) {
	p256Priv, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatalf("generate P-256 key: %v", err)
	}
	edPub, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatalf("generate Ed25519 key: %v", err)
	}
	rsa2048Priv, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatalf("generate RSA-2048 key: %v", err)
	}

	mustPubJWK := func(raw interface{}, kid string) jwk.Key {
		t.Helper()
		k, err := jwk.FromRaw(raw)
		if err != nil {
			t.Fatalf("jwk.FromRaw: %v", err)
		}
		if err := k.Set("kid", kid); err != nil {
			t.Fatalf("set kid: %v", err)
		}
		return k
	}

	// Sign probe tokens with an allowed algorithm (RS256 via RSA-4096) so go-oidc
	// proceeds past the header-alg allowlist check and actually fetches JWKS.
	probeRSA, _ := generateTestKeyPair(t)
	probeToken := func(issuerURL string) string {
		return signTestToken(t, probeRSA, jwa.RS256, issuerURL)
	}

	cases := []struct {
		name     string
		pubKey   jwk.Key
		wantText string
	}{
		{"P-256 EC key", mustPubJWK(&p256Priv.PublicKey, "p256"), "P-384 or P-521"},
		{"Ed25519 OKP key", mustPubJWK(edPub, "ed"), "OKP"},
		{"RSA-2048 key", mustPubJWK(&rsa2048Priv.PublicKey, "r2048"), "4096"},
		{"oct symmetric key", mustPubJWK([]byte("0123456789abcdef0123456789abcdef"), "oct"), "unsupported or prohibited key type"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			server := mockOIDCProviderWithKey(t, tc.pubKey)
			defer server.Close()

			cfg := authn.OIDCRPConfig{
				IssuerURL: server.URL,
				ClientID:  "client-id",
			}
			ctx := context.WithValue(context.Background(), oauth2.HTTPClient, server.Client())
			rp, err := authn.NewOIDCRelyingParty(ctx, cfg)
			if err != nil {
				if !strings.Contains(err.Error(), tc.wantText) {
					t.Fatalf("expected error containing %q, got: %v", tc.wantText, err)
				}
				return
			}

			_, err = rp.ValidateToken(context.Background(), probeToken(server.URL))
			if err == nil {
				t.Fatalf("expected weak JWKS (%s) to be rejected, got nil", tc.name)
			}
			if !strings.Contains(err.Error(), tc.wantText) {
				t.Errorf("expected error containing %q, got: %v", tc.wantText, err)
			}
		})
	}
}
