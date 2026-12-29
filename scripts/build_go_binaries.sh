#!/bin/bash
# Build CVE-patched Go binaries for the holmes Docker image.
#
# All binaries built by this script are built with Go 1.26.12 to fix the stdlib
# batch CVE-2026-33818/56853/56858/56859/56860/56862 plus CVE-2026-39821/46600
# (all High, fixed in Go 1.26.6), plus the Go 1.26.9 stdlib batch, plus
# CVE-2026-97033..97043 (97040 Critical, fixed in Go 1.26.11), plus
# CVE-2026-97044/97047/97048 (High, fixed in Go 1.26.12).
#
# Two x/* replaces are applied to every binary that pulls them in, because the
# same advisories hit all of them:
#   golang.org/x/net    -> v0.64.0  CVE-2026-97044/97047 (fixed 0.64.0);
#                                   earlier: CVE-2026-33814 (fixed 0.53.0) plus
#                                   CVE-2026-25681/27136/39821 (High) and
#                                   CVE-2026-25680/42502/42506 (Medium, >60d),
#                                   all fixed in 0.55.0; 0.56.0 adds the
#                                   CVE-2026-46600 fix. 0.59.0 is not
#                                   CVE-driven: grpc v1.83.2 requires x/net
#                                   >= 0.58.0, so the pin must stay at or
#                                   above that.
#   golang.org/x/crypto -> v0.60.0  required by x/net v0.64.0; earlier:
#                                   CVE-2026-39828/39829/39830/39831/39832/39835/
#                                   42508/46595/46597 (High) and CVE-2026-39827/
#                                   39833/39834/46598 (Medium, >60d), all fixed
#                                   in 0.52.0; 0.55.0 adds the CVE-2026-56854
#                                   fix; 0.56.0 adds the SSH mux deadlock fixes
#                                   CVE-2026-56855/78662 (GO-2026-6355/6354, High).
# Bumping x/net to >= 0.57.0 also drags x/sys to 0.47.0 and x/text to 0.40.0
# through MVS, which clears CVE-2026-39824 (x/sys) and CVE-2026-56852 (x/text).
#
# ArgoCD: rebuilt from v3.3.11 source with go-git replaced to v5.19.2 and
#   go-billy replaced to v5.9.0. ArgoCD pins go-git v5.14.0 upstream
#   ("DO NOT BUMP UNTIL go-git/go-git#1551 is fixed" — an SSH-push regression
#   that holmes never hits, since argocd is used as a read-only API client).
#   go-git v5.14.0 is vulnerable to CVE-2026-41506 (fixed 5.18.0),
#   CVE-2026-45022 (fixed 5.19.0), CVE-2026-45570/45571 (fixed 5.19.1),
#   CVE-2026-71556 (High) / CVE-2026-71557 (Medium) (both fixed 5.19.2);
#   go-billy v5.6.2 is vulnerable to CVE-2026-44973 (fixed 5.9.0).
#   v3.3.11 already ships otel/sdk 1.43.0 so the old otel replace was dropped.
#   Also replaced: grpc -> v1.83.2 (GHSA-hrxh-6v49-42gf, plus CVE-2026-84304
#   HTTP/2 DATA-frame heap exhaustion fixed 1.83.1 and CVE-2026-84445 xDS
#   server panic fixed 1.83.2), oras-go -> v2.6.2 (CVE-2026-50151/50163),
#   mongo-driver -> v1.17.7 (CVE-2026-2303, Medium, >60d), klauspost/compress
#   -> v1.20.2 (CVE-2026-116591, High; v1.18.7 fixed CVE-2026-63209, High:
#   integer overflow in dictionary processing).
#   go-jose/v4 -> v4.1.6 (CVE-2026-116587; v3.3.15 ships v4.1.4).
#   go-openapi/swag/yamlutils -> v0.27.1 (CVE-2026-85280, High; v3.3.15 ships
#   v0.25.1. Helm and kubectl already ship v0.27.1).
#   grpc-gateway/v2 -> v2.29.0 (CVE-2026-37236, Critical; v3.3.15 ships
#   v2.27.2, an indirect dep of the otel exporter).
#   Revert to plain upstream binary when ArgoCD ships go-git >= 5.19.2 and
#   go-billy >= 5.9.0 (blocked on go-git/go-git#1551 upstream).
#
# Helm: built from v3.22.0 with grpc replaced to v1.83.2 (GHSA-hrxh-6v49-42gf,
#   CVE-2026-84304/84445; v3.22.0 lists v1.82.1 as an indirect dep, but grpc is
#   no longer compiled into the helm binary at all since containerd went away,
#   so this replace is only a floor) and oras-go replaced to v2.6.2
#   (CVE-2026-50151/50163; v3.22.0 already ships v2.6.2, the replace is kept as
#   a floor). v3.22.0 dropped the github.com/containerd/containerd dependency
#   entirely, so the old containerd -> v1.7.33 replace (CVE-2026-53488/47262)
#   is gone; that also removes the containerd v1 false positives
#   GO-2026-5064/5338 (CVE-2026-53492/50195, CRI checkpoint code Helm never
#   linked) that scanners flagged as Critical.
#   Revert to upstream binary when Helm releases a version built with
#   Go >= 1.26.6, grpc >= 1.83.2, x/crypto >= 0.56.0 and oras-go >= 2.6.2.
#
# kubectl: rebuilt from source with x/net v0.64.0 / x/text v0.44.0 and Go
#   1.26.12. The latest release (v1.37.1) ships Go 1.26.8 / x/net v0.57.0 /
#   x/text v0.40.0. Revert to the official binary once a release has them.
#   golang.org/x/text -> v0.44.0 on every binary (High, fixed 0.41.0;
#   x/net v0.64.0 requires 0.44.0).
#   k8s.io/apimachinery is taken from its published module (v0.37.1 for
#   v1.37.1, the same source as the in-tree staging copy) so the binary
#   records a real version instead of v0.0.0, which version-based tooling
#   reads as older than every release (GHSA-74fp-r6jw-h4mp).
#
# Known findings left in the image (no upstream fix exists):
#   GO-2026-5932  (x/crypto/openpgp) — the package is unmaintained by design.
#   Not reachable from any code path holmes uses; x/crypto has no release that
#   clears it because upstream will not fix openpgp.
#
# Prerequisites: Go 1.21+ installed locally (GOTOOLCHAIN auto-downloads the
#   pinned build toolchain below)
# Usage: ./scripts/build_go_binaries.sh

set -euo pipefail

# Pin the build toolchain: Go >= 1.26.6 fixes the stdlib batch
# CVE-2026-33818/56853/56858/56859/56860/56862 plus CVE-2026-39821/46600, on
# top of the earlier fixes in 1.26.3/1.26.5. Go auto-downloads it if the
# locally installed go is older (requires local go >= 1.21).
# Go 1.26.9: stdlib CVE fixes over 1.26.6/1.26.7.
# Go 1.26.11: CVE-2026-97033..97043 (97040 Critical).
# Go 1.26.12: CVE-2026-97044/97047/97048 (High).
export GOTOOLCHAIN=go1.26.12

MIN_GO_VERSION="1.26.12"
# Minimum *local* Go that can bootstrap the GOTOOLCHAIN auto-download above
# (the GOTOOLCHAIN mechanism landed in Go 1.21). Intentionally lower than
# MIN_GO_VERSION: the pinned build toolchain is fetched automatically, so the
# locally installed go only needs to be new enough to honor GOTOOLCHAIN.
MIN_BOOTSTRAP_GO_VERSION="1.21"
# Check for the go binary first: under `set -e` the command substitution below
# would otherwise abort the script before the empty-string check could run.
if ! command -v go >/dev/null 2>&1; then
  echo "Go is not installed or not on PATH. Go ${MIN_BOOTSTRAP_GO_VERSION}+ is required (GOTOOLCHAIN downloads ${GOTOOLCHAIN#go})." >&2
  exit 1
fi
CURRENT_GO_VERSION="$(go env GOVERSION 2>/dev/null | sed 's/^go//')"
if [ -z "$CURRENT_GO_VERSION" ]; then
  echo "Unable to determine Go version from 'go env GOVERSION'." >&2
  exit 1
fi
# Portable version comparison (avoids GNU-only `sort -V`): sort min+current
# numerically by dotted component; if the smallest isn't MIN_GO_VERSION, current
# is older. Works on both GNU and BSD/macOS sort.
if [ "$(printf '%s\n%s\n' "$MIN_GO_VERSION" "$CURRENT_GO_VERSION" | sort -t. -k1,1n -k2,2n -k3,3n | head -n1)" != "$MIN_GO_VERSION" ]; then
  echo "Go ${MIN_GO_VERSION}+ is required (found ${CURRENT_GO_VERSION}). GOTOOLCHAIN switch failed?" >&2
  exit 1
fi
echo "Building with Go ${CURRENT_GO_VERSION}"

assert_module_version() {
  local module="$1"
  local expected="$2"
  local actual
  # Resolve via the replace directive if one is present, otherwise the require version.
  actual="$(go list -m -f '{{if .Replace}}{{.Replace.Version}}{{else}}{{.Version}}{{end}}' "$module" 2>/dev/null)"
  if [ "$actual" != "$expected" ]; then
    echo "ERROR: Expected $module=$expected, got ${actual:-<missing>}" >&2
    exit 1
  fi
}

# golang.org/x/net and golang.org/x/crypto carry the same advisories in every
# binary we ship, so every tool gets the same two replaces. Run from the module
# root of the tool being built.
apply_x_replaces() {
  echo "==> Pinning x/net to $X_NET_PATCHED_VERSION (CVE-2026-33814/25681/27136/39821; >= 0.58.0 required by grpc $GRPC_PATCHED_VERSION) and x/crypto to $X_CRYPTO_PATCHED_VERSION (CVE-2026-39828/39829/39830/39831/39832/39835/42508/46595/46597/56855/78662)..."
  go mod edit -replace="golang.org/x/net=golang.org/x/net@$X_NET_PATCHED_VERSION"
  go mod edit -replace="golang.org/x/crypto=golang.org/x/crypto@$X_CRYPTO_PATCHED_VERSION"
  go mod edit -replace="golang.org/x/text=golang.org/x/text@$X_TEXT_PATCHED_VERSION"
}

assert_x_replaces() {
  assert_module_version "golang.org/x/net" "$X_NET_PATCHED_VERSION"
  assert_module_version "golang.org/x/crypto" "$X_CRYPTO_PATCHED_VERSION"
  assert_module_version "golang.org/x/text" "$X_TEXT_PATCHED_VERSION"
}

ARGOCD_VERSION=v3.3.15
ARGOCD_VERSION_NO_V="${ARGOCD_VERSION#v}"
GO_GIT_PATCHED_VERSION=v5.19.2
GO_BILLY_PATCHED_VERSION=v5.9.0
HELM_VERSION=v3.22.0
GRPC_PATCHED_VERSION=v1.83.2
SLACK_GO_PATCHED_VERSION=v0.23.1
X_NET_PATCHED_VERSION=v0.64.0
X_TEXT_PATCHED_VERSION=v0.44.0
KUBECTL_VERSION=v1.37.1
# Published module of the staging copy: v1.X.Y is released as v0.X.Y.
APIMACHINERY_VERSION="v0.${KUBECTL_VERSION#v1.}"
X_CRYPTO_PATCHED_VERSION=v0.60.0
ORAS_GO_PATCHED_VERSION=v2.6.2
MONGO_DRIVER_PATCHED_VERSION=v1.17.7
KLAUSPOST_COMPRESS_PATCHED_VERSION=v1.20.2
SWAG_YAMLUTILS_PATCHED_VERSION=v0.27.1
GO_JOSE_PATCHED_VERSION=v4.1.6
GRPC_GATEWAY_V2_PATCHED_VERSION=v2.29.0
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
OUTDIR="$REPO_ROOT/bin/go-cve-rebuild"
TMPDIR=$(mktemp -d)

trap "rm -rf $TMPDIR" EXIT

echo "Output directory: $OUTDIR"
mkdir -p "$OUTDIR"/{amd64,arm64}

echo "==> Cloning ArgoCD $ARGOCD_VERSION..."
git clone --depth 1 --branch "$ARGOCD_VERSION" https://github.com/argoproj/argo-cd.git "$TMPDIR/argo-cd"

echo "==> Pinning go-git to $GO_GIT_PATCHED_VERSION (CVE-2026-41506/45022/45570/45571) and go-billy to $GO_BILLY_PATCHED_VERSION (CVE-2026-44973)..."
cd "$TMPDIR/argo-cd"
go mod edit -replace="github.com/go-git/go-git/v5=github.com/go-git/go-git/v5@$GO_GIT_PATCHED_VERSION"
go mod edit -replace="github.com/go-git/go-billy/v5=github.com/go-git/go-billy/v5@$GO_BILLY_PATCHED_VERSION"
# slack-go v0.16.0 has GHSA-gxhx-2686-5h9g (Medium); fixed in v0.23.1
go mod edit -replace="github.com/slack-go/slack=github.com/slack-go/slack@$SLACK_GO_PATCHED_VERSION"
apply_x_replaces
go mod edit -replace="google.golang.org/grpc=google.golang.org/grpc@$GRPC_PATCHED_VERSION"
go mod edit -replace="oras.land/oras-go/v2=oras.land/oras-go/v2@$ORAS_GO_PATCHED_VERSION"
# mongo-driver v1.17.6 has CVE-2026-2303 (Medium, published 2026-02-10); fixed in v1.17.7
go mod edit -replace="go.mongodb.org/mongo-driver=go.mongodb.org/mongo-driver@$MONGO_DRIVER_PATCHED_VERSION"
# klauspost/compress v1.18.0 has CVE-2026-63209 (High), fixed in v1.18.7, and
# CVE-2026-116591 (High), fixed in v1.20.2
go mod edit -replace="github.com/klauspost/compress=github.com/klauspost/compress@$KLAUSPOST_COMPRESS_PATCHED_VERSION"
# go-jose/v4 v4.1.4 has CVE-2026-116587; fixed in v4.1.6
go mod edit -replace="github.com/go-jose/go-jose/v4=github.com/go-jose/go-jose/v4@$GO_JOSE_PATCHED_VERSION"
# grpc-gateway/v2 v2.27.2 has CVE-2026-37236 (Critical); fixed in v2.29.0
go mod edit -replace="github.com/grpc-ecosystem/grpc-gateway/v2=github.com/grpc-ecosystem/grpc-gateway/v2@$GRPC_GATEWAY_V2_PATCHED_VERSION"
# go-openapi/swag/yamlutils v0.25.1 has CVE-2026-85280 (High); fixed in v0.27.1
go mod edit -replace="github.com/go-openapi/swag/yamlutils=github.com/go-openapi/swag/yamlutils@$SWAG_YAMLUTILS_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_module_version "github.com/go-git/go-git/v5" "$GO_GIT_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_module_version "github.com/go-jose/go-jose/v4" "$GO_JOSE_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_module_version "github.com/go-git/go-billy/v5" "$GO_BILLY_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_module_version "github.com/slack-go/slack" "$SLACK_GO_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_x_replaces
GOFLAGS=-mod=mod assert_module_version "google.golang.org/grpc" "$GRPC_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_module_version "oras.land/oras-go/v2" "$ORAS_GO_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_module_version "go.mongodb.org/mongo-driver" "$MONGO_DRIVER_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_module_version "github.com/klauspost/compress" "$KLAUSPOST_COMPRESS_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_module_version "github.com/go-openapi/swag/yamlutils" "$SWAG_YAMLUTILS_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_module_version "github.com/grpc-ecosystem/grpc-gateway/v2" "$GRPC_GATEWAY_V2_PATCHED_VERSION"

ARGOCD_LDFLAGS="-X github.com/argoproj/argo-cd/v3/common.version=$ARGOCD_VERSION_NO_V"

echo "==> Building ArgoCD for linux/amd64..."
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 GOFLAGS=-mod=mod go build \
  -ldflags "$ARGOCD_LDFLAGS" \
  -o "$OUTDIR/amd64/argocd" ./cmd

echo "==> Building ArgoCD for linux/arm64..."
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 GOFLAGS=-mod=mod go build \
  -ldflags "$ARGOCD_LDFLAGS" \
  -o "$OUTDIR/arm64/argocd" ./cmd

echo "==> Cloning Helm $HELM_VERSION..."
git clone --depth 1 --branch "$HELM_VERSION" https://github.com/helm/helm.git "$TMPDIR/helm"

cd "$TMPDIR/helm"
echo "==> Pinning grpc to $GRPC_PATCHED_VERSION (GHSA-hrxh-6v49-42gf, CVE-2026-84304/84445) and oras-go to $ORAS_GO_PATCHED_VERSION (CVE-2026-50151/50163)..."
go mod edit -replace="google.golang.org/grpc=google.golang.org/grpc@$GRPC_PATCHED_VERSION"
go mod edit -replace="oras.land/oras-go/v2=oras.land/oras-go/v2@$ORAS_GO_PATCHED_VERSION"
apply_x_replaces
GOFLAGS=-mod=mod assert_module_version "google.golang.org/grpc" "$GRPC_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_module_version "oras.land/oras-go/v2" "$ORAS_GO_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_x_replaces

HELM_LDFLAGS="-w -s -X helm.sh/helm/v3/internal/version.version=$HELM_VERSION"

echo "==> Building Helm for linux/amd64..."
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 GOFLAGS=-mod=mod go build \
  -ldflags "$HELM_LDFLAGS" \
  -o "$OUTDIR/amd64/helm" ./cmd/helm

echo "==> Building Helm for linux/arm64..."
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 GOFLAGS=-mod=mod go build \
  -ldflags "$HELM_LDFLAGS" \
  -o "$OUTDIR/arm64/helm" ./cmd/helm

echo "==> Cloning kubernetes $KUBECTL_VERSION (kubectl)..."
git clone --depth 1 --branch "$KUBECTL_VERSION" https://github.com/kubernetes/kubernetes.git "$TMPDIR/kubernetes"
cd "$TMPDIR/kubernetes"

KUBECTL_MAJOR="$(echo "${KUBECTL_VERSION#v}" | cut -d. -f1)"
KUBECTL_MINOR="$(echo "${KUBECTL_VERSION#v}" | cut -d. -f2)"
KUBECTL_LDFLAGS="-w -s \
  -X k8s.io/component-base/version.gitVersion=$KUBECTL_VERSION \
  -X k8s.io/component-base/version.gitMajor=$KUBECTL_MAJOR \
  -X k8s.io/component-base/version.gitMinor=$KUBECTL_MINOR \
  -X k8s.io/component-base/version.gitTreeState=clean"

# go.work ignores go.mod replaces; GOWORK=off honors them.
export GOWORK=off
go mod edit -replace="golang.org/x/net=golang.org/x/net@$X_NET_PATCHED_VERSION"
go mod edit -replace="golang.org/x/text=golang.org/x/text@$X_TEXT_PATCHED_VERSION"
go mod edit -dropreplace="k8s.io/apimachinery" -require="k8s.io/apimachinery@$APIMACHINERY_VERSION"
GOFLAGS=-mod=mod assert_module_version "golang.org/x/net" "$X_NET_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_module_version "golang.org/x/text" "$X_TEXT_PATCHED_VERSION"
GOFLAGS=-mod=mod assert_module_version "k8s.io/apimachinery" "$APIMACHINERY_VERSION"

for arch in amd64 arm64; do
  echo "==> Building kubectl for linux/$arch..."
  CGO_ENABLED=0 GOOS=linux GOARCH=$arch GOFLAGS=-mod=mod go build \
    -ldflags "$KUBECTL_LDFLAGS" \
    -o "$OUTDIR/$arch/kubectl" ./cmd/kubectl
done

echo "==> Compressing binaries..."
for arch in amd64 arm64; do
  for f in argocd helm kubectl; do
    gzip -f "$OUTDIR/$arch/$f"
  done
done

echo "==> Generating SHA-256 checksums..."
if command -v sha256sum >/dev/null 2>&1; then
  SHA256_CMD="sha256sum"
else
  # macOS fallback
  SHA256_CMD="shasum -a 256"
fi
for arch in amd64 arm64; do
  (cd "$OUTDIR/$arch" && for f in argocd.gz helm.gz kubectl.gz; do
    $SHA256_CMD "$f" > "$f.sha256"
  done)
done

echo ""
echo "Done! Compressed binaries:"
ls -lh "$OUTDIR/amd64/"
ls -lh "$OUTDIR/arm64/"
