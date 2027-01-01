// Deprecated: Go libraries are being phased out; use penguin-aaa (packages/rust-aaa) instead.
module github.com/penguintechinc/penguin-libs/packages/go-aaa

go 1.26.0

toolchain go1.26.12

replace github.com/penguintechinc/penguin-libs/packages/go-common => ../go-common

require (
	connectrpc.com/connect v1.21.1
	github.com/coreos/go-oidc/v3 v3.22.0
	github.com/google/uuid v1.6.0
	github.com/lestrrat-go/jwx/v2 v2.1.7
	github.com/penguintechinc/penguin-libs/packages/go-common v0.0.0-00010101000000-000000000000
	github.com/spiffe/go-spiffe/v2 v2.11.0
	go.uber.org/zap v1.28.0
	golang.org/x/oauth2 v0.38.0
)

require (
	github.com/Microsoft/go-winio v0.6.4 // indirect
	github.com/decred/dcrd/dcrec/secp256k1/v4 v4.4.1 // indirect
	github.com/go-jose/go-jose/v4 v4.1.9 // indirect
	github.com/goccy/go-json v0.10.6 // indirect
	github.com/lestrrat-go/blackmagic v1.0.4 // indirect
	github.com/lestrrat-go/httpcc v1.0.1 // indirect
	github.com/lestrrat-go/httprc v1.0.6 // indirect
	github.com/lestrrat-go/iter v1.0.2 // indirect
	github.com/lestrrat-go/option v1.0.1 // indirect
	github.com/segmentio/asm v1.2.1 // indirect
	go.uber.org/multierr v1.11.0 // indirect
	golang.org/x/crypto v0.60.0 // indirect
	golang.org/x/net v0.64.0 // indirect
	golang.org/x/sys v0.51.0 // indirect
	golang.org/x/text v0.44.0 // indirect
	google.golang.org/genproto/googleapis/rpc v0.0.0-20260817212433-ac3dfec99bb1 // indirect
	google.golang.org/grpc v1.85.1 // indirect
	google.golang.org/protobuf v1.36.12 // indirect
)
