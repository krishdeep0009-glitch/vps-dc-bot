#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root: sudo bash $0"
  exit 1
fi

. /etc/os-release
if [[ "${ID:-}" != "debian" && "${ID_LIKE:-}" != *debian* && "${ID:-}" != "ubuntu" ]]; then
  echo "This setup script supports Debian/Ubuntu hosts only. Detected: ${PRETTY_NAME:-unknown}"
  exit 1
fi

echo "===== AtlasHost Docker Host Setup ====="
echo "Host OS: ${PRETTY_NAME:-unknown}"
echo "Installing Docker Engine and Python build dependencies..."
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io python3 python3-pip python3-venv ca-certificates curl

systemctl enable --now docker

if ! docker info >/dev/null 2>&1; then
  echo "ERROR: Docker daemon did not start. Check: systemctl status docker"
  exit 1
fi

echo
echo "===== Docker status ====="
docker --version
docker info --format 'Cgroup driver: {{.CgroupDriver}} | Cgroup version: {{.CgroupVersion}}'
echo
echo "Docker is ready. No LXC packages or LXC containers were installed."
echo "IMPORTANT: VPS containers use privileged nested-Docker mode. Only give access to trusted users."
