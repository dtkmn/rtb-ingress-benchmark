#!/usr/bin/env bash
# Run as root on a fresh Ubuntu 24.04 EC2 guest before the first benchmark login.
set -euo pipefail

# Keep the caller's shutdown and readiness traps intact when embedded in user data.
(
  fail() { echo "Level 4 setup failed: $*" >&2; exit 1; }
  [[ ${RTB_ROLE:-} == target || ${RTB_ROLE:-} == generator ]] || fail "expected RTB_ROLE=target or generator"
  [[ ${RTB_REVISION:-} =~ ^[0-9a-f]{40}$ ]] || fail "expected a full lowercase Git commit ID"
  (( EUID == 0 )) || fail "root required"
  . /etc/os-release
  [[ $ID == ubuntu && $VERSION_ID == 24.04 && $(dpkg --print-architecture) == amd64 ]] || fail "expected Ubuntu 24.04 amd64"
  [[ ! -e /home/ubuntu/rtb && ! -L /home/ubuntu/rtb ]] || fail "checkout already exists"

  umask 022
  export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
  export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
  tmp=$(mktemp -d)
  trap 'rm -rf -- "$tmp"' EXIT
  cd "$tmp"

  apt_step() {
    local options=(-o Acquire::Retries=3 -o DPkg::Lock::Timeout=120)
    apt-get "${options[@]}" "$@" || apt-get "${options[@]}" -o Acquire::ForceIPv4=true "$@"
  }
  fetch() {
    curl -qfsSL --proto '=https' --retry 4 --max-time 160 -o "$2" "$1"
    printf '%s  %s\n' "$3" "$2" | sha256sum -c -
  }
  as_ubuntu() {
    runuser -u ubuntu -- env -i HOME=/home/ubuntu PATH="$PATH" GIT_TERMINAL_PROMPT=0 "$@"
  }

  apt_step update
  apt_step install -y --no-install-recommends ca-certificates curl git python3
  python3 -c 'import sys; print(sys.version); sys.exit(sys.version_info < (3, 10))'
  git --version

  if [[ $RTB_ROLE == generator ]]; then
    fetch https://github.com/grafana/k6/releases/download/v2.4.0/k6-v2.4.0-linux-amd64.tar.gz k6.tar.gz \
      5a5ecf23529ccf93135bc7e5b0c1cd5126ecf5f2672e22eed1556a0ab74abb87
    tar -xzf k6.tar.gz
    install -m 0755 k6-v2.4.0-linux-amd64/k6 /usr/local/bin/k6
  else
    fetch https://download.docker.com/linux/ubuntu/gpg docker.asc \
      1500c1f56fa9e26b9b8f42452a553675796ade0807cdce11975eb98170b3a570
    install -D -m 0644 docker.asc /etc/apt/keyrings/docker.asc
    echo 'deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu noble stable' >/etc/apt/sources.list.d/docker.list
    apt_step update
    apt_step install -y --no-install-recommends docker-ce docker-ce-cli containerd.io docker-compose-plugin docker-buildx-plugin xz-utils
    systemctl enable --now docker
    usermod -aG docker ubuntu
    fetch https://nodejs.org/dist/v24.24.0/node-v24.24.0-linux-x64.tar.xz node.tar.xz \
      e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17
    tar -xJf node.tar.xz --strip-components=1 -C /usr/local
  fi

  cd /home/ubuntu
  as_ubuntu mkdir rtb
  cd rtb
  as_ubuntu git init -q
  as_ubuntu git fetch --depth=1 --no-tags https://github.com/dtkmn/rtb-ingress-benchmark.git "$RTB_REVISION"
  as_ubuntu git checkout --detach FETCH_HEAD
  [[ $(as_ubuntu git rev-parse HEAD) == "$RTB_REVISION" ]] || fail "wrong checkout revision"

  if [[ $RTB_ROLE == generator ]]; then
    version=$(as_ubuntu k6 version)
    echo "$version"
    [[ $version =~ ^k6[[:space:]]v2\.4\.0([[:space:]]|$) ]] || fail "expected k6 v2.4.0"
  else
    engine=$(as_ubuntu docker version --format '{{.Server.Version}}')
    compose=$(as_ubuntu docker compose version --short)
    node=$(as_ubuntu node --version)
    echo "Docker Engine $engine, Compose $compose, Node.js $node"
    dpkg --compare-versions "$engine" ge 28 || fail "Docker Engine 28+ required"
    dpkg --compare-versions "${compose#v}" ge 2.17.0 || fail "Docker Compose 2.17+ required"
    [[ $node == v24.24.0 ]] || fail "expected Node.js v24.24.0"
    as_ubuntu docker buildx version
    as_ubuntu npm --version
    as_ubuntu npm ci --prefix services/node-receiver --ignore-scripts --no-audit --no-fund
  fi
  changes=$(as_ubuntu git status --porcelain)
  [[ -z $changes ]] || fail "checkout changed during setup"
)
