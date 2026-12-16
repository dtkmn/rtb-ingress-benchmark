#!/usr/bin/env bash
# Usage: ./scripts/check-dependency-updates.sh [service-name]
set -euo pipefail

services_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/../services" && pwd)"
services=(quarkus-receiver quarkus-sinker spring-receiver spring-virtual-receiver
          go-receiver rust-receiver python-receiver node-receiver)

if (( $# > 1 )); then
  echo "Usage: $0 [service-name]" >&2
  exit 2
fi

enter_service() {
  cd "$services_dir/$service"
  if [[ ! -f "$1" ]]; then
    echo "Missing $service/$1" >&2
    exit 1
  fi
}

for service in "${services[@]}"; do
  if (( $# == 1 )) && [[ "$1" != "$service" ]]; then
    continue
  fi
  echo "Checking $service"
  case "$service" in
    go-receiver)
      enter_service go.mod
      go list -u -m all | awk '/\[/'
      ;;
    rust-receiver)
      enter_service Cargo.toml
      cargo outdated
      ;;
    python-receiver)
      enter_service pyproject.toml
      uv sync --frozen --all-groups --no-build --no-install-project --quiet
      uv pip list --outdated
      ;;
    node-receiver)
      enter_service package.json
      # npm also exits nonzero when updates are available.
      npm outdated
      ;;
    *)
      enter_service pom.xml
      ./mvnw -B -ntp versions:display-dependency-updates versions:display-plugin-updates versions:display-property-updates
      ;;
  esac
  if (( $# == 1 )); then exit 0; fi
done

if (( $# == 1 )); then
  echo "Unknown service '$1'. Choose one of ${services[*]}." >&2
  exit 2
fi
