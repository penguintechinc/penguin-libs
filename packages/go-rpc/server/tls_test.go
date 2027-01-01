// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: Apache-2.0

package server

import (
	"crypto"
	"crypto/ecdh"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/rsa"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"math/big"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"
)

func assertPreferredCurves(t *testing.T, cfg *tls.Config) {
	t.Helper()
	if len(cfg.CurvePreferences) == 0 {
		t.Fatal("expected non-empty CurvePreferences")
	}
	if cfg.CurvePreferences[0] != tls.X25519MLKEM768 {
		t.Errorf("CurvePreferences[0] = %v, want tls.X25519MLKEM768", cfg.CurvePreferences[0])
	}
	for _, curve := range cfg.CurvePreferences {
		switch curve {
		case tls.X25519MLKEM768, tls.CurveP384, tls.CurveP521:
		default:
			t.Errorf("unexpected curve in CurvePreferences: %v", curve)
		}
	}
	if slices.Contains(cfg.CurvePreferences, tls.CurveP256) {
		t.Errorf("CurvePreferences must not contain CurveP256, got %v", cfg.CurvePreferences)
	}
}

// writeTempCertForKey generates a self-signed certificate for pub/priv and
// writes the certificate and PKCS#8 private key PEM files into a temp dir.
func writeTempCertForKey(t *testing.T, pub crypto.PublicKey, priv crypto.Signer) (certPath, keyPath string) {
	t.Helper()
	template := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{Organization: []string{"Penguin Tech Inc go-rpc test"}},
		NotBefore:             time.Now().Add(-time.Hour),
		NotAfter:              time.Now().Add(24 * time.Hour),
		KeyUsage:              x509.KeyUsageDigitalSignature | x509.KeyUsageCertSign,
		ExtKeyUsage:           []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		BasicConstraintsValid: true,
		IsCA:                  true,
		DNSNames:              []string{"localhost"},
	}
	der, err := x509.CreateCertificate(rand.Reader, template, template, pub, priv)
	if err != nil {
		t.Fatalf("creating certificate: %v", err)
	}
	keyBytes, err := x509.MarshalPKCS8PrivateKey(priv)
	if err != nil {
		t.Fatalf("marshaling private key: %v", err)
	}
	certPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
	keyPEM := pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: keyBytes})

	dir := t.TempDir()
	certPath = filepath.Join(dir, "cert.pem")
	keyPath = filepath.Join(dir, "key.pem")
	if err := os.WriteFile(certPath, certPEM, 0o600); err != nil {
		t.Fatalf("writing cert file: %v", err)
	}
	if err := os.WriteFile(keyPath, keyPEM, 0o600); err != nil {
		t.Fatalf("writing key file: %v", err)
	}
	return certPath, keyPath
}

// writeTempKeyPair generates a fresh self-signed keypair and writes it to
// PEM files in a temp dir, for exercising NewTLSConfig's disk-loading path.
func writeTempKeyPair(t *testing.T) (certPath, keyPath string) {
	t.Helper()
	cfg := mustSelfSignedTLSConfig(t)

	certPEM := pem.EncodeToMemory(&pem.Block{
		Type:  "CERTIFICATE",
		Bytes: cfg.Certificates[0].Certificate[0],
	})

	privKey, ok := cfg.Certificates[0].PrivateKey.(*ecdsa.PrivateKey)
	if !ok {
		t.Fatalf("expected *ecdsa.PrivateKey, got %T", cfg.Certificates[0].PrivateKey)
	}
	keyBytes, err := x509.MarshalECPrivateKey(privKey)
	if err != nil {
		t.Fatalf("marshaling private key: %v", err)
	}
	keyPEM := pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: keyBytes})

	dir := t.TempDir()
	certPath = filepath.Join(dir, "cert.pem")
	keyPath = filepath.Join(dir, "key.pem")
	if err := os.WriteFile(certPath, certPEM, 0o600); err != nil {
		t.Fatalf("writing cert file: %v", err)
	}
	if err := os.WriteFile(keyPath, keyPEM, 0o600); err != nil {
		t.Fatalf("writing key file: %v", err)
	}
	return certPath, keyPath
}

func TestNewTLSConfig_ValidKeyPair(t *testing.T) {
	certPath, keyPath := writeTempKeyPair(t)

	cfg, err := NewTLSConfig(certPath, keyPath)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if cfg.MinVersion != tls.VersionTLS13 {
		t.Errorf("MinVersion = %d, want tls.VersionTLS13", cfg.MinVersion)
	}
	if len(cfg.Certificates) != 1 {
		t.Fatalf("expected 1 certificate, got %d", len(cfg.Certificates))
	}
	assertPreferredCurves(t, cfg)
}

func TestNewTLSConfig_KeyPolicy(t *testing.T) {
	p384Key, err := ecdsa.GenerateKey(elliptic.P384(), rand.Reader)
	if err != nil {
		t.Fatalf("generating P-384 key: %v", err)
	}
	p521Key, err := ecdsa.GenerateKey(elliptic.P521(), rand.Reader)
	if err != nil {
		t.Fatalf("generating P-521 key: %v", err)
	}
	rsa4096Key, err := rsa.GenerateKey(rand.Reader, 4096)
	if err != nil {
		t.Fatalf("generating RSA-4096 key: %v", err)
	}
	p256Key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatalf("generating P-256 key: %v", err)
	}
	p224Key, err := ecdsa.GenerateKey(elliptic.P224(), rand.Reader)
	if err != nil {
		t.Fatalf("generating P-224 key: %v", err)
	}
	edPub, edPriv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatalf("generating Ed25519 key: %v", err)
	}
	rsa2048Key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatalf("generating RSA-2048 key: %v", err)
	}

	tests := []struct {
		name    string
		pub     crypto.PublicKey
		priv    crypto.Signer
		wantErr bool
	}{
		{name: "accept P-384", pub: &p384Key.PublicKey, priv: p384Key, wantErr: false},
		{name: "accept P-521", pub: &p521Key.PublicKey, priv: p521Key, wantErr: false},
		{name: "accept RSA-4096", pub: &rsa4096Key.PublicKey, priv: rsa4096Key, wantErr: false},
		{name: "reject P-256", pub: &p256Key.PublicKey, priv: p256Key, wantErr: true},
		{name: "reject P-224", pub: &p224Key.PublicKey, priv: p224Key, wantErr: true},
		{name: "reject Ed25519", pub: edPub, priv: edPriv, wantErr: true},
		{name: "reject RSA-2048", pub: &rsa2048Key.PublicKey, priv: rsa2048Key, wantErr: true},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			certPath, keyPath := writeTempCertForKey(t, tc.pub, tc.priv)
			cfg, err := NewTLSConfig(certPath, keyPath)
			if tc.wantErr {
				if err == nil {
					t.Fatalf("expected error for %s, got nil", tc.name)
				}
				return
			}
			if err != nil {
				t.Fatalf("unexpected error for %s: %v", tc.name, err)
			}
			if cfg.MinVersion != tls.VersionTLS13 {
				t.Errorf("MinVersion = %d, want tls.VersionTLS13", cfg.MinVersion)
			}
			assertPreferredCurves(t, cfg)
		})
	}
}

func TestValidateLeafKey_EdgeCases(t *testing.T) {
	if err := validateLeafKey(tls.Certificate{}); err == nil {
		t.Error("expected error for empty certificate chain, got nil")
	}

	if err := validateLeafKey(tls.Certificate{Certificate: [][]byte{[]byte("invalid-der")}}); err == nil {
		t.Error("expected error for invalid certificate DER, got nil")
	}

	selfSigned := mustSelfSignedTLSConfig(t)
	if err := validateLeafKey(tls.Certificate{Certificate: selfSigned.Certificates[0].Certificate}); err != nil {
		t.Errorf("unexpected error parsing valid DER leaf when cert.Leaf is nil: %v", err)
	}

	ecdhKey, err := ecdh.X25519().GenerateKey(rand.Reader)
	if err != nil {
		t.Fatalf("generating X25519 key: %v", err)
	}
	if err := validateLeafKey(tls.Certificate{Leaf: &x509.Certificate{PublicKey: ecdhKey.PublicKey()}}); err == nil {
		t.Error("expected error for unsupported X25519 leaf key type, got nil")
	}
}

func TestEnvOrDefault_Set(t *testing.T) {
	t.Setenv("TEST_VAR", "test_value")

	result := envOrDefault("TEST_VAR", "default_value")

	if result != "test_value" {
		t.Errorf("expected test_value, got %s", result)
	}
}

func TestEnvOrDefault_Unset(t *testing.T) {
	// Don't set the var
	result := envOrDefault("UNSET_TEST_VAR", "default_value")

	if result != "default_value" {
		t.Errorf("expected default_value, got %s", result)
	}
}

func TestNewTLSConfig_InvalidPaths(t *testing.T) {
	_, err := NewTLSConfig("/nonexistent/cert.pem", "/nonexistent/key.pem")

	if err == nil {
		t.Error("expected error for invalid paths, got nil")
	}
}

func TestSelfSignedTLSConfig(t *testing.T) {
	cfg, err := SelfSignedTLSConfig()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if cfg == nil {
		t.Fatal("expected non-nil tls.Config")
	}
	if cfg.MinVersion != tls.VersionTLS13 {
		t.Errorf("expected MinVersion TLS13, got %d", cfg.MinVersion)
	}
	if len(cfg.Certificates) != 1 {
		t.Fatalf("expected exactly 1 certificate, got %d", len(cfg.Certificates))
	}
	privKey, ok := cfg.Certificates[0].PrivateKey.(*ecdsa.PrivateKey)
	if !ok {
		t.Fatalf("expected *ecdsa.PrivateKey, got %T", cfg.Certificates[0].PrivateKey)
	}
	if privKey.Curve != elliptic.P384() {
		t.Errorf("private key curve = %s, want P-384", privKey.Curve.Params().Name)
	}
	assertPreferredCurves(t, cfg)

	cert, err := x509.ParseCertificate(cfg.Certificates[0].Certificate[0])
	if err != nil {
		t.Fatalf("parsing generated certificate: %v", err)
	}
	if cert.NotAfter.Before(time.Now()) {
		t.Error("certificate already expired")
	}

	foundLocalhost := false
	for _, name := range cert.DNSNames {
		if name == "localhost" {
			foundLocalhost = true
		}
	}
	if !foundLocalhost {
		t.Errorf("expected DNSNames to include localhost, got %v", cert.DNSNames)
	}

	foundLoopback := false
	for _, ip := range cert.IPAddresses {
		if ip.String() == "127.0.0.1" {
			foundLoopback = true
		}
	}
	if !foundLoopback {
		t.Errorf("expected IPAddresses to include 127.0.0.1, got %v", cert.IPAddresses)
	}
}

func TestSelfSignedTLSConfig_UniquePerCall(t *testing.T) {
	cfg1, err := SelfSignedTLSConfig()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	cfg2, err := SelfSignedTLSConfig()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	cert1, err := x509.ParseCertificate(cfg1.Certificates[0].Certificate[0])
	if err != nil {
		t.Fatalf("parsing cert1: %v", err)
	}
	cert2, err := x509.ParseCertificate(cfg2.Certificates[0].Certificate[0])
	if err != nil {
		t.Fatalf("parsing cert2: %v", err)
	}
	if cert1.SerialNumber.Cmp(cert2.SerialNumber) == 0 {
		t.Error("expected distinct serial numbers across calls")
	}
}
