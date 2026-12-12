# Package Publishing Status

**Date**: 2026-02-07
**Status**: ✅ All packages configured for publishing

## Summary

All 31 published artifacts in the penguin-libs monorepo are configured for automated publishing via GitHub Actions.

## Package Publishing Configuration

| # | Package | Registry | Package Name | Tag Trigger | Workflow Job | Status |
|---|---------|----------|--------------|-------------|--------------|--------|
| 1 | react-libs | npm (public) | @penguintechinc/react-libs | `react-libs-v*` | `publish-react-libs` | ✅ Configured |
| 2 | react-aaa | npm (public) | @penguintechinc/react-aaa | `react-aaa-v*` | `publish-react-aaa` | ✅ Configured |
| 3 | react-testutils | npm (public) | @penguintechinc/react-testutils | `react-testutils-v*` | `publish-react-testutils` | ✅ Configured |
| 4 | react-form-builder | npm (public) | @penguintechinc/react-form-builder | `react-form-builder-v*` | `publish-react-form-builder` | 🔜 Pending first publish |
| 5 | react-login | npm (public) | @penguintechinc/react-login | `react-login-v*` | `publish-react-login` | 🔜 Pending first publish |
| 6 | react-sidebar | npm (public) | @penguintechinc/react-sidebar | `react-sidebar-v*` | `publish-react-sidebar` | 🔜 Pending first publish |
| 7 | react-console-version | npm (public) | @penguintechinc/react-console-version | `react-console-version-v*` | `publish-react-console-version` | 🔜 Pending first publish |
| 8 | react-hooks | npm (public) | @penguintechinc/react-hooks | `react-hooks-v*` | `publish-react-hooks` | 🔜 Pending first publish |
| 9 | python-libs | PyPI | penguin-libs | `penguin-libs-v*` | `publish-python-libs` | ✅ Configured |
| 10 | python-licensing | PyPI | penguin-licensing | `penguin-licensing-v*` | `publish-python-licensing` | ✅ Configured |
| 11 | python-secrets | PyPI | penguin-sal | `penguin-secrets-v*` | `publish-python-secrets` | ✅ Configured |
| 12 | python-utils | PyPI | penguin-utils | `penguin-utils-v*` | `publish-python-utils` | ✅ Configured |
| 13 | python-aaa | PyPI | penguin-aaa | `penguin-aaa-v*` | `publish-python-aaa` | ✅ Configured |
| 14 | python-dal | PyPI | penguin-dal | `penguin-dal-v*` | `publish-python-dal` | ✅ Configured |
| 15 | python-email | PyPI | penguin-email | `penguin-email-v*` | `publish-python-email` | ✅ Configured |
| 16 | python-limiter | PyPI | penguin-limiter | `penguin-limiter-v*` | `publish-python-limiter` | ✅ Configured |
| 17 | python-crypto | PyPI | penguin-crypto | `penguin-crypto-v*` | `publish-python-crypto.yml` | 🔜 Pending first publish |
| 18 | python-security | PyPI | penguin-security | `penguin-security-v*` | `publish-python-security.yml` | 🔜 Pending first publish |
| 19 | python-rpc | PyPI | penguin-prpc | `penguin-prpc-v*` | `publish-python-rpc` | 🔜 Pending first publish |
| 21 | go-common | GitHub (go get) | github.com/.../go-common | `v*` | `validate-go-common` | ✅ Configured |
| 22 | go-h3 | GitHub (go get) | github.com/.../go-h3 | `v*` | `validate-go-common` | ✅ Configured |
| 23 | go-aaa | GitHub (go get) | github.com/.../go-aaa | `go-aaa-v*` | `validate-go-aaa` | ✅ Configured |
| 24 | go-rpc | GitHub (go get) | github.com/.../go-rpc | `go-rpc-v*` | `validate-go-rpc` | 🔜 Pending first publish |
| 25 | go-logging | GitHub (go get) | github.com/.../go-logging | `go-logging-v*` | `validate-go-split` | 🔜 Pending first publish |
| 26 | go-numa | GitHub (go get) | github.com/.../go-numa | `go-numa-v*` | `validate-go-split` | 🔜 Pending first publish |
| 27 | go-xdp | GitHub (go get) | github.com/.../go-xdp | `go-xdp-v*` | `validate-go-split` | 🔜 Pending first publish |
| 28 | go-dal | GitHub (go get) | github.com/.../go-dal | `go-dal-v*` | `validate-go-split` | 🔜 Pending first publish |
| 29 | flutter_libs | pub.dev | flutter_libs | `flutter-libs-v*` | `publish-flutter-libs` | ✅ Configured (dry-run) |
| 30 | rust-rpc (penguin-rpc) | crates.io | penguin-rpc | `rust-rpc-v*` | `publish-rust-rpc` | 🔜 Pending first publish (MPL-2.0) |
| 31 | rust-rpc (penguin-h3-tower) | crates.io | penguin-h3-tower | `rust-rpc-v*` | `publish-rust-rpc` | 🔜 Pending first publish (MPL-2.0) |
| 32 | rust-aaa | crates.io | penguin-aaa | `rust-aaa-v*` | `publish-rust-aaa` | ✅ Configured (MIT) |
| 33 | rust-dataplane-authorise | crates.io | rust-dataplane-authorise | `rust-dataplane-authorise-v*` | `publish-rust-authorise` | ✅ Configured (AGPL-3.0 custom preamble) |
| 34 | rust-dataplane-bundle-host | crates.io | rust-dataplane-bundle-host | `rust-dataplane-bundle-host-v*` | `publish-rust-bundle-host` | ✅ Configured (AGPL-3.0 custom preamble) |
| 35 | rust-connectors | crates.io | penguin-connector-{twitch,discord,slack,youtube,kick} | `rust-connectors-v*` | `publish-rust-connectors` | ✅ Configured (MPL-2.0) |
| 36 | rust-dal | crates.io | penguin-dal | `rust-dal-v*` | `publish-rust-dal` | ✅ Configured (MIT) |
| 37 | rust-licensing | crates.io | penguin-licensing | `rust-licensing-v*` | `publish-rust-licensing` | ✅ Configured (MIT) |
| 38 | rust-logging | crates.io | penguin-logging | `rust-logging-v*` | `publish-rust-logging` | ✅ Configured (MIT) |
| 39 | rust-spine | crates.io | penguin-spine | `penguin-spine-v*` | `publish-rust-spine` | ✅ Configured (MIT) |
| 40 | rust-dataplane-tools-sdk | crates.io | rust-dataplane-tools-sdk, rust-dataplane-tools-sdk-macros | `rust-dataplane-tools-sdk-v*` | `publish-rust-tools-sdk` | ✅ Configured (MIT) |

**Licensing:** every package in this table ships under **MIT** except:
- `rust-dataplane-bundle-host` (0.7.0) and `rust-dataplane-authorise` (0.1.0), which ship under **AGPL-3.0 custom preamble** (`license-file = "LICENSE"`).
- `rust-connectors` (0.1.0) and `rust-rpc` (0.1.0), which ship under **MPL-2.0**.
- `python-rpc` and `go-rpc`, which ship under **Apache-2.0**.

## Changes Made

### 1. Updated `.github/workflows/publish.yml`

**Added python-utils tag trigger:**
```yaml
on:
  push:
    tags:
      - 'python-utils-v*'  # NEW
```

**Added python-utils to workflow dispatch options:**
```yaml
workflow_dispatch:
  inputs:
    package:
      options:
        - python-utils  # NEW
```

**Added publish-python-utils job:**
- Job name: `publish-python-utils`
- Trigger: `python-utils-v*` tags or workflow dispatch
- Working directory: `packages/python-utils`
- Python version: 3.13
- Registry: PyPI
- Package name: `penguin-utils`
- Publishing method: OIDC trusted publishing

### 2. Updated `README.md`

**Updated package table** to show all 8 packages with accurate status:
- Removed "(Future)" and "coming soon" labels
- Added all Python packages with proper names
- Added Go and Flutter packages

**Added installation instructions** for all package types:
- Python packages from PyPI
- Go packages via `go get`
- Flutter packages via git dependency

**Updated publishing section** with comprehensive instructions:
- Tag format for all packages
- Manual publishing commands for each package type
- Batch publishing using `v*` tags

**Updated repository structure** to show all packages

### 3. Created `docs/PUBLISHING.md`

Comprehensive publishing guide covering:
- Package publishing matrix
- Automated and manual publishing methods
- Package-specific instructions for each language
- Troubleshooting common issues
- Release checklist
- Best practices

## Publishing Methods

### Individual Package Publishing

```bash
# Example: Publishing python-utils
cd packages/python-utils
# Update version in pyproject.toml
git add pyproject.toml
git commit -m "chore: Bump python-utils to v0.1.1"
git tag python-utils-v0.1.1
git push origin python-utils-v0.1.1
```

### Batch Publishing All Packages

```bash
# Update all package versions
git tag v1.2.0
git push origin v1.2.0
```

### Manual Workflow Trigger

GitHub UI: **Actions → Publish Packages → Run workflow → Select package**

## Registry Configuration

### PyPI (Python Packages)

- **Authentication**: OIDC trusted publishing
- **Permissions**: `id-token: write`
- **No secrets required**: GitHub Actions authenticates directly with PyPI
- **Publishing action**: `pypa/gh-action-pypi-publish@release/v1`

**Packages:**
- `penguin-libs` (python-libs)
- `penguin-licensing` (python-licensing)
- `penguin-sal` (python-secrets)
- `penguin-utils` (python-utils)
- `penguin-aaa` (python-aaa)
- `penguin-dal` (python-dal)
- `penguin-email` (python-email)
- `penguin-limiter` (python-limiter)
- `penguin-crypto` (python-crypto) ← **NEW**
- `penguin-security` (python-security) ← **NEW**
- `penguin-prpc` (python-rpc, Apache-2.0)

### npm (public registry)

- **Authentication**: `NPM_TOKEN` secret
- **Scope**: `@penguintechinc`
- **Registry**: `https://registry.npmjs.org`
- **Permissions**: `contents: read`, `id-token: write` (provenance)
- **Publish command**: `npm publish --provenance`
- **No GitHub Packages**: all `@penguintechinc` packages publish to public npm only

**Packages:**
- `@penguintechinc/react-libs`
- `@penguintechinc/react-aaa`
- `@penguintechinc/react-testutils`
- `@penguintechinc/react-form-builder`
- `@penguintechinc/react-login`
- `@penguintechinc/react-sidebar`
- `@penguintechinc/react-console-version`
- `@penguintechinc/react-hooks`

### GitHub (Go Modules)

- **No publishing required**: Consumed via `go get` directly from repository
- **Workflow validates**: Tests and builds to ensure quality
- **Version tags**: Use semantic versioning (v1.2.3)

**Packages:**
- `github.com/penguintechinc/penguin-libs/packages/go-common`
- `github.com/penguintechinc/penguin-libs/packages/go-h3`
- `github.com/penguintechinc/penguin-libs/packages/go-aaa`
- `github.com/penguintechinc/penguin-libs/packages/go-rpc` (Apache-2.0)
- `github.com/penguintechinc/penguin-libs/packages/go-logging` ← **NEW**
- `github.com/penguintechinc/penguin-libs/packages/go-numa` ← **NEW**
- `github.com/penguintechinc/penguin-libs/packages/go-xdp` ← **NEW**
- `github.com/penguintechinc/penguin-libs/packages/go-dal` ← **NEW**

### pub.dev (Flutter)

- **Status**: Dry-run only (not yet published)
- **Requires**: pub.dev credentials configuration
- **Workflow ready**: Remove `--dry-run` flag when credentials are added

**Packages:**
- `flutter_libs`

## Verification

To verify the changes:

```bash
# Check workflow configuration
cat .github/workflows/publish.yml | grep python-utils

# Test workflow syntax
gh workflow view publish.yml

# List all tags
git tag -l '*-v*'

# Trigger workflow manually
gh workflow run publish.yml -f package=python-utils
```

## Next Steps

### For python-utils

1. **First publish**:
   ```bash
   cd packages/python-utils
   git tag python-utils-v0.1.0
   git push origin python-utils-v0.1.0
   ```

2. **Verify on PyPI**: https://pypi.org/project/penguin-utils/

3. **Test installation**:
   ```bash
   pip install penguin-utils
   ```

### For flutter_libs (Future)

1. Configure pub.dev credentials in GitHub Secrets
2. Update workflow to use credentials
3. Remove `--dry-run` flag
4. Publish first version

## Monitoring

- **GitHub Actions**: https://github.com/penguintechinc/penguin-libs/actions
- **Workflow file**: `.github/workflows/publish.yml`
- **PyPI packages**: https://pypi.org/user/penguintechinc/
- **npm packages**: https://www.npmjs.com/org/penguintechinc

## Documentation

- **Publishing Guide**: [docs/PUBLISHING.md](./docs/PUBLISHING.md)
- **README**: [README.md](./README.md)
- **Workflow**: [.github/workflows/publish.yml](./.github/workflows/publish.yml)

## Sunset Packages

**penguin-http** (removed Aug 2026): Never published to PyPI. Deprecated for duplication and Flask-first design. Compatibility shim in `penguin-libs._compat` removed.

**penguin-pytest** (removed Aug 2026): Never published to PyPI; zero consumers. Shared semantic test fixtures now live per-repo.

---

**Status**: ✅ All packages ready for publishing
**Last Updated**: 2026-08-11
**Updated By**: Claude Code
