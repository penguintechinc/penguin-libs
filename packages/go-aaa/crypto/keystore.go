// Package crypto provides cryptographic key management for Penguin Tech authentication services.
//
// It offers in-memory and file-backed key stores implementing the KeyStore interface,
// suitable for signing and verifying JWTs.
//
// Deprecated: Go libraries are being phased out; use penguin-aaa (packages/rust-aaa) instead.
package crypto

import (
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/rsa"
	"encoding/json"
	"fmt"
	"os"
	"sync"

	"github.com/lestrrat-go/jwx/v2/jwa"
	"github.com/lestrrat-go/jwx/v2/jwk"
)

// KeyStore manages cryptographic keys used for signing and verifying tokens.
type KeyStore interface {
	// GetSigningKey returns the current private key used for signing tokens.
	GetSigningKey() (jwk.Key, error)
	// GetKeySet returns the public key set used for token verification.
	GetKeySet() (jwk.Set, error)
	// RotateKey generates a new signing key, retiring the previous one.
	RotateKey() error
}

// MinRSAKeyBits is the minimum permitted RSA modulus size in bits.
const MinRSAKeyBits = 4096

// Algorithm identifies the key generation algorithm for a key store.
type Algorithm string

const (
	// AlgorithmRS256 uses 4096-bit RSA keys with SHA-256.
	AlgorithmRS256 Algorithm = "RS256"
	// AlgorithmRS384 uses 4096-bit RSA keys with SHA-384.
	AlgorithmRS384 Algorithm = "RS384"
	// AlgorithmRS512 uses 4096-bit RSA keys with SHA-512.
	AlgorithmRS512 Algorithm = "RS512"
	// AlgorithmES256 uses P-256 elliptic curve keys with SHA-256.
	//
	// Deprecated: ES256 (P-256) is compromised and prohibited; use AlgorithmES384 or AlgorithmES512.
	AlgorithmES256 Algorithm = "ES256"
	// AlgorithmES384 uses P-384 elliptic curve keys with SHA-384.
	AlgorithmES384 Algorithm = "ES384"
	// AlgorithmES512 uses P-521 elliptic curve keys with SHA-512.
	AlgorithmES512 Algorithm = "ES512"
)

const minECKeyBits = 384

const errES256Prohibited = "algorithm ES256 (P-256) is prohibited: ECC curves at or below P-256 are compromised; use ES384 or ES512"

// MemoryKeyStore is a thread-safe, in-memory key store that generates and
// manages JWK keys without any persistent storage.
type MemoryKeyStore struct {
	mu         sync.RWMutex
	algorithm  Algorithm
	signingKey jwk.Key
	keySet     jwk.Set
}

// NewMemoryKeyStore creates a MemoryKeyStore using the given algorithm and
// generates an initial signing key.
func NewMemoryKeyStore(algorithm Algorithm) (*MemoryKeyStore, error) {
	ks := &MemoryKeyStore{algorithm: algorithm}
	if err := ks.RotateKey(); err != nil {
		return nil, fmt.Errorf("memory_keystore: failed to generate initial key: %w", err)
	}
	return ks, nil
}

// GetSigningKey returns the current private signing key.
func (ks *MemoryKeyStore) GetSigningKey() (jwk.Key, error) {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	if ks.signingKey == nil {
		return nil, fmt.Errorf("memory_keystore: no signing key available")
	}
	return ks.signingKey, nil
}

// GetKeySet returns a JWK set containing the current public key.
func (ks *MemoryKeyStore) GetKeySet() (jwk.Set, error) {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	if ks.keySet == nil {
		return nil, fmt.Errorf("memory_keystore: no key set available")
	}
	return ks.keySet, nil
}

// RotateKey generates a new signing key and replaces the current key set.
func (ks *MemoryKeyStore) RotateKey() error {
	privateKey, err := generateKey(ks.algorithm)
	if err != nil {
		return fmt.Errorf("memory_keystore: key generation failed: %w", err)
	}

	signingKey, err := jwk.FromRaw(privateKey)
	if err != nil {
		return fmt.Errorf("memory_keystore: failed to create jwk from private key: %w", err)
	}
	if err := setKeyAlgorithm(signingKey, ks.algorithm); err != nil {
		return err
	}

	publicKey, err := signingKey.PublicKey()
	if err != nil {
		return fmt.Errorf("memory_keystore: failed to derive public key: %w", err)
	}

	keySet := jwk.NewSet()
	if err := keySet.AddKey(publicKey); err != nil {
		return fmt.Errorf("memory_keystore: failed to add public key to set: %w", err)
	}

	ks.mu.Lock()
	defer ks.mu.Unlock()
	ks.signingKey = signingKey
	ks.keySet = keySet
	return nil
}

// fileKeyStoreData is the JSON-serializable representation of a FileKeyStore's state.
type fileKeyStoreData struct {
	Algorithm  Algorithm       `json:"algorithm"`
	PrivateKey json.RawMessage `json:"private_key"`
}

// FileKeyStore is a thread-safe, disk-backed key store. It persists the current
// signing key to a JSON file, loading it on creation and writing after each rotation.
type FileKeyStore struct {
	mu        sync.RWMutex
	algorithm Algorithm
	filePath  string
	inner     *MemoryKeyStore
}

// NewFileKeyStore creates a FileKeyStore backed by filePath. If the file exists and
// contains a valid key, it is loaded; otherwise a new key is generated and saved.
func NewFileKeyStore(algorithm Algorithm, filePath string) (*FileKeyStore, error) {
	fks := &FileKeyStore{
		algorithm: algorithm,
		filePath:  filePath,
	}

	loaded, err := fks.loadFromDisk()
	if err != nil {
		return nil, fmt.Errorf("file_keystore: failed to load key from %q: %w", filePath, err)
	}
	if !loaded {
		inner, err := NewMemoryKeyStore(algorithm)
		if err != nil {
			return nil, err
		}
		fks.inner = inner
		if err := fks.saveToDisk(); err != nil {
			return nil, fmt.Errorf("file_keystore: failed to save initial key to %q: %w", filePath, err)
		}
	}

	return fks, nil
}

// GetSigningKey returns the current private signing key.
func (fks *FileKeyStore) GetSigningKey() (jwk.Key, error) {
	fks.mu.RLock()
	defer fks.mu.RUnlock()
	return fks.inner.GetSigningKey()
}

// GetKeySet returns a JWK set containing the current public key.
func (fks *FileKeyStore) GetKeySet() (jwk.Set, error) {
	fks.mu.RLock()
	defer fks.mu.RUnlock()
	return fks.inner.GetKeySet()
}

// RotateKey generates a new key, replacing the current key both in memory and on disk.
func (fks *FileKeyStore) RotateKey() error {
	fks.mu.Lock()
	defer fks.mu.Unlock()

	if err := fks.inner.RotateKey(); err != nil {
		return err
	}
	return fks.saveToDisk()
}

// loadFromDisk attempts to read and deserialize the key from the backing file.
// It returns (true, nil) if the key was successfully loaded, (false, nil) if the
// file does not exist, and (false, err) on any other error.
func (fks *FileKeyStore) loadFromDisk() (bool, error) {
	data, err := os.ReadFile(fks.filePath)
	if os.IsNotExist(err) {
		return false, nil
	}
	if err != nil {
		return false, fmt.Errorf("read file: %w", err)
	}

	var stored fileKeyStoreData
	if err := json.Unmarshal(data, &stored); err != nil {
		return false, fmt.Errorf("unmarshal key data: %w", err)
	}
	if stored.Algorithm == AlgorithmES256 {
		return false, fmt.Errorf("%s", errES256Prohibited)
	}

	keySet, err := jwk.ParseString(string(stored.PrivateKey))
	if err != nil {
		return false, fmt.Errorf("parse jwk: %w", err)
	}
	if keySet.Len() == 0 {
		return false, fmt.Errorf("key file contains no keys")
	}

	signingKey, ok := keySet.Key(0)
	if !ok {
		return false, fmt.Errorf("failed to retrieve key at index 0")
	}
	if err := ValidateKeyStrength(signingKey); err != nil {
		return false, fmt.Errorf("invalid signing key strength: %w", err)
	}

	publicKey, err := signingKey.PublicKey()
	if err != nil {
		return false, fmt.Errorf("derive public key: %w", err)
	}
	pubSet := jwk.NewSet()
	if err := pubSet.AddKey(publicKey); err != nil {
		return false, fmt.Errorf("add public key to set: %w", err)
	}

	inner := &MemoryKeyStore{
		algorithm:  stored.Algorithm,
		signingKey: signingKey,
		keySet:     pubSet,
	}
	fks.inner = inner
	return true, nil
}

// saveToDisk serializes the current private key to the backing file.
// Must be called with fks.mu held (write lock).
func (fks *FileKeyStore) saveToDisk() error {
	signingKey, err := fks.inner.GetSigningKey()
	if err != nil {
		return err
	}

	keyJSON, err := json.Marshal(signingKey)
	if err != nil {
		return fmt.Errorf("marshal signing key: %w", err)
	}

	stored := fileKeyStoreData{
		Algorithm:  fks.algorithm,
		PrivateKey: json.RawMessage(keyJSON),
	}
	data, err := json.MarshalIndent(stored, "", "  ") // #nosec G117 -- keystore legitimately serializes private key material
	if err != nil {
		return fmt.Errorf("marshal key data: %w", err)
	}

	return os.WriteFile(fks.filePath, data, 0o600)
}

// ValidateKeyStrength verifies that key meets minimum PQC-hardened classical
// strength requirements: EC curves >= 384 bits (P-384/P-521), RSA >= 4096 bits,
// and no Ed25519 or unknown key types.
func ValidateKeyStrength(key jwk.Key) error {
	if key == nil {
		return fmt.Errorf("keystore: key is nil")
	}

	var raw interface{}
	if err := key.Raw(&raw); err != nil {
		return fmt.Errorf("keystore: failed to extract raw key: %w", err)
	}

	switch k := raw.(type) {
	case *ecdsa.PrivateKey:
		if k == nil || k.Curve == nil {
			return fmt.Errorf("keystore: EC private key or curve is nil")
		}
		if bits := k.Curve.Params().BitSize; bits < minECKeyBits {
			return fmt.Errorf("keystore: EC curve bit size %d is below minimum %d; use P-384 or P-521", bits, minECKeyBits)
		}
		return nil
	case *ecdsa.PublicKey:
		if k == nil || k.Curve == nil {
			return fmt.Errorf("keystore: EC public key or curve is nil")
		}
		if bits := k.Curve.Params().BitSize; bits < minECKeyBits {
			return fmt.Errorf("keystore: EC curve bit size %d is below minimum %d; use P-384 or P-521", bits, minECKeyBits)
		}
		return nil
	case ed25519.PrivateKey, ed25519.PublicKey:
		return fmt.Errorf("keystore: Ed25519 keys are prohibited; use P-384, P-521, or RSA-%d", MinRSAKeyBits)
	case *rsa.PrivateKey:
		if k == nil || k.N == nil {
			return fmt.Errorf("keystore: RSA private key or modulus is nil")
		}
		if bits := k.N.BitLen(); bits < MinRSAKeyBits {
			return fmt.Errorf("keystore: RSA key size %d bits is below minimum %d bits", bits, MinRSAKeyBits)
		}
		return nil
	case *rsa.PublicKey:
		if k == nil || k.N == nil {
			return fmt.Errorf("keystore: RSA public key or modulus is nil")
		}
		if bits := k.N.BitLen(); bits < MinRSAKeyBits {
			return fmt.Errorf("keystore: RSA key size %d bits is below minimum %d bits", bits, MinRSAKeyBits)
		}
		return nil
	default:
		return fmt.Errorf("keystore: unsupported or prohibited key type %T", raw)
	}
}

// generateKey creates a new raw private key for the given algorithm.
func generateKey(algorithm Algorithm) (interface{}, error) {
	switch algorithm {
	case AlgorithmRS256, AlgorithmRS384, AlgorithmRS512:
		return rsa.GenerateKey(rand.Reader, MinRSAKeyBits)
	case AlgorithmES384:
		return ecdsa.GenerateKey(elliptic.P384(), rand.Reader)
	case AlgorithmES512:
		return ecdsa.GenerateKey(elliptic.P521(), rand.Reader)
	case AlgorithmES256:
		return nil, fmt.Errorf("%s", errES256Prohibited)
	default:
		return nil, fmt.Errorf("unsupported algorithm %q", algorithm)
	}
}

// setKeyAlgorithm assigns the JWA algorithm identifier to a JWK key.
func setKeyAlgorithm(key jwk.Key, algorithm Algorithm) error {
	switch algorithm {
	case AlgorithmRS256:
		return key.Set(jwk.AlgorithmKey, jwa.RS256)
	case AlgorithmRS384:
		return key.Set(jwk.AlgorithmKey, jwa.RS384)
	case AlgorithmRS512:
		return key.Set(jwk.AlgorithmKey, jwa.RS512)
	case AlgorithmES384:
		return key.Set(jwk.AlgorithmKey, jwa.ES384)
	case AlgorithmES512:
		return key.Set(jwk.AlgorithmKey, jwa.ES512)
	case AlgorithmES256:
		return fmt.Errorf("%s", errES256Prohibited)
	default:
		return fmt.Errorf("unsupported algorithm %q", algorithm)
	}
}
