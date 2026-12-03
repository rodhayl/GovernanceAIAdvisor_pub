#!/usr/bin/env bash
set -euo pipefail
HERE="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
export GOVAI_INSTALL_PLATFORM=macos
export GOVAI_INSTALLER_ENTRY="$HERE/install.sh"
exec bash "$HERE/../common/install-posix.sh" "$@"
