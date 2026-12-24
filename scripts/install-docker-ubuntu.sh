#!/usr/bin/env bash
# Run from a normal Ubuntu host terminal. This does not change sandbox settings.
set -euo pipefail

if [[ -r /proc/self/status ]] && grep -Eq '^NoNewPrivs:[[:space:]]+1$' /proc/self/status; then
    echo 'Docker installation requires a normal host terminal: this process has NoNewPrivs=1.' >&2
    exit 1
fi

source /etc/os-release
if [[ "${ID:-}" != ubuntu || -z "${VERSION_CODENAME:-}" ]]; then
    echo 'This installer supports Ubuntu only; use the official Docker guide for other systems.' >&2
    exit 1
fi

for package in docker.io docker-compose docker-compose-v2 docker-doc podman-docker containerd runc; do
    if [[ "$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true)" == installed ]]; then
        echo "Conflicting package $package is installed. Review Docker's migration instructions first." >&2
        exit 1
    fi
done

sudo apt-get update
sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
key_file=$(mktemp)
source_file=$(mktemp)
trap 'rm -f "$key_file" "$source_file"' EXIT
curl --fail --show-error --silent --location https://download.docker.com/linux/ubuntu/gpg -o "$key_file"
sudo install -m 0644 "$key_file" /etc/apt/keyrings/docker.asc
cat > "$source_file" <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: ${UBUNTU_CODENAME:-$VERSION_CODENAME}
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF
sudo install -m 0644 "$source_file" /etc/apt/sources.list.d/docker.sources
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
sudo docker info --format '{{.ServerVersion}}'
sudo docker compose version
echo 'Docker installed. Non-root access requires host configuration; see README.md.'
