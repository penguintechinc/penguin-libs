// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: Apache-2.0

package server

import (
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/rsa"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"fmt"
	"math/big"
	"net"
	"os"
	"slices"
	"time"
)

const minRSAKeyBits = 4096

// preferredCurves prioritizes hybrid post-quantum key exchange followed by
// classical curves with at least 384-bit strength.
var preferredCurves = []tls.CurveID{
	tls.X25519MLKEM768,
	tls.CurveP384,
	tls.CurveP521,
}

// validateLeafKey enforces the PQC/ECC baseline on a leaf certificate's public
// key: ECDSA P-384/P-521 or RSA >= 4096 bits. All other key types (including
// P-256, P-224, and Ed25519) are rejected fail-closed.
func validateLeafKey(cert tls.Certificate) error {
	leaf := cert.Leaf
	if leaf == nil {
		if len(cert.Certificate) == 0 {
			return fmt.Errorf("TLS certificate has empty chain")
		}
		var err error
		leaf, err = x509.ParseCertificate(cert.Certificate[0])
		if err != nil {
			return fmt.Errorf("parsing TLS leaf certificate: %w", err)
		}
	}

	switch pub := leaf.PublicKey.(type) {
	case *ecdsa.PublicKey:
		if pub.Curve != elliptic.P384() && pub.Curve != elliptic.P521() {
			return fmt.Errorf("unsupported ECDSA curve %s: only P-384 and P-521 are allowed", pub.Curve.Params().Name)
		}
		return nil
	case *rsa.PublicKey:
		if pub.N.BitLen() < minRSAKeyBits {
			return fmt.Errorf("RSA key size %d bits is below minimum %d bits", pub.N.BitLen(), minRSAKeyBits)
		}
		return nil
	case ed25519.PublicKey:
		return fmt.Errorf("ed25519 keys are prohibited: use ECDSA P-384/P-521 or RSA-%d+", minRSAKeyBits)
	default:
		return fmt.Errorf("unsupported TLS leaf public key type %T", pub)
	}
}

// NewTLSConfig loads a TLS 1.3 configuration from a certificate/key pair on
// disk, for use as Config.TLSConfig in production deployments.
func NewTLSConfig(certPath, keyPath string) (*tls.Config, error) {
	cert, err := tls.LoadX509KeyPair(certPath, keyPath)
	if err != nil {
		return nil, fmt.Errorf("loading TLS keypair: %w", err)
	}
	if err := validateLeafKey(cert); err != nil {
		return nil, fmt.Errorf("validating TLS leaf key: %w", err)
	}
	return &tls.Config{
		Certificates:     []tls.Certificate{cert},
		MinVersion:       tls.VersionTLS13,
		CurvePreferences: slices.Clone(preferredCurves),
		NextProtos:       []string{"h3", "h2", "http/1.1"},
	}, nil
}

// SelfSignedTLSConfig generates an ephemeral, in-memory self-signed TLS 1.3
// certificate valid for "localhost" and the IPv4/IPv6 loopback addresses.
// It exists for tests and examples only — never use it in production.
func SelfSignedTLSConfig() (*tls.Config, error) {
	priv, err := ecdsa.GenerateKey(elliptic.P384(), rand.Reader)
	if err != nil {
		return nil, fmt.Errorf("generating key: %w", err)
	}

	serialLimit := new(big.Int).Lsh(big.NewInt(1), 128)
	serial, err := rand.Int(rand.Reader, serialLimit)
	if err != nil {
		return nil, fmt.Errorf("generating serial number: %w", err)
	}

	template := &x509.Certificate{
		SerialNumber:          serial,
		Subject:               pkix.Name{Organization: []string{"Penguin Tech Inc go-rpc test"}},
		NotBefore:             time.Now().Add(-time.Hour),
		NotAfter:              time.Now().Add(24 * time.Hour),
		KeyUsage:              x509.KeyUsageDigitalSignature | x509.KeyUsageCertSign,
		ExtKeyUsage:           []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		BasicConstraintsValid: true,
		IsCA:                  true,
		DNSNames:              []string{"localhost"},
		IPAddresses:           []net.IP{net.ParseIP("127.0.0.1"), net.ParseIP("::1")},
	}

	der, err := x509.CreateCertificate(rand.Reader, template, template, &priv.PublicKey, priv)
	if err != nil {
		return nil, fmt.Errorf("creating self-signed certificate: %w", err)
	}

	return &tls.Config{
		Certificates:     []tls.Certificate{{Certificate: [][]byte{der}, PrivateKey: priv}},
		MinVersion:       tls.VersionTLS13,
		CurvePreferences: slices.Clone(preferredCurves),
		NextProtos:       []string{"h3", "h2", "http/1.1"},
	}, nil
}

// envOrDefault returns the environment variable value or a fallback.
func envOrDefault(key, fallback string) string {
	if v, ok := os.LookupEnv(key); ok && v != "" {
		return v
	}
	return fallback
}
