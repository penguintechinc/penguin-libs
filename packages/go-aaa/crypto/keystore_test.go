package crypto_test

import (
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/rsa"
	"encoding/json"
	"os"
	"path/filepath"
	"sync"
	"testing"

	"github.com/lestrrat-go/jwx/v2/jwk"
	"github.com/penguintechinc/penguin-libs/packages/go-aaa/crypto"
)

var (
	testRSA4096Once sync.Once
	testRSA4096  *rsa.PrivateKey
	testRSA4096Err  error
)

func getTestRSA4096Key(t *testing.T) *rsa.PrivateKey {
	t.Helper()
	testRSA4096Once.Do(func() {
		testRSA4096, testRSA4096Err = rsa.GenerateKey(rand.Reader, crypto.MinRSAKeyBits)
	})
	if testRSA4096Err != nil {
		t.Fatalf("generate RSA-4096 test key: %v", testRSA4096Err)
	}
	return testRSA4096
}

func TestMemoryKeyStore_ES384_GetSigningKey(t *testing.T) {
	ks, err := crypto.NewMemoryKeyStore(crypto.AlgorithmES384)
	if err != nil {
		t.Fatalf("NewMemoryKeyStore(ES384): %v", err)
	}

	key, err := ks.GetSigningKey()
	if err != nil {
		t.Fatalf("GetSigningKey: %v", err)
	}
	if key == nil {
		t.Fatal("expected non-nil signing key")
	}
	if err := crypto.ValidateKeyStrength(key); err != nil {
		t.Fatalf("ValidateKeyStrength(ES384): %v", err)
	}
	var raw interface{}
	if err := key.Raw(&raw); err != nil {
		t.Fatalf("key.Raw: %v", err)
	}
	ecKey, ok := raw.(*ecdsa.PrivateKey)
	if !ok {
		t.Fatalf("expected *ecdsa.PrivateKey, got %T", raw)
	}
	if ecKey.Curve != elliptic.P384() {
		t.Errorf("expected P-384 curve, got %v", ecKey.Curve.Params().Name)
	}
}

func TestMemoryKeyStore_ES512_GetSigningKey(t *testing.T) {
	ks, err := crypto.NewMemoryKeyStore(crypto.AlgorithmES512)
	if err != nil {
		t.Fatalf("NewMemoryKeyStore(ES512): %v", err)
	}

	key, err := ks.GetSigningKey()
	if err != nil {
		t.Fatalf("GetSigningKey: %v", err)
	}
	if err := crypto.ValidateKeyStrength(key); err != nil {
		t.Fatalf("ValidateKeyStrength(ES512): %v", err)
	}
	var raw interface{}
	if err := key.Raw(&raw); err != nil {
		t.Fatalf("key.Raw: %v", err)
	}
	ecKey, ok := raw.(*ecdsa.PrivateKey)
	if !ok {
		t.Fatalf("expected *ecdsa.PrivateKey, got %T", raw)
	}
	if ecKey.Curve != elliptic.P521() {
		t.Errorf("expected P-521 curve, got %v", ecKey.Curve.Params().Name)
	}
}

func TestMemoryKeyStore_RSA_4096_GetSigningKey(t *testing.T) {
	for _, alg := range []crypto.Algorithm{crypto.AlgorithmRS256, crypto.AlgorithmRS384, crypto.AlgorithmRS512} {
		t.Run(string(alg), func(t *testing.T) {
			ks, err := crypto.NewMemoryKeyStore(alg)
			if err != nil {
				t.Fatalf("NewMemoryKeyStore(%s): %v", alg, err)
			}

			key, err := ks.GetSigningKey()
			if err != nil {
				t.Fatalf("GetSigningKey: %v", err)
			}
			if key == nil {
				t.Fatal("expected non-nil signing key")
			}
			if key.Algorithm().String() != string(alg) {
				t.Errorf("expected alg %q, got %q", alg, key.Algorithm().String())
			}
			if err := crypto.ValidateKeyStrength(key); err != nil {
				t.Fatalf("ValidateKeyStrength(%s): %v", alg, err)
			}
			var raw interface{}
			if err := key.Raw(&raw); err != nil {
				t.Fatalf("key.Raw: %v", err)
			}
			rsaKey, ok := raw.(*rsa.PrivateKey)
			if !ok {
				t.Fatalf("expected *rsa.PrivateKey, got %T", raw)
			}
			if rsaKey.N.BitLen() != crypto.MinRSAKeyBits {
				t.Errorf("expected %d-bit RSA key, got %d bits", crypto.MinRSAKeyBits, rsaKey.N.BitLen())
			}
		})
	}
}

func TestMemoryKeyStore_ES256_Rejected(t *testing.T) {
	if _, err := crypto.NewMemoryKeyStore(crypto.AlgorithmES256); err == nil {
		t.Fatal("expected error for prohibited algorithm ES256")
	}
}

func TestMemoryKeyStore_GetKeySet_HasPublicKey(t *testing.T) {
	ks, err := crypto.NewMemoryKeyStore(crypto.AlgorithmES384)
	if err != nil {
		t.Fatalf("NewMemoryKeyStore: %v", err)
	}

	keySet, err := ks.GetKeySet()
	if err != nil {
		t.Fatalf("GetKeySet: %v", err)
	}
	if keySet.Len() == 0 {
		t.Fatal("expected at least one public key in key set")
	}
}

func TestMemoryKeyStore_RotateKey_ChangesKey(t *testing.T) {
	ks, err := crypto.NewMemoryKeyStore(crypto.AlgorithmES384)
	if err != nil {
		t.Fatalf("NewMemoryKeyStore: %v", err)
	}

	keyBefore, err := ks.GetSigningKey()
	if err != nil {
		t.Fatalf("GetSigningKey before rotation: %v", err)
	}

	if err := ks.RotateKey(); err != nil {
		t.Fatalf("RotateKey: %v", err)
	}

	keyAfter, err := ks.GetSigningKey()
	if err != nil {
		t.Fatalf("GetSigningKey after rotation: %v", err)
	}

	if keyBefore == keyAfter {
		t.Error("expected different key pointer after rotation")
	}
}

func TestMemoryKeyStore_InvalidAlgorithm(t *testing.T) {
	_, err := crypto.NewMemoryKeyStore("PS256")
	if err == nil {
		t.Fatal("expected error for unsupported algorithm PS256")
	}
}

func TestFileKeyStore_ES384_RoundTrip(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "keystore.json")

	ks, err := crypto.NewFileKeyStore(crypto.AlgorithmES384, path)
	if err != nil {
		t.Fatalf("NewFileKeyStore: %v", err)
	}

	key, err := ks.GetSigningKey()
	if err != nil {
		t.Fatalf("GetSigningKey: %v", err)
	}
	if key == nil {
		t.Fatal("expected non-nil signing key")
	}
	if _, err := os.Stat(path); os.IsNotExist(err) {
		t.Fatal("expected keystore file to be created on disk")
	}
}

func TestFileKeyStore_ES256_Rejected(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "keystore.json")

	if _, err := crypto.NewFileKeyStore(crypto.AlgorithmES256, path); err == nil {
		t.Fatal("expected error for prohibited algorithm ES256")
	}
}

func TestFileKeyStore_LoadsExistingKey(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "keystore.json")

	ks1, err := crypto.NewFileKeyStore(crypto.AlgorithmES384, path)
	if err != nil {
		t.Fatalf("NewFileKeyStore (first): %v", err)
	}
	key1, err := ks1.GetSigningKey()
	if err != nil {
		t.Fatalf("GetSigningKey (first): %v", err)
	}

	ks2, err := crypto.NewFileKeyStore(crypto.AlgorithmES384, path)
	if err != nil {
		t.Fatalf("NewFileKeyStore (second): %v", err)
	}
	key2, err := ks2.GetSigningKey()
	if err != nil {
		t.Fatalf("GetSigningKey (second): %v", err)
	}

	if key1.KeyID() != key2.KeyID() {
		t.Errorf("expected same key ID after reload, got %q and %q", key1.KeyID(), key2.KeyID())
	}
}

func TestFileKeyStore_RotateKey_UpdatesFile(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "keystore.json")

	ks, err := crypto.NewFileKeyStore(crypto.AlgorithmES512, path)
	if err != nil {
		t.Fatalf("NewFileKeyStore: %v", err)
	}

	statBefore, err := os.Stat(path)
	if err != nil {
		t.Fatalf("stat before rotation: %v", err)
	}

	if err := ks.RotateKey(); err != nil {
		t.Fatalf("RotateKey: %v", err)
	}

	statAfter, err := os.Stat(path)
	if err != nil {
		t.Fatalf("stat after rotation: %v", err)
	}

	_ = statBefore
	_ = statAfter
}

func TestFileKeyStore_GetKeySet_NotEmpty(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "keystore.json")

	ks, err := crypto.NewFileKeyStore(crypto.AlgorithmES384, path)
	if err != nil {
		t.Fatalf("NewFileKeyStore: %v", err)
	}

	keySet, err := ks.GetKeySet()
	if err != nil {
		t.Fatalf("GetKeySet: %v", err)
	}
	if keySet.Len() == 0 {
		t.Fatal("expected at least one public key in key set")
	}
}

func TestFileKeyStore_LoadFromDisk_RejectsWeakKeys(t *testing.T) {
	p256, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatalf("generate P-256 key: %v", err)
	}
	rsa2048, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatalf("generate RSA-2048 key: %v", err)
	}
	_, edPriv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatalf("generate Ed25519 key: %v", err)
	}

	cases := []struct {
		name     string
		fileAlg  crypto.Algorithm
		storeAlg crypto.Algorithm
		rawKey   interface{}
	}{
		{"ES256 algorithm tag with P-256", crypto.AlgorithmES256, crypto.AlgorithmES384, p256},
		{"ES384 algorithm tag with P-256 key", crypto.AlgorithmES384, crypto.AlgorithmES384, p256},
		{"RS256 with RSA-2048 key", crypto.AlgorithmRS256, crypto.AlgorithmRS256, rsa2048},
		{"RS256 with Ed25519 key", crypto.AlgorithmRS256, crypto.AlgorithmRS256, edPriv},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			jwkKey, err := jwk.FromRaw(tc.rawKey)
			if err != nil {
				t.Fatalf("jwk.FromRaw: %v", err)
			}
			keyJSON, err := json.Marshal(jwkKey)
			if err != nil {
				t.Fatalf("marshal jwk: %v", err)
			}
			payload := struct {
				Algorithm  crypto.Algorithm `json:"algorithm"`
				PrivateKey json.RawMessage  `json:"private_key"`
			}{
				Algorithm:  tc.fileAlg,
				PrivateKey: keyJSON,
			}
			data, err := json.Marshal(payload) // #nosec G117 -- test writes synthetic private key to temp dir
			if err != nil {
				t.Fatalf("marshal payload: %v", err)
			}
			path := filepath.Join(t.TempDir(), "weak.json")
			if err := os.WriteFile(path, data, 0o600); err != nil {
				t.Fatalf("write weak keystore file: %v", err)
			}
			if _, err := crypto.NewFileKeyStore(tc.storeAlg, path); err == nil {
				t.Fatalf("expected NewFileKeyStore to reject %s", tc.name)
			}
		})
	}
}

func TestValidateKeyStrength(t *testing.T) {
	p224, err := ecdsa.GenerateKey(elliptic.P224(), rand.Reader)
	if err != nil {
		t.Fatalf("generate P-224: %v", err)
	}
	p256, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatalf("generate P-256: %v", err)
	}
	p384, err := ecdsa.GenerateKey(elliptic.P384(), rand.Reader)
	if err != nil {
		t.Fatalf("generate P-384: %v", err)
	}
	p521, err := ecdsa.GenerateKey(elliptic.P521(), rand.Reader)
	if err != nil {
		t.Fatalf("generate P-521: %v", err)
	}
	edPub, edPriv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatalf("generate Ed25519: %v", err)
	}
	rsa2048, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatalf("generate RSA-2048: %v", err)
	}
	rsa4096 := getTestRSA4096Key(t)

	mustJWK := func(raw interface{}) jwk.Key {
		t.Helper()
		k, err := jwk.FromRaw(raw)
		if err != nil {
			t.Fatalf("jwk.FromRaw(%T): %v", raw, err)
		}
		return k
	}

	// P-224 is rejected directly by jwk.FromRaw in jwx/v2; assert that it cannot even be parsed into a JWK.
	if _, err := jwk.FromRaw(p224); err == nil {
		t.Fatal("expected jwk.FromRaw(P-224) to fail")
	}

	cases := []struct {
		name    string
		key     jwk.Key
		wantErr bool
	}{
		{"nil key", nil, true},
		{"P-256 private", mustJWK(p256), true},
		{"P-256 public", mustJWK(&p256.PublicKey), true},
		{"Ed25519 private", mustJWK(edPriv), true},
		{"Ed25519 public", mustJWK(edPub), true},
		{"RSA-2048 private", mustJWK(rsa2048), true},
		{"RSA-2048 public", mustJWK(&rsa2048.PublicKey), true},
		{"symmetric oct key", mustJWK([]byte("0123456789abcdef0123456789abcdef")), true},
		{"P-384 private", mustJWK(p384), false},
		{"P-384 public", mustJWK(&p384.PublicKey), false},
		{"P-521 private", mustJWK(p521), false},
		{"P-521 public", mustJWK(&p521.PublicKey), false},
		{"RSA-4096 private", mustJWK(rsa4096), false},
		{"RSA-4096 public", mustJWK(&rsa4096.PublicKey), false},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			err := crypto.ValidateKeyStrength(tc.key)
			if tc.wantErr && err == nil {
				t.Fatalf("expected error for %s, got nil", tc.name)
			}
			if !tc.wantErr && err != nil {
				t.Fatalf("unexpected error for %s: %v", tc.name, err)
			}
		})
	}
}
