#!/bin/bash
set -e

# Tear down any existing pod
podman pod stop ai-gateway-pod 2>/dev/null || true
podman pod rm   ai-gateway-pod 2>/dev/null || true

# Auto-extract GitHub token from macOS Keychain if not set
if [ -z "$GITHUB_TOKEN" ]; then
  GITHUB_TOKEN=$(security find-generic-password -s "copilot-cli" -w 2>/dev/null || \
                 security find-internet-password -s "api.github.com" -w 2>/dev/null || \
                 true)
  [ -n "$GITHUB_TOKEN" ] && echo "Auto-extracted GitHub token from Keychain"
fi

# Ensure PostgreSQL data directory exists
mkdir -p "$HOME/.ai-gateway/pgdata"
echo "PostgreSQL data dir: $HOME/.ai-gateway/pgdata"

# Build manifest: Secret + Pod (with ~ expanded to $HOME)
MANIFEST_TMP=$(mktemp /tmp/gateway-manifest-XXXX.yaml)
trap "rm -f $MANIFEST_TMP" EXIT

cat > "$MANIFEST_TMP" <<EOF
apiVersion: v1
kind: Secret
metadata:
  name: gateway-secrets
stringData:
  github_token: "${GITHUB_TOKEN:-}"
---
$(sed -e "s|~|$HOME|g" pod.yaml)
EOF

echo "Building ai-gateway image..."
BUILDAH_FORMAT=docker podman build --layers -t ai-gateway:latest -f Containerfile .

echo "Starting ai-gateway pod..."
podman play kube "$MANIFEST_TMP"

echo ""
echo "Gateway:   http://localhost:9000"
echo "Health:    http://localhost:9000/health"
echo "Dashboard: http://localhost:9000/dashboard"
echo "Logs:      podman logs -f ai-gateway-pod-gateway"
