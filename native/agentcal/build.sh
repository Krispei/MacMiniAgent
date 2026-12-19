#!/bin/zsh
# Builds ~/Library/Application Support/MacMiniAgent/AgentCalendar.app, the calendar helper
# the agent calls. It lives outside the repo because the Desktop may be synced by iCloud
# Drive, which adds Finder metadata that codesign refuses (and may evict files).
# It is a background app bundle (no Dock icon) rather than a bare executable because macOS
# only shows the calendar permission prompt for apps; the agent runs the executable inside it.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
APP="${AGENTCAL_APP:-$HOME/Library/Application Support/MacMiniAgent/AgentCalendar.app}"
mkdir -p "$APP/Contents/MacOS"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>local.macminiagent.agentcal</string>
  <key>CFBundleName</key><string>MacMiniAgent Calendar</string>
  <key>CFBundleShortVersionString</key><string>0.1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>CFBundleExecutable</key><string>agentcal</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>LSUIElement</key><true/>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>NSCalendarsFullAccessUsageDescription</key>
  <string>MacMiniAgent reads and edits your calendars so the agent and its Calendar view can show and change events.</string>
  <key>NSCalendarsUsageDescription</key>
  <string>MacMiniAgent reads and edits your calendars so the agent and its Calendar view can show and change events.</string>
</dict>
</plist>
PLIST

swiftc -O -swift-version 5 -framework EventKit "$HERE/main.swift" -o "$APP/Contents/MacOS/agentcal"
codesign --force --sign - "$APP" >/dev/null
# Register with LaunchServices so the permission prompt can find the app.
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" 2>/dev/null || true
echo "Built $APP"
