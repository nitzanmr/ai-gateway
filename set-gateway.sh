#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: $0 <api-key> <base-url>"
  echo "  Updates ~/.config/opencode/opencode.json and ~/.continue/config.yaml"
  echo "  to use the given API key and gateway URL."
  echo ""
  echo "Example:"
  echo "  $0 sk-mykey https://mygateway.example.com:445"
  exit 1
}

[[ $# -ne 2 ]] && usage

API_KEY="$1"
BASE_URL="${2%/}"   # strip trailing slash

OPENCODE_CONFIG="$HOME/.config/opencode/opencode.json"
CONTINUE_CONFIG="$HOME/.continue/config.yaml"

# ── opencode ──────────────────────────────────────────────────────────────────
if [[ ! -f "$OPENCODE_CONFIG" ]]; then
  echo "Error: $OPENCODE_CONFIG not found" >&2
  exit 1
fi

python3 - "$OPENCODE_CONFIG" "$API_KEY" "$BASE_URL/v1" <<'EOF'
import json, sys

path, api_key, base_url = sys.argv[1], sys.argv[2], sys.argv[3]

with open(path) as f:
    config = json.load(f)

for provider in config.get("provider", {}).values():
    opts = provider.get("options", {})
    if "baseURL" in opts:
        opts["baseURL"] = base_url
    if "apiKey" in opts:
        opts["apiKey"] = api_key

with open(path, "w") as f:
    json.dump(config, f, indent=2)
    f.write("\n")

print(f"opencode: updated {path}")
EOF

# ── continue.dev ──────────────────────────────────────────────────────────────
if [[ ! -f "$CONTINUE_CONFIG" ]]; then
  echo "Warning: $CONTINUE_CONFIG not found, skipping." >&2
else
  python3 - "$CONTINUE_CONFIG" "$API_KEY" "$BASE_URL/" <<'EOF'
import re, sys

path, api_key, base_url = sys.argv[1], sys.argv[2], sys.argv[3]

with open(path) as f:
    content = f.read()

content = re.sub(r'(apiKey:\s+)\S+', rf'\g<1>{api_key}', content)
content = re.sub(r'(apiBase:\s+)\S+', rf'\g<1>{base_url}', content)

with open(path, "w") as f:
    f.write(content)

print(f"continue: updated {path}")
EOF
fi
