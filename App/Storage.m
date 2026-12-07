// SPDX-License-Identifier: MIT
#import "Storage.h"
#import "../device/ios9/data_resize.h"
#import <CommonCrypto/CommonDigest.h>
#import <TargetConditionals.h>
#include <arpa/inet.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>
#if RH_USE_FIXTURE
#import "FixtureService.h"
#endif

@implementation RHStorage
- (uint64_t)minimumFilesystemSize {
    uint64_t floor = hfs_space_floor(self.filesystem,self.availableBytes.unsignedLongLongValue,self.block);
    if (self.isP105Profile) floor = MAX(floor,P105_TARGET_BYTES);
    return MAX(floor,[self.nativePlan[@"minimumTargetBytes"] unsignedLongLongValue]);
}
- (BOOL)isP105Profile {
    return self.hasTable && [self.model isEqual:@"iPad2,5"] && [self.build isEqual:@"13G36"] &&
        disk.media == P105_MEDIA_BYTES && disk.data == 1 && self.system == P105_SYSTEM_BYTES &&
        self.block == P105_BLOCK && self.protectedVolume && self.journaled && [self.format isEqual:@"HFSX"];
}
@end
@implementation RHPlan
@end

NSError *RHError(NSString *message) {
    return [NSError errorWithDomain:@"ResizeHFS" code:1 userInfo:@{NSLocalizedDescriptionKey:message}];
}

NSString *const RHConnectionErrorDomain = @"ResizeHFS.StorageConnection";

static id fail(NSError **error, NSString *message) {
    if (error) *error = RHError(message);
    return nil;
}

#if !RH_USE_FIXTURE
static NSData *connectionFailure(NSError **error) {
    if (error) *error = [NSError errorWithDomain:RHConnectionErrorDomain code:1 userInfo:@{
        NSLocalizedDescriptionKey:@"The local storage helper could not be reached. Check the Resize HFS package on this device."}];
    return nil;
}
static NSData *call(NSString *command, NSError **error) {
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return connectionFailure(error);
    struct sockaddr_un addr = {.sun_family = AF_UNIX, .sun_path = "/var/run/resize-hfs.sock"};
    addr.sun_len = sizeof(addr);
    struct timeval timeout = {.tv_sec = 12};
    int on = 1;
    BOOL ok = !setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, sizeof(on)) &&
        !setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) &&
        !setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) &&
        !connect(fd, (struct sockaddr *)&addr, sizeof(addr));
    NSData *request = [[command stringByAppendingString:@"\n"] dataUsingEncoding:NSUTF8StringEncoding];
    const unsigned char *p = request.bytes;
    size_t sent = 0;
    while (ok && sent < request.length) {
        ssize_t n = write(fd, p + sent, request.length - sent);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) ok = NO;
        else sent += (size_t)n;
    }
    if (ok) ok = !shutdown(fd, SHUT_WR);
    NSMutableData *reply = [NSMutableData data];
    unsigned char buf[4096];
    while (ok) {
        ssize_t n = read(fd, buf, sizeof(buf));
        if (n < 0 && errno == EINTR) continue;
        if (!n) break;
        if (n < 0 || reply.length + (NSUInteger)n > 32768) { ok = NO; break; }
        [reply appendBytes:buf length:(NSUInteger)n];
    }
    close(fd);
    if (!ok || !reply.length) return connectionFailure(error);
    return reply;
}
#endif

static NSString *diagnostic(NSData *data) {
    if (data.length > 2048) return @"The storage helper returned an incomplete response.";
    NSString *s = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    return s.length ? [s stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] :
        @"The storage helper returned unreadable data.";
}

static NSString *digest(NSData *data) {
    unsigned char bytes[CC_SHA256_DIGEST_LENGTH];
    if (!data || data.length > UINT32_MAX || !CC_SHA256(data.bytes, (CC_LONG)data.length, bytes)) return nil;
    char text[CC_SHA256_DIGEST_LENGTH * 2 + 1];
    for (unsigned i = 0; i < CC_SHA256_DIGEST_LENGTH; ++i) snprintf(text + i * 2, 3, "%02x",bytes[i]);
    return [NSString stringWithUTF8String:text];
}

static NSString *recoveryPlanID(NSDictionary *ticket) {
    if (![ticket isKindOfClass:[NSDictionary class]] ||
        ![ticket[@"before"] isKindOfClass:[NSString class]] ||
        ![ticket[@"after"] isKindOfClass:[NSString class]] ||
        ![ticket[@"volumeIdentity"] isKindOfClass:[NSString class]] ||
        ![ticket[@"filesystemBytes"] isKindOfClass:[NSNumber class]] ||
        ![ticket[@"targetBytes"] isKindOfClass:[NSNumber class]]) return nil;
    NSData *before = [[NSData alloc] initWithBase64EncodedString:ticket[@"before"] options:0];
    NSData *after = [[NSData alloc] initWithBase64EncodedString:ticket[@"after"] options:0];
    NSData *identity = [[NSData alloc] initWithBase64EncodedString:ticket[@"volumeIdentity"] options:0];
    if (before.length != 4096 || after.length != 4096 || identity.length != 12) return nil;
    static const unsigned char prefix[] = "resize-hfs/recovery/1";
    NSMutableData *binding = [NSMutableData dataWithBytes:prefix length:sizeof(prefix)];
    [binding appendData:before]; [binding appendData:after]; [binding appendData:identity];
    uint64_t sizes[] = {CFSwapInt64HostToBig([ticket[@"filesystemBytes"] unsignedLongLongValue]),
                        CFSwapInt64HostToBig([ticket[@"targetBytes"] unsignedLongLongValue])};
    [binding appendBytes:sizes length:sizeof(sizes)];
    return digest(binding);
}

@implementation RHService
- (NSData *)read:(NSString *)command error:(NSError **)error {
#if RH_USE_FIXTURE
    return [RHFixtureService read:command error:error];
#else
    if ([command isEqual:@"headers"]) return call(@"layout-headers", error);
    if ([command isEqual:@"inspect"] || [command isEqual:@"identity"]) return call(command, error);
    if ([command isEqual:@"plan"]) command = @"plan 42949672960";
    return call([@"session " stringByAppendingString:command], error);
#endif
}

- (NSDictionary *)json:(NSString *)command error:(NSError **)error {
    NSData *data = [self read:command error:error];
    if (!data) return nil;
    id json = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    if (![json isKindOfClass:[NSDictionary class]] || ![json[@"schemaVersion"] isEqual:@1])
        return fail(error, diagnostic(data));
    return json;
}

- (RHStorage *)inspect:(NSError **)error {
    NSDictionary *r = [self json:@"inspect" error:error];
    if (!r) return nil;
    NSDictionary *d = r[@"data"];
    RHStorage *s = [RHStorage new];
    s.model = r[@"productType"];
    s.build = r[@"buildVersion"];
    s.bsd = d[@"bsdName"];
    s.format = @"HFS";
    s.filesystem = [d[@"filesystemBytes"] unsignedLongLongValue];
    s.freeBytes = [d[@"filesystemFreeBytes"] unsignedLongLongValue];
    s.availableBytes = d[@"filesystemAvailableBytes"];
    s.provider = [d[@"providerBytes"] unsignedLongLongValue];
    s.system = [r[@"system"][@"providerBytes"] unsignedLongLongValue];
    s.block = [d[@"blockBytes"] unsignedIntValue];
    if (!s.filesystem || s.freeBytes > s.filesystem || s.filesystem > s.provider || !s.block ||
        (s.availableBytes && (![s.availableBytes isKindOfClass:[NSNumber class]] ||
                              s.availableBytes.unsignedLongLongValue > s.freeBytes)))
        return fail(error, @"The mounted Data sizes disagree. Inspect the device again.");

    NSError *detail = nil;
    NSData *raw = [self read:@"headers" error:&detail];
    if (!raw && [detail.domain isEqual:RHConnectionErrorDomain]) {
        if (error) *error = detail;
        return nil;
    }
    if (raw.length != 9728) { s.issue = detail.localizedDescription ?: diagnostic(raw); return s; }
    const uint8_t *p = raw.bytes;
    const char *issue = layout_read(p, p+4096, &s->disk);
    if (issue) { s.issue = [NSString stringWithUTF8String:issue]; return s; }
    const struct partition *data = &s->disk.parts[s->disk.data];
    const uint8_t *h = p + 8192;
    uint32_t fields[3];
    memcpy(fields, h+40, sizeof(fields));
    uint32_t block = ntohl(fields[0]);
    uint64_t size = (uint64_t)block * ntohl(fields[1]);
    if (size != s.filesystem || data->end - data->begin != s.provider || block != s.block ||
        (memcmp(h, "HX\0\5", 4) && memcmp(h, "H+\0\4", 4)))
        { s.issue = @"The filesystem or its provider changed. Refresh storage."; return s; }
    for (unsigned i = 1; i <= 2; ++i) {
        const uint8_t *other = h + 512*i;
        BOOL match = !memcmp(h, other, 4) && !memcmp(h+16, other+16, 4) &&
            !memcmp(h+40, other+40, 8) && !memcmp(h+104, other+104, 8);
        if (i == 2) s.providerEndMatches = match;
        if (!match && (i == 1 || s.filesystem == s.provider)) {
            s.issue = @"The HFS header copies disagree."; return s;
        }
    }
    s.format = h[1] == 'X' ? @"HFSX" : @"HFS+";
    s.journaled = (h[6] & 0x20) != 0;
    s.protectedVolume = (h[4] & 0x40) != 0;
    NSMutableData *identity = [NSMutableData dataWithBytes:h + 16 length:4];
    [identity appendBytes:h + 104 length:8];
    s.volumeIdentity = identity;
    s.hasTable = YES;
    s.nativePlan = [self json:@"plan" error:&detail];
#if !RH_USE_FIXTURE
    if (!s.nativePlan && ![detail.domain isEqual:RHConnectionErrorDomain] && s.isP105Profile && !s.providerEndMatches)
        s.nativePlan = [self json:[NSString stringWithFormat:@"plan %llu",(unsigned long long)s.provider] error:&detail];
#endif
    if (!s.nativePlan && [detail.domain isEqual:RHConnectionErrorDomain]) {
        if (error) *error = detail;
        return nil;
    }
    if (!s.nativePlan) s.issue = detail.localizedDescription;
    return s;
}

- (RHPlan *)planOn:(RHStorage *)s bytes:(uint64_t)bytes space:(enum space_choice)space
           replace:(BOOL)replace error:(NSError **)error {
    if (!s.hasTable) return fail(error, s.issue ?: @"Inspect the LwVM table before choosing a size.");
    if (s.isP105Profile && (bytes < P105_TARGET_BYTES || bytes > P105_DATA_BYTES))
        return fail(error, @"Choose a target from 40 GiB through 60,701,716,480 bytes for this iPad.");
    if (bytes < s.filesystem && bytes < s.minimumFilesystemSize) {
        if (!s.availableBytes) return fail(error, @"The mounted helper must report available HFS blocks before shrinking.");
        return fail(error, [NSString stringWithFormat:@"HFS needs at least %llu bytes with its current reserve.",
                            (unsigned long long)s.minimumFilesystemSize]);
    }
    unsigned char linuxID[16];
    [[NSUUID UUID] getUUIDBytes:linuxID];
    RHPlan *p = [RHPlan new];
    const char *why = layout_plan(&s->disk, s.filesystem, s.filesystem - s.freeBytes, s.block,
                                  bytes, space, replace, linuxID, &p->layout);
    if (why) return fail(error, [NSString stringWithUTF8String:why]);
    p.before = s;
    p.space = space;
    p.requested = bytes;
    p.replace = replace;
    BOOL changedTable = memcmp(s->disk.header, p->layout.after.header, LAYOUT_HEADER) != 0;
    if (!changedTable && p->layout.target == s.filesystem) p.limit = @"Choose a different size or partition layout.";
#if RH_USE_FIXTURE
    p.identifier = [[NSUUID UUID] UUIDString];
    p.canApply = !p.limit;
#else
    p.needsRecovery = changedTable && s.isP105Profile;
    if (!p.limit && changedTable) p.limit = p.needsRecovery
        ? @"The partition change runs in recovery with System and Data unmounted."
        : @"Partition updates require a supported recovery profile.";
    if (!p.limit && !s.nativePlan) p.limit = s.issue ?: @"The helper could not check this device profile.";
#endif
    return p;
}

- (NSURL *)recoveryURL {
    NSURL *base = [[[NSFileManager defaultManager] URLsForDirectory:NSApplicationSupportDirectory
                                                          inDomains:NSUserDomainMask] firstObject];
    return [[base URLByAppendingPathComponent:@"ResizeHFS" isDirectory:YES]
            URLByAppendingPathComponent:@"ResizeHFS-Recovery.json"];
}

- (NSURL *)recoveryExportURL {
    return [[[self recoveryURL] URLByDeletingLastPathComponent] URLByAppendingPathComponent:@"USBExport.json"];
}

- (BOOL)queueRecoveryExport:(NSError **)error {
    NSData *plan = [NSData dataWithContentsOfURL:[self recoveryURL] options:0 error:error];
    if (!plan) return NO;
    if (!plan.length || plan.length > 32768) {
        if (error) *error = RHError(@"Prepare a valid recovery plan first.");
        return NO;
    }
    id ticket = [NSJSONSerialization JSONObjectWithData:plan options:0 error:error];
    NSDictionary *identity = [self json:@"identity" error:error];
    if (![ticket isKindOfClass:[NSDictionary class]] || !identity ||
        ![ticket[@"kind"] isEqual:@"resize-hfs.recovery.v1"] ||
        ![ticket[@"product"] isEqual:identity[@"productType"]] ||
        ![ticket[@"build"] isEqual:identity[@"buildVersion"]] ||
        ![ticket[@"targetBytes"] isKindOfClass:[NSNumber class]] ||
        ![identity[@"ecid"] isKindOfClass:[NSString class]]) {
        if (error) *error = RHError(@"The recovery plan does not match this iPad.");
        return NO;
    }
    NSDictionary *request = @{
        @"kind": @"resize-hfs.usb-export.v1",
        @"schemaVersion": @1,
        @"requestID": [[[NSUUID UUID] UUIDString] lowercaseString],
        @"product": ticket[@"product"],
        @"build": ticket[@"build"],
        @"ecid": identity[@"ecid"],
        @"targetBytes": ticket[@"targetBytes"],
        @"plan": [plan base64EncodedStringWithOptions:0]
    };
    NSData *data = [NSJSONSerialization dataWithJSONObject:request options:0 error:error];
    return data && [data writeToURL:[self recoveryExportURL]
        options:NSDataWritingAtomic | NSDataWritingFileProtectionCompleteUntilFirstUserAuthentication error:error];
}

- (NSString *)recoveryExportStatus {
    NSData *data = [NSData dataWithContentsOfURL:[self recoveryExportURL]];
    if (!data.length || data.length > 49152) return nil;
    id request = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    if (![request isKindOfClass:[NSDictionary class]] ||
        ![request[@"kind"] isEqual:@"resize-hfs.usb-export.v1"] ||
        ![request[@"schemaVersion"] isEqual:@1] ||
        ![request[@"requestID"] isKindOfClass:[NSString class]] ||
        ![request[@"product"] isKindOfClass:[NSString class]] ||
        ![request[@"build"] isKindOfClass:[NSString class]] ||
        ![request[@"ecid"] isKindOfClass:[NSString class]] ||
        ![request[@"targetBytes"] isKindOfClass:[NSNumber class]]) return nil;
    NSData *plan = [NSData dataWithContentsOfURL:[self recoveryURL]];
    if (![request[@"plan"] isEqual:[plan base64EncodedStringWithOptions:0]]) return nil;
    id ticket = [NSJSONSerialization JSONObjectWithData:plan options:0 error:NULL];
    if (![ticket isKindOfClass:[NSDictionary class]] ||
        ![request[@"product"] isEqual:ticket[@"product"]] ||
        ![request[@"build"] isEqual:ticket[@"build"]] ||
        ![request[@"targetBytes"] isEqual:ticket[@"targetBytes"]]) return nil;

    NSData *receipt = [NSData dataWithContentsOfFile:@"/var/run/resize-hfs-recovery-export.json"];
    if (receipt.length && receipt.length <= 4096) {
        id result = [NSJSONSerialization JSONObjectWithData:receipt options:0 error:NULL];
        NSString *ticketSHA256 = digest(plan), *planID = recoveryPlanID(ticket);
        if ([result isKindOfClass:[NSDictionary class]] &&
            [result[@"kind"] isEqual:@"resize-hfs.usb-export-receipt.v1"] &&
            [result[@"schemaVersion"] isEqual:@1] &&
            [request[@"requestID"] isEqual:result[@"requestID"]] &&
            [request[@"ecid"] isEqual:result[@"ecid"]] &&
            [ticketSHA256 isEqual:result[@"ticketSHA256"]] &&
            [planID isEqual:result[@"recoveryPlanID"]] &&
            [result[@"path"] isKindOfClass:[NSString class]])
            return [NSString stringWithFormat:@"Copied to the Mac\n%@", result[@"path"]];
    }
    return @"Waiting for the Mac over USB. Run python3 host/ipad.py login on the Mac to start the receiver.";
}

- (NSURL *)saveRecoveryPlan:(RHPlan *)p error:(NSError **)error {
    if (!p.needsRecovery) return fail(error, @"Review a partition change first.");
    // Refresh the layout before handing the proposed bytes to the offline checker.
    RHStorage *live = [self inspect:error];
    if (!live) return nil;
    if (!live.hasTable || memcmp(live->disk.header,p.before->disk.header,LAYOUT_HEADER) ||
        live.filesystem != p.before.filesystem || ![live.volumeIdentity isEqual:p.before.volumeIdentity])
        return fail(error, @"Storage changed. Review the partition plan again.");
    if (p->layout.target < live.filesystem && p->layout.target < live.minimumFilesystemSize)
        return fail(error, @"Available HFS space changed. Review the partition plan again.");
    NSData *before = [NSData dataWithBytes:live->disk.header length:LAYOUT_HEADER];
    NSData *after = [NSData dataWithBytes:p->layout.after.header length:LAYOUT_HEADER];
    NSDictionary *ticket = @{@"kind":@"resize-hfs.recovery.v1", @"product":live.model, @"build":live.build,
        @"before":[before base64EncodedStringWithOptions:0], @"after":[after base64EncodedStringWithOptions:0],
        @"volumeIdentity":[live.volumeIdentity base64EncodedStringWithOptions:0],
        @"filesystemBytes":@(live.filesystem), @"usedBytes":@(live.filesystem-live.freeBytes),
        @"blockBytes":@(live.block), @"requestedBytes":@(p.requested), @"targetBytes":@(p->layout.target),
        @"space":p.space == CREATE_LINUX ? @"linux" : @"free", @"replaceFollowing":@(p.replace)};
    NSURL *url = [self recoveryURL];
    if (![[NSFileManager defaultManager] createDirectoryAtURL:[url URLByDeletingLastPathComponent]
        withIntermediateDirectories:YES attributes:@{NSFilePosixPermissions:@0700} error:error]) return nil;
    NSData *json = [NSJSONSerialization dataWithJSONObject:ticket options:NSJSONWritingPrettyPrinted error:error];
    return [json writeToURL:url options:NSDataWritingAtomic | NSDataWritingFileProtectionCompleteUntilFirstUserAuthentication
                      error:error] ? url : nil;
}

- (RHPlan *)review:(RHPlan *)p error:(NSError **)error {
#if !RH_USE_FIXTURE
    if (p.limit) return p;
    NSString *command = [NSString stringWithFormat:@"plan %llu", (unsigned long long)p->layout.target];
    NSDictionary *native = [self json:command error:error];
    if (!native) return nil;
    if (![native[@"layoutID"] isEqual:p.before.nativePlan[@"layoutID"]] ||
        [native[@"filesystemBytes"] unsignedLongLongValue] != p.before.filesystem ||
        [native[@"providerBytes"] unsignedLongLongValue] != p.before.provider ||
        [native[@"targetBytes"] unsignedLongLongValue] != p->layout.target) {
        return fail(error, @"The storage layout changed during review. Refresh storage.");
    }
    p.identifier = native[@"planID"];
    p.canApply = [native[@"applyAvailable"] boolValue] && p.identifier.length == 64;
    if (!p.canApply) p.limit = native[@"reason"] ?: @"The helper declined this change.";
#endif
    return p;
}

- (NSDictionary *)status:(NSError **)error { return [self json:@"status" error:error]; }

- (NSDictionary *)start:(RHPlan *)plan error:(NSError **)error {
    if (!plan.canApply) return fail(error, plan.limit ?: @"Review a supported change first.");
#if RH_USE_FIXTURE
    return [RHFixtureService start:plan error:error];
#else
    return [self json:[NSString stringWithFormat:@"start %llu %@", (unsigned long long)plan->layout.target,
                       plan.identifier] error:error];
#endif
}
- (NSDictionary *)verify:(NSString *)identifier error:(NSError **)error {
    return [self json:[@"result " stringByAppendingString:identifier] error:error];
}
- (NSDictionary *)done:(NSString *)identifier error:(NSError **)error {
    return [self json:[@"done " stringByAppendingString:identifier] error:error];
}
- (NSDictionary *)stop:(NSString *)identifier error:(NSError **)error {
#if RH_USE_FIXTURE
    return [RHFixtureService stop:identifier error:error];
#else
    return [self json:[@"stop " stringByAppendingString:identifier] error:error];
#endif
}
@end
