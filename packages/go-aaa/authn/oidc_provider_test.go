package authn_test

import (
	"context"
	"encoding/json"
	"slices"
	"testing"
	"time"

	"github.com/lestrrat-go/jwx/v2/jwa"
	"github.com/lestrrat-go/jwx/v2/jwk"
	"github.com/lestrrat-go/jwx/v2/jws"
	"github.com/penguintechinc/penguin-libs/packages/go-aaa/authn"
	"github.com/penguintechinc/penguin-libs/packages/go-aaa/crypto"
)

type staticKeyStore struct {
	signingKey jwk.Key
	keySet     jwk.Set
}

func newStaticKeyStore(t *testing.T, raw interface{}, alg jwa.SignatureAlgorithm) crypto.KeyStore {
	t.Helper()
	sk, err := jwk.FromRaw(raw)
	if err != nil {
		t.Fatalf("jwk.FromRaw: %v", err)
	}
	if err := sk.Set(jwk.AlgorithmKey, alg); err != nil {
		t.Fatalf("set alg: %v", err)
	}
	pub, err := sk.PublicKey()
	if err != nil {
		t.Fatalf("PublicKey: %v", err)
	}
	set := jwk.NewSet()
	if err := set.AddKey(pub); err != nil {
		t.Fatalf("AddKey: %v", err)
	}
	return &staticKeyStore{signingKey: sk, keySet: set}
}

func (s *staticKeyStore) GetSigningKey() (jwk.Key, error) { return s.signingKey, nil }
func (s *staticKeyStore) GetKeySet() (jwk.Set, error)     { return s.keySet, nil }
func (s *staticKeyStore) RotateKey() error                { return nil }

func TestOIDCProvider_IssueTokenSet_AllowedAlgorithms(t *testing.T) {
	rsaKey, _ := generateTestKeyPair(t)
	cases := []struct {
		alg    string
		jwaAlg jwa.SignatureAlgorithm
		ks     func(t *testing.T) crypto.KeyStore
	}{
		{"ES384", jwa.ES384, func(t *testing.T) crypto.KeyStore {
			ks, err := crypto.NewMemoryKeyStore(crypto.AlgorithmES384)
			if err != nil {
				t.Fatalf("NewMemoryKeyStore(ES384): %v", err)
			}
			return ks
		}},
		{"ES512", jwa.ES512, func(t *testing.T) crypto.KeyStore {
			ks, err := crypto.NewMemoryKeyStore(crypto.AlgorithmES512)
			if err != nil {
				t.Fatalf("NewMemoryKeyStore(ES512): %v", err)
			}
			return ks
		}},
		{"RS256", jwa.RS256, func(t *testing.T) crypto.KeyStore { return newStaticKeyStore(t, rsaKey, jwa.RS256) }},
		{"RS384", jwa.RS384, func(t *testing.T) crypto.KeyStore { return newStaticKeyStore(t, rsaKey, jwa.RS384) }},
		{"RS512", jwa.RS512, func(t *testing.T) crypto.KeyStore { return newStaticKeyStore(t, rsaKey, jwa.RS512) }},
	}

	for _, tc := range cases {
		t.Run(tc.alg, func(t *testing.T) {
			ks := tc.ks(t)
			prov, err := authn.NewOIDCProvider(authn.OIDCProviderConfig{
				Issuer:    "https://issuer.example.com",
				Audiences: []string{"my-app"},
				Algorithm: tc.alg,
			}, ks)
			if err != nil {
				t.Fatalf("NewOIDCProvider(%s): %v", tc.alg, err)
			}
			now := time.Now()
			ts, err := prov.IssueTokenSet(context.Background(), &authn.Claims{
				Sub: "user-123",
				Iss: "https://issuer.example.com",
				Aud: []string{"my-app"},
				Iat: now,
				Exp: now.Add(time.Hour),
			})
			if err != nil {
				t.Fatalf("IssueTokenSet(%s): %v", tc.alg, err)
			}
			msg, err := jws.ParseString(ts.AccessToken)
			if err != nil {
				t.Fatalf("jws.ParseString: %v", err)
			}
			if got := msg.Signatures()[0].ProtectedHeaders().Algorithm(); got != tc.jwaAlg {
				t.Errorf("expected JWT header alg %s, got %s", tc.jwaAlg, got)
			}
			pubSet, err := ks.GetKeySet()
			if err != nil {
				t.Fatalf("GetKeySet: %v", err)
			}
			pubKey, ok := pubSet.Key(0)
			if !ok {
				t.Fatal("missing public key")
			}
			if _, err := jws.Verify([]byte(ts.AccessToken), jws.WithKey(tc.jwaAlg, pubKey)); err != nil {
				t.Fatalf("jws.Verify(%s): %v", tc.alg, err)
			}
		})
	}
}

func TestOIDCProvider_RejectsES256(t *testing.T) {
	ks, err := crypto.NewMemoryKeyStore(crypto.AlgorithmES384)
	if err != nil {
		t.Fatalf("NewMemoryKeyStore: %v", err)
	}
	if _, err := authn.NewOIDCProvider(authn.OIDCProviderConfig{
		Issuer:    "https://issuer.example.com",
		Audiences: []string{"my-app"},
		Algorithm: "ES256",
	}, ks); err == nil {
		t.Fatal("expected NewOIDCProvider to reject ES256")
	}
}

func TestOIDCProvider_DiscoveryDocument_ExcludesES256(t *testing.T) {
	ks, err := crypto.NewMemoryKeyStore(crypto.AlgorithmES384)
	if err != nil {
		t.Fatalf("NewMemoryKeyStore: %v", err)
	}
	prov, err := authn.NewOIDCProvider(authn.OIDCProviderConfig{
		Issuer:    "https://issuer.example.com",
		Audiences: []string{"my-app"},
	}, ks)
	if err != nil {
		t.Fatalf("NewOIDCProvider: %v", err)
	}
	raw, err := prov.DiscoveryDocument()
	if err != nil {
		t.Fatalf("DiscoveryDocument: %v", err)
	}
	var doc struct {
		Algs []string `json:"id_token_signing_alg_values_supported"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("unmarshal discovery: %v", err)
	}
	if slices.Contains(doc.Algs, "ES256") {
		t.Fatalf("discovery document must not advertise ES256, got %v", doc.Algs)
	}
	if !slices.Equal(doc.Algs, authn.AllowedProviderAlgorithms) {
		t.Errorf("discovery algs = %v, want %v", doc.Algs, authn.AllowedProviderAlgorithms)
	}
}
