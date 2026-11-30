#!/usr/bin/env bash
# Links the launcher and the Omarchy bar widget, installs the systemd user unit and renders the home-screen icon.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p ~/.local/bin ~/.config/systemd/user
ln -sfn "$here/bin/phone-scroll" ~/.local/bin/phone-scroll
mkdir -p ~/.config/omarchy/plugins
ln -sfn "$here/omarchy-widget" ~/.config/omarchy/plugins/mrsp.phone-scroll   # bar widget: on/off and the feel settings
sed "s|@DIR@|$here|g" "$here/systemd/phone-scroll.service.in" > ~/.config/systemd/user/phone-scroll.service
rsvg-convert -w 180 -h 180 "$here/web/icon.svg" -o "$here/web/apple-touch-icon.png"
systemctl --user daemon-reload
echo "Installed. Start with: phone-scroll"
