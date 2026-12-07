// SPDX-License-Identifier: MIT
#import "Storage.h"

// Compiled exclusively for the simulator and host workflow tests.
@interface RHFixtureService : NSObject
+ (NSData *)read:(NSString *)command error:(NSError **)error;
+ (NSDictionary *)start:(RHPlan *)plan error:(NSError **)error;
+ (NSDictionary *)stop:(NSString *)identifier error:(NSError **)error;
@end
