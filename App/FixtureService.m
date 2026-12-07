// SPDX-License-Identifier: MIT
#import "FixtureService.h"
#include <arpa/inet.h>
#if !RH_USE_FIXTURE
#error Fixture operations are excluded from the device build.
#endif

@implementation RHFixtureService

+ (NSString *)path {
#ifdef RH_UI_TEST
    NSString *dir = NSProcessInfo.processInfo.environment[@"RH_TEST_OUTPUT"];
    if (dir.length) return [dir stringByAppendingPathComponent:@"fixture.plist"];
#endif
    return [NSHomeDirectory() stringByAppendingPathComponent:@"Documents/resize-hfs-fixture.plist"];
}

+ (NSMutableDictionary *)state:(NSError **)error {
    NSString *path = self.path;
    if ([[NSFileManager defaultManager] fileExistsAtPath:path]) {
        NSMutableDictionary *saved = [NSMutableDictionary dictionaryWithContentsOfFile:path];
        if (!saved && error) *error = RHError(@"Could not read the saved fixture operation.");
        return saved;
    }
    NSString *sample = [[NSProcessInfo processInfo] environment][@"RH_FIXTURE"] ?: @"p105-40gib";
    NSSet *allowed = [NSSet setWithObjects:@"p105-40gib", @"p105-released", @"p105-allocated", nil];
    if (![allowed containsObject:sample]) sample = @"p105-40gib";
    NSString *dir = [[[NSBundle mainBundle] resourcePath] stringByAppendingPathComponent:sample];
    NSData *table = [NSData dataWithContentsOfFile:[dir stringByAppendingPathComponent:@"lwvm-primary.bin"]];
    NSData *hfs = [NSData dataWithContentsOfFile:[dir stringByAppendingPathComponent:@"hfs-primary.bin"]];
    if (table.length != LAYOUT_HEADER || hfs.length != 512) {
        if (error) *error = RHError(@"The simulator bundle is missing its P105 fixture.");
        return nil;
    }
    // Start the default walkthrough before shrink. Released and allocated bundles start at 40 GiB.
    uint64_t fs = [sample isEqual:@"p105-40gib"] ? 60701716480ULL : 40ULL << 30;
    return [@{@"table":table, @"hfs":hfs, @"fs":@(fs), @"used":@(20ULL << 30),
              @"state":@"no_request", @"id":@"", @"ack":@NO} mutableCopy];
}

+ (BOOL)save:(NSDictionary *)s error:(NSError **)error {
    if ([s writeToFile:self.path atomically:YES]) return YES;
    if (error) *error = RHError(@"Could not save the fixture operation.");
    return NO;
}

+ (NSDictionary *)report:(NSDictionary *)s {
    return @{@"schemaVersion":@1, @"scope":@"fixture", @"planID":s[@"id"], @"state":s[@"state"], @"acknowledged":s[@"ack"],
             @"workerPID":@0, @"observedBytes":s[@"fs"], @"targetBytes":s[@"target"] ?: @0,
             @"beforeBytes":s[@"before"] ?: @0, @"recordTime":s[@"started"] ?: @0,
             @"canStop":@([s[@"state"] isEqual:@"running"] &&
                    [s[@"fs"] unsignedLongLongValue] > [s[@"target"] unsignedLongLongValue] + (4ULL << 30)),
             @"stopRequested":s[@"stop"] ?: @NO};
}

+ (NSDictionary *)start:(RHPlan *)p error:(NSError **)error {
    @synchronized(self) {
        NSMutableDictionary *s = [self state:error];
        if (!s) return nil;
        if ([s[@"id"] isEqual:p.identifier]) return [self report:s];
        NSData *before = [NSData dataWithBytes:p.before->disk.header length:LAYOUT_HEADER];
        if ((! [s[@"state"] isEqual:@"no_request"] && ![s[@"ack"] boolValue]) ||
            ![s[@"table"] isEqual:before] || [s[@"fs"] unsignedLongLongValue] != p.before.filesystem) {
            if (error) *error = RHError(@"The fixture changed since review. Refresh storage.");
            return nil;
        }
        s[@"ack"] = @NO;
        s[@"stop"] = @NO;
        s[@"before"] = s[@"fs"];
        s[@"target"] = @(p->layout.target);
        s[@"beforeFree"] = @(p.before->disk.free_bytes);
        s[@"after"] = [NSData dataWithBytes:p->layout.after.header length:LAYOUT_HEADER];
        s[@"id"] = p.identifier;
        s[@"state"] = @"running";
        s[@"started"] = s[@"tick"] = @([NSDate date].timeIntervalSince1970);
        // When growing beyond the provider the expanded header must be present first.
        if (p->layout.target > p.before.provider) s[@"table"] = s[@"after"];
        return [self save:s error:error] ? [self report:s] : nil;
    }
}

+ (NSDictionary *)stop:(NSString *)identifier error:(NSError **)error {
    @synchronized(self) {
        NSMutableDictionary *s = [self state:error];
        if (!s) return nil;
        if (![s[@"id"] isEqual:identifier] || ![[self report:s][@"canStop"] boolValue]) {
            if (error) *error = RHError(@"This step must finish before storage can be checked.");
            return nil;
        }
        s[@"stop"] = @YES;
        return [self save:s error:error] ? [self report:s] : nil;
    }
}

+ (NSDictionary *)advance:(NSMutableDictionary *)s error:(NSError **)error {
    NSTimeInterval now = [NSDate date].timeIntervalSince1970;
    BOOL running = [s[@"state"] isEqual:@"running"];
    if ((!running && ![s[@"state"] isEqual:@"kernel_returned"]) || now - [s[@"tick"] doubleValue] < 1)
        return [self report:s];
    uint64_t fs = [s[@"fs"] unsignedLongLongValue], target = [s[@"target"] unsignedLongLongValue];
    if (running) {
        uint64_t step = 4ULL << 30;
        s[@"fs"] = @(fs > target && fs-target > step ? fs - step : target);
        if ([s[@"fs"] unsignedLongLongValue] == target) s[@"state"] = @"kernel_returned";
        else if ([s[@"stop"] boolValue]) s[@"state"] = @"stopped";
    } else {
        s[@"table"] = s[@"after"];
        s[@"state"] = @"mounted_resize_verified";
    }
    s[@"tick"] = @(now);
    return [self save:s error:error] ? [self report:s] : nil;
}

+ (NSData *)read:(NSString *)command error:(NSError **)error {
    @synchronized(self) {
        NSMutableDictionary *s = [self state:error];
        if (!s) return nil;
        struct layout disk;
        NSData *table = s[@"table"];
        if (table.length != LAYOUT_HEADER || layout_read(table.bytes, table.bytes, &disk)) {
            if (error) *error = RHError(@"Invalid simulator partition table.");
            return nil;
        }
        uint64_t fs = [s[@"fs"] unsignedLongLongValue], used = [s[@"used"] unsignedLongLongValue];
        uint64_t provider = disk.parts[disk.data].end - disk.parts[disk.data].begin;
        if (fs < used || fs > provider) {
            if (error) *error = RHError(@"Invalid fixture filesystem geometry.");
            return nil;
        }
        uint64_t freeBytes = fs - used;
        uint64_t available = freeBytes - MIN(freeBytes, 1ULL << 30);
        NSDictionary *result = nil;
        if ([command isEqual:@"headers"]) {
            NSMutableData *h = [s[@"hfs"] mutableCopy];
            if (h.length != 512) {
                if (error) *error = RHError(@"Invalid fixture HFS header.");
                return nil;
            }
            uint32_t words[] = {htonl((uint32_t)(fs/4096)), htonl((uint32_t)(freeBytes/4096))};
            [h replaceBytesInRange:NSMakeRange(44, 8) withBytes:words];
            NSMutableData *bundle = [table mutableCopy];
            [bundle appendData:table];
            for (int i = 0; i < 3; ++i) [bundle appendData:h];
            return bundle;
        }
        if ([command isEqual:@"identity"]) result = @{
            @"schemaVersion":@1, @"scope":@"device_identity", @"productType":@"iPad2,5",
            @"buildVersion":@"13G36", @"ecid":@"0x123456789abc"};
        else if ([command isEqual:@"inspect"]) result = @{
            @"schemaVersion":@1, @"productType":@"iPad2,5", @"buildVersion":@"13G36",
            @"system":@{@"providerBytes":@(disk.parts[0].end - disk.parts[0].begin)},
            @"data":@{@"bsdName":@"disk0s1s2", @"filesystemBytes":@(fs), @"filesystemFreeBytes":@(freeBytes),
                      @"filesystemAvailableBytes":@(available), @"providerBytes":@(provider), @"blockBytes":@4096}};
        else if ([command isEqual:@"plan"]) result = @{@"schemaVersion":@1, @"targetBytes":@(40ULL << 30)};
        else if ([command isEqual:@"status"]) result = [self advance:s error:error];
        else {
            NSArray *words = [command componentsSeparatedByString:@" "];
            if (words.count != 2 || ![words[1] isEqual:s[@"id"]] ||
                (![s[@"state"] isEqual:@"mounted_resize_verified"] && ![s[@"state"] isEqual:@"stopped"])) {
                if (error) *error = RHError(@"The fixture has no verified result for that operation.");
                return nil;
            }
            if ([words[0] isEqual:@"verify"] || [words[0] isEqual:@"result"]) {
                BOOL stopped = [s[@"state"] isEqual:@"stopped"];
                if (!stopped && (![s[@"table"] isEqual:s[@"after"]] || ![s[@"fs"] isEqual:s[@"target"]])) {
                    if (error) *error = RHError(@"The fixture readback differs from the plan.");
                    return nil;
                }
                uint64_t oldFree = [s[@"beforeFree"] unsignedLongLongValue];
                result = @{@"schemaVersion":@1, @"planID":s[@"id"], @"scope":@"fixture_headers",
                           @"filesystemBytes":@(fs), @"providerBytes":@(provider), @"orchardBytes":@(disk.orchard_bytes),
                           @"newlyReleasedBytes":@(disk.free_bytes > oldFree ? disk.free_bytes - oldFree : 0)};
            } else if ([words[0] isEqual:@"done"]) {
                s[@"ack"] = @YES;
                if ([self save:s error:error]) result = [self report:s];
            }
        }
        return result ? [NSJSONSerialization dataWithJSONObject:result options:0 error:error] : nil;
    }
}
@end
