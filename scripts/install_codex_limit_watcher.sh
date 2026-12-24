#!/usr/bin/env bash
# Install the watcher for the current Linux desktop user. No root needed.
set -euo pipefail

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
install_dir="$HOME/.local/share/codex-limit-watcher"
launcher_dir="$HOME/.local/bin"
unit_dir="$HOME/.config/systemd/user"
codex_bin=$(command -v codex)
start_service=true
if [[ ${1:-} == --no-start ]]; then
    start_service=false
elif [[ $# != 0 ]]; then
    printf 'Usage: %s [--no-start]\n' "$0" >&2
    exit 2
fi

mkdir -p -- "$install_dir" "$launcher_dir" "$unit_dir"
chmod 700 "$install_dir"
python3 -m venv "$install_dir/venv"
"$install_dir/venv/bin/python" -m pip install -r "$source_dir/codex-limit-watcher-requirements.txt"
install -m 700 "$source_dir/codex_limit_watcher.py" "$install_dir/watcher.py"
{
    printf '#!/usr/bin/env bash\n'
    printf 'exec %q %q --codex %q "$@"\n' \
        "$install_dir/venv/bin/python" "$install_dir/watcher.py" "$codex_bin"
} > "$launcher_dir/codex-limit-watcher"
chmod 700 "$launcher_dir/codex-limit-watcher"

cat > "$unit_dir/codex-limit-watcher.service" <<'UNIT'
[Unit]
Description=Continue Codex terminal sessions after usage quota resets

[Service]
Type=simple
ExecStart="%h/.local/bin/codex-limit-watcher"
Restart=on-failure
RestartSec=15
TimeoutStopSec=10
UMask=0077

[Install]
WantedBy=default.target
UNIT
chmod 600 "$unit_dir/codex-limit-watcher.service"
systemctl --user daemon-reload
if "$start_service"; then
    systemctl --user enable codex-limit-watcher.service
    systemctl --user restart codex-limit-watcher.service
    systemctl --user --no-pager status codex-limit-watcher.service
else
    printf 'Installed. To activate: systemctl --user enable --now codex-limit-watcher.service\n'
fi
