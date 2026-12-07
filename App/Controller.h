// SPDX-License-Identifier: MIT
#import <UIKit/UIKit.h>
@class RHService;
@interface RHController : UIViewController <UITextFieldDelegate>
- (instancetype)initWithService:(RHService *)service;
@end
