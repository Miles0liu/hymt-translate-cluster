#!/usr/bin/env bash
# Build standalone macOS menu bar .app bundle & GitHub Release zip via PyInstaller.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
ARCH="$(uname -m)"
OUT_DIR="$ROOT_DIR/dist"
WORK_DIR="$SCRIPT_DIR/build_mac_work"

PYTHON_BIN="${PYTHON_BIN:-python3}"
rm -rf "$WORK_DIR" "$SCRIPT_DIR/dist_mac"
mkdir -p "$OUT_DIR" "$WORK_DIR"

"$PYTHON_BIN" -m PyInstaller \
  --noconfirm \
  --clean \
  --windowed \
  --onedir \
  --name "HyMTNode" \
  --distpath "$SCRIPT_DIR/dist_mac" \
  --workpath "$WORK_DIR" \
  --specpath "$WORK_DIR" \
  --paths "$SCRIPT_DIR" \
  --hidden-import "AppKit" \
  --hidden-import "Foundation" \
  --hidden-import "objc" \
  --hidden-import "websockets" \
  --hidden-import "httpx" \
  --hidden-import "psutil" \
  "$SCRIPT_DIR/tray_app.py"

APP_PATH="$SCRIPT_DIR/dist_mac/HyMTNode.app"
PLIST="$APP_PATH/Contents/Info.plist"

# Mark as macOS Menu Bar Agent (LSUIElement=true) so no Dock icon appears
/usr/libexec/PlistBuddy -c "Delete :LSUIElement" "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :LSUIElement bool true" "$PLIST"
/usr/libexec/PlistBuddy -c "Delete :NSLocalNetworkUsageDescription" "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSLocalNetworkUsageDescription string 'Connect to local translation Hub over LAN.'" "$PLIST"
/usr/libexec/PlistBuddy -c "Delete :CFBundleIdentifier" "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :CFBundleIdentifier string 'io.github.hymt-node'" "$PLIST"

# Ad-hoc codesign so macOS accepts the modified Info.plist cleanly
codesign --force --deep --sign - "$APP_PATH" 2>/dev/null || true

STAGE="$WORK_DIR/release_stage"
mkdir -p "$STAGE"
cp -R "$APP_PATH" "$STAGE/"
cp "$SCRIPT_DIR/config.example.json" "$STAGE/config.example.json"
cat > "$STAGE/QUICKSTART.txt" << 'EOF'
Hy-MT2 Translate Node (macOS Apple Silicon Metal)
=================================================
1. 将 HyMTNode.app 拖入「应用程序」或任意文件夹。
2. 从 Hub Web 控制台点击「+ 接入新节点」下载 config.json，放到与 HyMTNode.app 同一目录（或 ~/Library/Application Support/HyMTNode/config.json）。
3. 双击启动 HyMTNode.app，右上角菜单栏会出现 💤译 图标；可在菜单中勾选「登录时开机自启动」。
4. 首次执行翻译或点击「立即预热加载模型」时，将自动下载 macOS Metal 版 llama-server 与 Hy-MT2-1.8B-Q4_K_M.gguf。
EOF

ZIP_PATH="$OUT_DIR/HyMTNode-macos-${ARCH}.zip"
rm -f "$ZIP_PATH"
(cd "$STAGE" && ditto -c -k --sequesterRsrc --keepParent . "$ZIP_PATH" 2>/dev/null || zip -ry "$ZIP_PATH" .)
rm -rf "$WORK_DIR" "$SCRIPT_DIR/dist_mac"
echo "Built macOS Release archive: $ZIP_PATH"
ls -lh "$ZIP_PATH"
