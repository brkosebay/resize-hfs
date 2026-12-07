// SPDX-License-Identifier: MIT
#import <UIKit/UIKit.h>
#import "Controller.h"

@interface RHApp : UIResponder <UIApplicationDelegate>
@property(nonatomic, strong) UIWindow *window;
@end
#if TARGET_OS_SIMULATOR
@interface RHScene : UIResponder <UIWindowSceneDelegate>
@property(nonatomic, strong) UIWindow *window;
@end
@implementation RHScene
- (void)scene:(UIScene *)scene willConnectToSession:(UISceneSession *)session options:(UISceneConnectionOptions *)options {
    self.window = [[UIWindow alloc] initWithWindowScene:(UIWindowScene *)scene];
    self.window.rootViewController = [RHController new];
    [self.window makeKeyAndVisible];
}
@end
#endif
@implementation RHApp
- (BOOL)application:(UIApplication *)app didFinishLaunchingWithOptions:(NSDictionary *)options {
#if !TARGET_OS_SIMULATOR
    self.window = [[UIWindow alloc] initWithFrame:[[UIScreen mainScreen] bounds]];
    self.window.rootViewController = [RHController new];
    [self.window makeKeyAndVisible];
#endif
    return YES;
}
- (BOOL)application:(UIApplication *)app openURL:(NSURL *)url options:(NSDictionary *)options {
    return [url.scheme isEqual:@"resize-hfs"] && [url.host isEqual:@"open"] &&
        !url.path.length && !url.query && !url.fragment;
}
#if TARGET_OS_SIMULATOR
- (UISceneConfiguration *)application:(UIApplication *)app configurationForConnectingSceneSession:(UISceneSession *)session
                              options:(UISceneConnectionOptions *)options {
    UISceneConfiguration *config = [[UISceneConfiguration alloc] initWithName:@"Storage" sessionRole:session.role];
    config.delegateClass = [RHScene class];
    return config;
}
#endif
@end
int main(int argc, char **argv) {
    @autoreleasepool { return UIApplicationMain(argc, argv, nil, NSStringFromClass([RHApp class])); }
}
