#!/usr/bin/env bash
set -euo pipefail
HERE="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
case " $* " in
  *' --component '*|*' --developer '*|*' --organization '*|*' --all '*) ;;
  *) set -- --all "$@" ;;
esac
exec bash "$HERE/install.sh" uninstall "$@"
