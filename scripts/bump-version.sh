#!/usr/bin/env bash
# bump-version.sh — Update version across all project files.
#
# Usage:
#   ./scripts/bump-version.sh patch          # 0.9.0 → 0.9.1
#   ./scripts/bump-version.sh minor          # 0.9.1 → 0.10.0
#   ./scripts/bump-version.sh major          # 0.10.0 → 1.0.0
#   ./scripts/bump-version.sh 1.0beta        # explicit version
#   ./scripts/bump-version.sh --current      # print current version

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
VERSION_FILE="$ROOT_DIR/VERSION"

if [[ ! -f "$VERSION_FILE" ]]; then
    echo "ERROR: VERSION file not found at $VERSION_FILE" >&2
    exit 1
fi

CURRENT=$(tr -d '[:space:]' < "$VERSION_FILE")

# --- Argument handling ---

if [[ $# -eq 0 ]]; then
    echo "Usage: $0 {patch|minor|major|--current|<explicit-version>}"
    exit 1
fi

case "$1" in
    -h|--help)
        echo "Usage: $0 {patch|minor|major|--current|<explicit-version>}"
        exit 0
        ;;
    --current|-c)
        echo "$CURRENT"
        exit 0
        ;;
    patch)
        if [[ "$CURRENT" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)$ ]]; then
            MAJOR="${BASH_REMATCH[1]}"
            MINOR="${BASH_REMATCH[2]}"
            PATCH="${BASH_REMATCH[3]}"
            NEW_VERSION="${MAJOR}.${MINOR}.$((PATCH + 1))"
        else
            echo "ERROR: Cannot auto-bump non-semver version '$CURRENT'. Use explicit version." >&2
            exit 1
        fi
        ;;
    minor)
        if [[ "$CURRENT" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)$ ]]; then
            MAJOR="${BASH_REMATCH[1]}"
            MINOR="${BASH_REMATCH[2]}"
            NEW_VERSION="${MAJOR}.$((MINOR + 1)).0"
        else
            echo "ERROR: Cannot auto-bump non-semver version '$CURRENT'. Use explicit version." >&2
            exit 1
        fi
        ;;
    major)
        if [[ "$CURRENT" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)$ ]]; then
            MAJOR="${BASH_REMATCH[1]}"
            NEW_VERSION="$((MAJOR + 1)).0.0"
        else
            echo "ERROR: Cannot auto-bump non-semver version '$CURRENT'. Use explicit version." >&2
            exit 1
        fi
        ;;
    *)
        if [[ "$1" == -* ]]; then
            echo "ERROR: Unknown option '$1'" >&2
            echo "Usage: $0 {patch|minor|major|--current|<explicit-version>}" >&2
            exit 1
        fi
        NEW_VERSION="$1"
        ;;
esac

echo "Bumping version: $CURRENT → $NEW_VERSION"
echo

# --- Files to update ---

FILES=(
    "VERSION"
    "pyproject.toml"
    "agent/pyproject.toml"
    "server/pyproject.toml"
    "agent/ceph_gitops_agent/__init__.py"
    "server/ceph_gitops_server/__init__.py"
    "helm/ceph-gitops-server/Chart.yaml"
    "helm/ceph-gitops-server/values.yaml"
    "cephadm/ceph-gitops-agent.py"
)

update_file() {
    local file="$ROOT_DIR/$1"
    if [[ ! -f "$file" ]]; then
        echo "  SKIP  $1 (not found)"
        return
    fi

    local count
    count=$(grep -c "$CURRENT" "$file" || true)

    if [[ "$count" -eq 0 ]]; then
        echo "  SKIP  $1 (no match for '$CURRENT')"
        return
    fi

    sed -i "s/$CURRENT/$NEW_VERSION/g" "$file"
    echo "  OK    $1 ($count replacement(s))"
}

for f in "${FILES[@]}"; do
    update_file "$f"
done

echo
echo "Done. New version: $NEW_VERSION"
echo "Version files updated. Commit when ready."
