#!/usr/bin/env bash
# Installs the prerequisites of the AVD Migration Assessor on Linux (apt/dnf) or macOS (brew), skipping every
# component whose installed version is already the minimum version or newer.
# Usage: ./install-prereqs.sh [--check]     (--check: only report the installed versions)
set -uo pipefail

CHECK=0
[ "${1:-}" = "--check" ] && CHECK=1
SUDO=""
[ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null && SUDO="sudo"
if command -v apt-get >/dev/null; then PM=apt
elif command -v dnf >/dev/null; then PM=dnf
elif command -v brew >/dev/null; then PM=brew
else PM=""; fi

ver() { grep -oE '[0-9]+\.[0-9]+(\.[0-9]+)?' | head -1; }
# ge A B: version A >= version B
ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" = "$2" ]; }

python_version() { command -v python3 >/dev/null && python3 -c 'import sys, venv, ensurepip; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null; }
az_version()     { command -v az >/dev/null && az version --query '"azure-cli"' -o tsv 2>/dev/null; }
jq_version()     { command -v jq >/dev/null && jq --version 2>/dev/null | ver; }
bash_version()   { echo "${BASH_VERSION:-}" | ver; }
curl_version()   { command -v curl >/dev/null && curl --version 2>/dev/null | ver; }
git_version()    { command -v git >/dev/null && git --version 2>/dev/null | ver; }

pm_install() {  # pm_install <apt pkgs> <dnf pkgs> <brew pkgs>
  case "$PM" in
    apt)  $SUDO apt-get update -qq && $SUDO apt-get install -y $1 ;;
    dnf)  $SUDO dnf install -y $2 ;;
    brew) brew install $3 || brew upgrade $3 ;;
    *)    echo "No supported package manager (apt, dnf, brew)" >&2; return 1 ;;
  esac
}

install_az() {
  case "$PM" in
    apt)  curl -sL https://aka.ms/InstallAzureCLIDeb | $SUDO bash ;;
    brew) brew install azure-cli || brew upgrade azure-cli ;;
    *)    if command -v az >/dev/null; then az upgrade --yes --all false
          else echo "Install the Azure CLI: https://learn.microsoft.com/cli/azure/install-azure-cli-linux?pivots=dnf" >&2; return 1; fi ;;
  esac
}

failed=()
check() {  # check <name> <min> <version function> <install command...>
  local name=$1 min=$2 get=$3; shift 3
  local cur; cur=$($get)
  if [ -n "$cur" ] && ge "$cur" "$min"; then printf '[ok]      %-10s %s (>= %s)\n' "$name" "$cur" "$min"; return; fi
  local state=${cur:+$cur is older than $min}; state=${state:-not found}
  if [ $CHECK = 1 ]; then printf '[missing] %-10s %s\n' "$name" "$state"; failed+=("$name"); return; fi
  printf '[install] %-10s %s\n' "$name" "$state"
  "$@"
  hash -r
  cur=$($get)
  if [ -n "$cur" ] && ge "$cur" "$min"; then printf '[ok]      %-10s %s\n' "$name" "$cur"
  else printf '[failed]  %-10s still %s\n' "$name" "${cur:-not found}"; failed+=("$name"); fi
}

check Python    3.10 python_version pm_install "python3 python3-venv python3-pip" "python3 python3-pip" "python"
check curl      7.0  curl_version   pm_install curl curl curl
check jq        1.6  jq_version     pm_install jq jq jq
check git       2.0  git_version    pm_install git git git
check "Azure CLI" 2.60 az_version   install_az
# bash runs this script: an older one cannot be replaced here (macOS ships bash 3.2: brew install bash)
check bash      4.0  bash_version   pm_install bash bash bash

if [ ${#failed[@]} -gt 0 ]; then echo; echo "Missing or too old: ${failed[*]}"; exit 1; fi
echo; echo "All prerequisites are installed. Start the app with ./run.sh"
