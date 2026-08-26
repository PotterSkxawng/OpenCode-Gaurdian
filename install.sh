#!/bin/bash
set -e

echo "🚀 Installing OpenCode Guardian & CLI (oc)..."

HOME_DIR="$HOME"
BIN_DIR="$HOME_DIR/.local/bin"
GUARDIAN_DIR="$HOME_DIR/.opencode_guardian"
LAUNCH_AGENTS_DIR="$HOME_DIR/Library/LaunchAgents"
UID_VAL=$(id -u)

mkdir -p "$BIN_DIR" "$GUARDIAN_DIR" "$LAUNCH_AGENTS_DIR"

# Copy CLI binary
cp bin/oc "$BIN_DIR/oc"
chmod +x "$BIN_DIR/oc"

# Copy daemon script
cp daemon/guardian.py "$GUARDIAN_DIR/guardian.py"
chmod +x "$GUARDIAN_DIR/guardian.py"

# Generate user-specific LaunchAgent plist dynamically
cat << PLIST_EOF > "$LAUNCH_AGENTS_DIR/ai.opencode.guardian.plist"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>ai.opencode.guardian</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/python3</string>
        <string>$GUARDIAN_DIR/guardian.py</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>$GUARDIAN_DIR/guardian.log</string>
    <key>StandardErrorPath</key>
    <string>$GUARDIAN_DIR/guardian.log</string>
    <key>ThrottleInterval</key>
    <integer>5</integer>
</dict>
</plist>
PLIST_EOF

# Ensure ~/.local/bin is in PATH in shell config
if ! echo "$PATH" | grep -q "$BIN_DIR"; then
    SHELL_PROFILE="$HOME_DIR/.zshrc"
    if [ -f "$HOME_DIR/.bash_profile" ]; then
        SHELL_PROFILE="$HOME_DIR/.bash_profile"
    fi
    if ! grep -q 'export PATH="$HOME/.local/bin:$PATH"' "$SHELL_PROFILE" 2>/dev/null; then
        echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$SHELL_PROFILE"
    fi
fi

# Load daemon
launchctl bootout "gui/$UID_VAL/ai.opencode.guardian" 2>/dev/null || true
launchctl bootstrap "gui/$UID_VAL" "$LAUNCH_AGENTS_DIR/ai.opencode.guardian.plist" 2>/dev/null || true

echo "✅ Installation complete!"
echo "Run 'oc status' or 'oc top' to verify."
