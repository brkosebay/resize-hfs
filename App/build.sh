#!/bin/sh
# SPDX-License-Identifier: MIT
set -eu
src=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
root=$(dirname "$src")
native="$root/device/ios9"
flavor=${1:-device}
case "$flavor" in
    device) sdk=iphoneos; arch=armv7; minimum=-miphoneos-version-min=9.0; instruction_set=-marm ;;
    simulator) sdk=iphonesimulator; arch=$(uname -m); minimum=-mios-simulator-version-min=15.0; instruction_set= ;;
    *) echo "Usage: sh App/build.sh [device|simulator]" >&2; exit 2 ;;
esac
out="$root/.build/ui/$flavor"
app=${2:-"$out/ResizeHFS.app"}
mkdir -p "$app" "$out/objects" "$out/tmp" "$out/modules"
export TMPDIR="$out/tmp" CLANG_MODULE_CACHE_PATH="$out/modules"
sdkroot=$(xcrun --sdk "$sdk" --show-sdk-path)
set -- "$src/Main.m" "$src/Controller.m" "$src/Storage.m" "$src/Views.m"
if [ "$flavor" = simulator ]; then set -- "$@" "$src/FixtureService.m"; fi
for unit do
    obj="$out/objects/$(basename "$unit" .m).o"
    xcrun --sdk "$sdk" clang -arch "$arch" $instruction_set "$minimum" -isysroot "$sdkroot" -fobjc-arc -fblocks \
        -fno-autolink -Os -Wall -Wextra -Werror -Wno-unused-parameter -Wno-deprecated-declarations \
        -Werror=unguarded-availability -c "$unit" -o "$obj"
done
set -- "$out/objects/Main.o" "$out/objects/Controller.o" "$out/objects/Storage.o" "$out/objects/Views.o" "$out/objects/layout.o"
if [ "$flavor" = simulator ]; then set -- "$@" "$out/objects/FixtureService.o"; fi
xcrun --sdk "$sdk" clang -arch "$arch" $instruction_set "$minimum" -isysroot "$sdkroot" -std=c11 -Os -Wall -Wextra -Werror \
    -c "$native/layout.c" -o "$out/objects/layout.o"
cp "$src/Info.plist" "$app/Info.plist"
if [ "$flavor" = device ]; then
    xcrun --sdk "$sdk" clang -arch armv7 "$minimum" -nostdlib \
        "$@" "$native/ui"/*.tbd -o "$app/ResizeHFS"
    xcrun --sdk "$sdk" clang -arch armv7 -marm "$minimum" -isysroot "$sdkroot" -std=c11 -Os \
        -Wall -Wextra -Werror -nostdlib "$native/ui/bridge.c" "$native/ui/libSystemUI.tbd" -o "$out/resize-hfs-bridge"
    codesign --force --sign - --identifier ca.resize-hfs.bridge --digest-algorithm=sha1,sha256 "$out/resize-hfs-bridge"
else
    xcrun --sdk "$sdk" clang -arch "$arch" "$minimum" -isysroot "$sdkroot" -fobjc-arc "$@" \
        -framework UIKit -framework Foundation -framework CoreGraphics -framework QuartzCore -o "$app/ResizeHFS"
    cp -R "$root"/Fixtures/p105-* "$app/"
    /usr/libexec/PlistBuddy -c "Add :UIApplicationSceneManifest dict" "$app/Info.plist"
    /usr/libexec/PlistBuddy -c "Add :UIApplicationSceneManifest:UIApplicationSupportsMultipleScenes bool false" "$app/Info.plist"
    /usr/libexec/PlistBuddy -c "Set :MinimumOSVersion 15.0" "$app/Info.plist"
    /usr/libexec/PlistBuddy -c "Add :CFBundleSupportedPlatforms array" "$app/Info.plist"
    /usr/libexec/PlistBuddy -c "Add :CFBundleSupportedPlatforms:0 string iPhoneSimulator" "$app/Info.plist"
fi
cp -R "$src/Fonts" "$app/"
sips -s format png -z 152 152 "$src/Icon.png" --out "$app/Icon-76@2x.png" >/dev/null
sips -s format png -z 76 76 "$src/Icon.png" --out "$app/Icon-76.png" >/dev/null
sips -s format png -z 120 120 "$src/Icon.png" --out "$app/Icon-60@2x.png" >/dev/null
cp "$app/Icon-76.png" "$app/Icon.png"
xcrun ibtool --compile "$app/LaunchScreen.storyboardc" "$src/LaunchScreen.storyboard" \
    --target-device iphone --target-device ipad --minimum-deployment-target 9.0
codesign --force --sign - --identifier ca.resize-hfs.app --digest-algorithm=sha1,sha256 "$app"
codesign --verify --strict "$app"
echo "$app"
