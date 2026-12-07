// SPDX-License-Identifier: MIT
#include <CoreFoundation/CoreFoundation.h>
#include <mach/mach.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/sysctl.h>
#include "mounted_geometry.h"

#if !defined(__arm__) || defined(__LP64__)
#error This reader targets ARMv7 iOS.
#endif
_Static_assert(sizeof(((struct statfs *)0)->f_blocks) == 8, "64-bit statfs counts required");

// The iOS SDK omits IOKitLib.h. These declarations match the IOKit user ABI.
CFMutableDictionaryRef IOBSDNameMatching(mach_port_t, uint32_t, const char *);
mach_port_t IOServiceGetMatchingService(mach_port_t, CFDictionaryRef);
mach_port_t IORegistryEntryFromPath(mach_port_t, const char *);
boolean_t IOObjectConformsTo(mach_port_t, const char *);
kern_return_t IORegistryEntryGetRegistryEntryID(mach_port_t, uint64_t *);
CFTypeRef IORegistryEntryCreateCFProperty(mach_port_t, CFStringRef, CFAllocatorRef, uint32_t);
kern_return_t IOObjectRelease(mach_port_t);

int read_sysctl_string(const char *key, char *buffer, size_t capacity) {
    size_t size = capacity;
    if (sysctlbyname(key, buffer, &size, NULL, 0) || size < 2 || size > capacity) return 0;
    return memchr(buffer, '\0', size) == buffer + size - 1;
}

int read_platform_ecid(uint64_t *ecid) {
    if (!ecid) return 0;
    mach_port_t chosen = IORegistryEntryFromPath(MACH_PORT_NULL, "IODeviceTree:/chosen");
    if (!chosen) return 0;
    int ok = 0;
    CFStringRef key = CFStringCreateWithCString(NULL, "unique-chip-id", kCFStringEncodingASCII);
    if (key) {
        CFTypeRef value = IORegistryEntryCreateCFProperty(chosen, key, NULL, 0);
        if (value) {
            if (CFGetTypeID(value) == CFDataGetTypeID() && CFDataGetLength(value) == 8) {
                const UInt8 *bytes = CFDataGetBytePtr(value);
                uint64_t found = 0;
                if (bytes) {
                    for (unsigned i = 0; i < 8; ++i) found |= (uint64_t)bytes[i] << (8 * i);
                    if (found) { *ecid = found; ok = 1; }
                }
            }
            CFRelease(value);
        }
        CFRelease(key);
    }
    if (IOObjectRelease(chosen) != KERN_SUCCESS) ok = 0;
    return ok;
}

static int media_geometry(struct mounted_volume *volume) {
    CFMutableDictionaryRef matching = IOBSDNameMatching(MACH_PORT_NULL, 0, volume->bsd_name);
    if (!matching) return 0;
    // The matching call consumes the dictionary, including on failure.
    mach_port_t entry = IOServiceGetMatchingService(MACH_PORT_NULL, matching);
    if (!entry) return 0;
    int64_t bytes = 0;
    int ok = 0;
    if (IOObjectConformsTo(entry, "IOMedia") &&
        IORegistryEntryGetRegistryEntryID(entry, &volume->registry_id) == KERN_SUCCESS) {
        CFStringRef size_key = CFStringCreateWithCString(NULL, "Size", kCFStringEncodingASCII);
        if (size_key) {
            CFTypeRef size = IORegistryEntryCreateCFProperty(entry, size_key, NULL, 0);
            if (size) {
                ok = CFGetTypeID(size) == CFNumberGetTypeID() && !CFNumberIsFloatType(size) &&
                     CFNumberGetValue(size, kCFNumberSInt64Type, &bytes) && bytes > 0;
                CFRelease(size);
            }
            CFRelease(size_key);
        }
    }
    kern_return_t released = IOObjectRelease(entry);
    if (!ok || released != KERN_SUCCESS) return 0;
    volume->provider_bytes = (uint64_t)bytes;
    return 1;
}

int read_mounted_volume(const char *path, struct mounted_volume *volume) {
    struct statfs fs;
    if (statfs(path, &fs) != 0) return 0;
    if (!memchr(fs.f_mntonname, '\0', sizeof(fs.f_mntonname)) || strcmp(fs.f_mntonname, path) ||
        !memchr(fs.f_fstypename, '\0', sizeof(fs.f_fstypename)) || strcmp(fs.f_fstypename, "hfs") ||
        strncmp(fs.f_mntfromname, "/dev/", 5)) return 0;
    const char *name = fs.f_mntfromname + 5;
    const char *end = memchr(name, '\0', sizeof(fs.f_mntfromname) - 5);
    if (!end || end == name || (size_t)(end - name) >= sizeof(volume->bsd_name)) return 0;
    memcpy(volume->bsd_name, name, (size_t)(end - name) + 1);
    volume->fsid[0] = fs.f_fsid.val[0];
    volume->fsid[1] = fs.f_fsid.val[1];
    volume->block_bytes = fs.f_bsize;
    volume->blocks = fs.f_blocks;
    volume->free_blocks = fs.f_bfree;
    volume->available_blocks = fs.f_bavail;
    return media_geometry(volume);
}
