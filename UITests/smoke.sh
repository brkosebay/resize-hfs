#!/bin/sh
# SPDX-License-Identifier: MIT
set -eu
root=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
out="$root/.build/ui/catalyst"
app="$out/ResizeHFSTest.app"
sdk=$(xcrun --sdk macosx --show-sdk-path)
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$out/modules"
export CLANG_MODULE_CACHE_PATH="$out/modules"
arch=$(uname -m)
frameworks="$sdk/System/iOSSupport/System/Library/Frameworks"
set -- -target "$arch-apple-ios15.0-macabi" -isysroot "$sdk" -iframework "$frameworks" -F "$frameworks" \
    -isystem "$sdk/System/iOSSupport/usr/include" -DRH_UI_TEST=1
xcrun clang "$@" -std=c11 -c "$root/device/ios9/layout.c" -o "$out/layout.o"
xcrun clang "$@" -fobjc-arc -Wno-deprecated-declarations -L "$sdk/System/iOSSupport/usr/lib" \
    "$root/UITests/Smoke.m" "$root/App/Controller.m" "$root/App/Views.m" "$root/App/Storage.m" "$root/App/FixtureService.m" \
    "$out/layout.o" -framework UIKit -framework CoreGraphics -framework Foundation -framework QuartzCore -lz \
    -o "$app/Contents/MacOS/ResizeHFSTest"
cp "$root/App/Info.plist" "$app/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Add :UIApplicationSceneManifest dict" "$app/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Add :UIApplicationSceneManifest:UIApplicationSupportsMultipleScenes bool false" "$app/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleExecutable ResizeHFSTest" "$app/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleIdentifier ca.resize-hfs.ui-smoke" "$app/Contents/Info.plist"
cp -R "$root/Fixtures/p105-40gib" "$root/App/Fonts" "$app/Contents/Resources/"
cp "$root/App/Icon.png" "$app/Contents/Resources/Icon.png"
codesign --force --sign - "$app"
RH_TEST_OUTPUT=$(mktemp -d "$out/run.XXXXXXXX")
export RH_TEST_OUTPUT
echo "UIKit walkthrough: $RH_TEST_OUTPUT"
"$app/Contents/MacOS/ResizeHFSTest"
