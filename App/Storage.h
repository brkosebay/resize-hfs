// SPDX-License-Identifier: MIT
#import <Foundation/Foundation.h>
#import "../device/ios9/layout.h"
#import <TargetConditionals.h>
#if TARGET_OS_SIMULATOR || (TARGET_OS_MACCATALYST && defined(RH_UI_TEST))
#define RH_USE_FIXTURE 1
#else
#define RH_USE_FIXTURE 0
#endif

@interface RHStorage : NSObject {
@public
    struct layout disk;
}
@property(nonatomic, copy) NSString *model, *build, *bsd, *format, *issue;
@property(nonatomic) uint64_t filesystem, freeBytes, provider, system;
@property(nonatomic, copy) NSNumber *availableBytes;
@property(nonatomic, readonly) uint64_t minimumFilesystemSize;
@property(nonatomic) uint32_t block;
@property(nonatomic) BOOL hasTable, journaled, protectedVolume, providerEndMatches;
@property(nonatomic, readonly) BOOL isP105Profile;
@property(nonatomic, copy) NSDictionary *nativePlan;
@property(nonatomic, copy) NSData *volumeIdentity;
@end

@interface RHPlan : NSObject {
@public
    struct layout_plan layout;
}
@property(nonatomic, strong) RHStorage *before;
@property(nonatomic) enum space_choice space;
@property(nonatomic) BOOL replace, canApply, needsRecovery;
@property(nonatomic) uint64_t requested;
@property(nonatomic, copy) NSString *identifier, *limit;
@end

// Synchronous helper calls run off the UIKit thread. The plan builder only reads memory.
@interface RHService : NSObject
- (RHStorage *)inspect:(NSError **)error;
- (RHPlan *)planOn:(RHStorage *)storage bytes:(uint64_t)bytes space:(enum space_choice)space
           replace:(BOOL)replace error:(NSError **)error;
- (NSDictionary *)status:(NSError **)error;
- (RHPlan *)review:(RHPlan *)plan error:(NSError **)error;
- (NSURL *)saveRecoveryPlan:(RHPlan *)plan error:(NSError **)error;
- (NSURL *)recoveryURL;
- (BOOL)queueRecoveryExport:(NSError **)error;
- (NSString *)recoveryExportStatus;
- (NSDictionary *)start:(RHPlan *)plan error:(NSError **)error;
- (NSDictionary *)verify:(NSString *)identifier error:(NSError **)error;
- (NSDictionary *)done:(NSString *)identifier error:(NSError **)error;
- (NSDictionary *)stop:(NSString *)identifier error:(NSError **)error;
@end

NSError *RHError(NSString *message);
extern NSString *const RHConnectionErrorDomain;
