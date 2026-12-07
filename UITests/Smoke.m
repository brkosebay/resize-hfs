// SPDX-License-Identifier: MIT
// Exercise the same UIKit controller on macOS via Catalyst, using only synthetic headers.
#import <UIKit/UIKit.h>
#import "../App/Controller.h"
#import "../App/Views.h"
#include <zlib.h>

@interface RHController (TestConfirmation)
- (void)submit;
@end

@interface WalkthroughService : RHService
@property(atomic) BOOL disconnected;
@property(atomic) unsigned starts;
@end
@implementation WalkthroughService
- (NSDictionary *)status:(NSError **)error {
    if (!self.disconnected) return [super status:error];
    if (error) *error = [NSError errorWithDomain:RHConnectionErrorDomain code:1 userInfo:@{
        NSLocalizedDescriptionKey:@"Fixture transport disconnected."}];
    return nil;
}
- (NSDictionary *)start:(RHPlan *)plan error:(NSError **)error {
    self.starts = self.starts + 1;
    return [super start:plan error:error];
}
@end

static UIView *findView(UIView *root, Class cls, NSString *label) {
    if ([root isKindOfClass:cls]) {
        NSString *text = root.accessibilityLabel;
        if ([root isKindOfClass:[UILabel class]]) text = ((UILabel *)root).text;
        if ([root isKindOfClass:[UIButton class]]) text = ((UIButton *)root).currentTitle;
        if ([text isEqual:label]) return root;
    }
    for (UIView *v in root.subviews) {
        UIView *found = findView(v, cls, label);
        if (found) return found;
    }
    return nil;
}

static void failCheck(int line) {
    fprintf(stderr, "UIKit walkthrough failed at Smoke.m line %d\n", line);
    exit(2);
}

static void checkMapOrder(RHStorage *storage) {
    struct layout disk = storage->disk;
    unsigned char *h = disk.header;
    // Exchange 15 System slots with 15 Data slots. The total owned by each stays identical.
    for (unsigned i = 0; i < 15; ++i) {
        unsigned char *system = h + 0x800 + (5+i)*2, *data = h + 0x800 + (101+i)*2;
        unsigned char pair[2];
        memcpy(pair,system,2); memcpy(system,data,2); memcpy(data,pair,2);
    }
    memset(h+44,0,4);
    uint32_t crc = (uint32_t)crc32(0,h,LAYOUT_HEADER);
    memcpy(h+44,&crc,4);
    struct layout checked;
    if (layout_read(h,h,&checked) || layout_chunk_owner(&checked,6) != 1 ||
        layout_chunk_owner(&checked,102) != 0) failCheck(__LINE__);
    enum { width = 2048, height = 18 };
    NSMutableData *rgba = [NSMutableData dataWithLength:width*height*4];
    CGColorSpaceRef space = CGColorSpaceCreateDeviceRGB();
    CGContextRef context = CGBitmapContextCreate(rgba.mutableBytes,width,height,8,width*4,space,
                                                 kCGImageAlphaPremultipliedLast | kCGBitmapByteOrder32Big);
    CGColorSpaceRelease(space);
    if (!context) failCheck(__LINE__);
    UIView *map = RHMap(&checked);
    map.frame = CGRectMake(0,0,width,height);
    UIGraphicsPushContext(context); [map drawRect:map.bounds]; UIGraphicsPopContext();
    CGContextRelease(context);
    const unsigned char *row = (const unsigned char *)rgba.bytes + width*4*(height/2);
    const unsigned char *samples[4];
    unsigned slots[] = {3,9,106,130};
    for (unsigned i = 0; i < 4; ++i) {
        size_t x = (size_t)((slots[i]+.5) * checked.chunk / checked.media * width);
        samples[i] = row + 4*x;
    }
    if (memcmp(samples[0],samples[2],4) || memcmp(samples[1],samples[3],4) ||
        !memcmp(samples[0],samples[1],4)) failCheck(__LINE__);
}

@interface Smoke : UIResponder <UIApplicationDelegate, UIWindowSceneDelegate>
@property(nonatomic, strong) UIWindow *window;
@property(nonatomic, strong) RHController *root;
@property(nonatomic, strong) UIViewController *host;
@property(nonatomic, strong) WalkthroughService *service;
@property(nonatomic) NSUInteger stage;
@property(nonatomic) NSTimeInterval deadline;
@end
@implementation Smoke
- (UISceneConfiguration *)application:(UIApplication *)app configurationForConnectingSceneSession:(UISceneSession *)session
                              options:(UISceneConnectionOptions *)options {
    UISceneConfiguration *c = [[UISceneConfiguration alloc] initWithName:@"Smoke" sessionRole:session.role];
    c.delegateClass = [Smoke class];
    return c;
}
- (void)scene:(UIScene *)scene willConnectToSession:(UISceneSession *)session options:(UISceneConnectionOptions *)options {
    self.window = [[UIWindow alloc] initWithWindowScene:(UIWindowScene *)scene];
    self.host = [UIViewController new];
    self.service = [WalkthroughService new];
    self.host.view.backgroundColor = RHBackground;
    self.window.rootViewController = self.host;
    [self attachClient];
    [self.window makeKeyAndVisible];
    self.deadline = [NSDate date].timeIntervalSince1970 + 75;
    [NSTimer scheduledTimerWithTimeInterval:.1 target:self selector:@selector(step) userInfo:nil repeats:YES];
}
- (void)attachClient {
    [self.root willMoveToParentViewController:nil];
    [self.root.view removeFromSuperview];
    [self.root removeFromParentViewController];
    self.root = [[RHController alloc] initWithService:self.service];
    [self.host addChildViewController:self.root];
    self.root.view.autoresizingMask = UIViewAutoresizingNone;
    self.root.view.frame = CGRectMake(0,0,768,1024);
    [self.host.view addSubview:self.root.view];
    [self.root didMoveToParentViewController:self.host];
}
- (void)save:(NSString *)name {
    UIView *v = self.root.view;
    CGSize size = [name hasPrefix:@"compact-"] ? CGSizeMake(320,568) : CGSizeMake(768,1024);
    v.frame = (CGRect){CGPointZero,size};
    [v layoutIfNeeded];
    UIGraphicsBeginImageContextWithOptions(v.bounds.size,YES,1);
    [v drawViewHierarchyInRect:v.bounds afterScreenUpdates:YES];
    UIImage *image = UIGraphicsGetImageFromCurrentImageContext();
    UIGraphicsEndImageContext();
    if (!CGSizeEqualToSize(image.size, size)) failCheck(__LINE__);
    NSString *dir = NSProcessInfo.processInfo.environment[@"RH_TEST_OUTPUT"];
    if (![UIImagePNGRepresentation(image) writeToFile:[dir stringByAppendingPathComponent:name] atomically:YES]) exit(3);
}
- (BOOL)tap:(NSString *)title {
    UIButton *b = (UIButton *)findView(self.root.view,[UIButton class],title);
    if (!b || !b.enabled) return NO;
    [b sendActionsForControlEvents:UIControlEventTouchUpInside];
    return YES;
}
- (void)step {
    if ([NSDate date].timeIntervalSince1970 > self.deadline) {
        fprintf(stderr,"Timed out at UIKit stage %lu\n",(unsigned long)self.stage); exit(1);
    }
    switch (self.stage) {
        case 0: {
            if (!findView(self.root.view,[UILabel class],@"Storage overview")) return;
            RHStorage *s = [self.service inspect:NULL];
            checkMapOrder(s);
            uint64_t target = 40ULL << 30;
            s.availableBytes = @(s.filesystem - target);
            if (s.minimumFilesystemSize != target + 4096 ||
                [self.service planOn:s bytes:target space:KEEP_PROVIDER replace:NO error:NULL] ||
                ![self.service planOn:s bytes:target+4096 space:KEEP_PROVIDER replace:NO error:NULL])
                failCheck(__LINE__);
            s.availableBytes = nil;
            if (s.minimumFilesystemSize != s.filesystem ||
                [self.service planOn:s bytes:target space:KEEP_PROVIDER replace:NO error:NULL] ||
                ![self.service planOn:s bytes:s.filesystem space:KEEP_PROVIDER replace:NO error:NULL])
                failCheck(__LINE__);
            // Nine decimal places in GiB used to round this exact boundary down by a byte.
            uint64_t boundary = target + 5 * 4096;
            if ((uint64_t)(RHFigure(boundary).doubleValue * 1073741824.0 + 0.5) != boundary)
                failCheck(__LINE__);
            [self save:@"overview.png"]; if (![self tap:@"Adjust size"]) failCheck(__LINE__); break;
        }
        case 1: {
            UITextField *field = (UITextField *)findView(self.root.view,[UITextField class],@"New HFS size in GiB");
            if (!field) failCheck(__LINE__);
            if (![field.text isEqual:RHFigure(60701716480ULL)] || [self tap:@"Review changes"]) failCheck(__LINE__);
            UISlider *boundary = (UISlider *)findView(self.root.view,[UISlider class],@"HFS boundary");
            if (!boundary) failCheck(__LINE__);
            boundary.value = .1; [boundary sendActionsForControlEvents:UIControlEventValueChanged];
            if (![field.text isEqual:@"40"] || boundary.value < .70) failCheck(__LINE__);
            if (![self tap:@"Use available space"]) failCheck(__LINE__);
            field = (UITextField *)findView(self.root.view,[UITextField class],@"New HFS size in GiB");
            if (![field.text isEqual:RHFigure(60701716480ULL)]) failCheck(__LINE__);
            field.text = @"invalid"; [field sendActionsForControlEvents:UIControlEventEditingChanged];
            if ([self tap:@"Review changes"]) failCheck(__LINE__);
            field.text = @"40"; [field sendActionsForControlEvents:UIControlEventEditingChanged];
            if (![self tap:@"Create Linux partition"]) failCheck(__LINE__);
            if (!findView(self.root.view,[UILabel class],@"Linux · unformatted") ||
                !findView(self.root.view,[UILabel class],@"Unallocated space")) failCheck(__LINE__);
            [self save:@"editor.png"];
            self.root.view.frame = CGRectMake(0,0,320,568);
            [self save:@"compact-editor.png"];
            UIButton *review = (UIButton *)findView(self.root.view,[UIButton class],@"Review changes");
            CGRect rect = [review convertRect:review.bounds toView:self.root.view];
            if (!review || !CGRectContainsRect(self.root.view.bounds, rect) || rect.size.height < 44) failCheck(__LINE__);
            self.root.view.frame = CGRectMake(0,0,768,1024);
            if (![self tap:@"Review changes"]) failCheck(__LINE__); break;
        }
        case 2:
            if (!findView(self.root.view,[UILabel class],@"Review changes")) return;
            [self save:@"review.png"]; if (![self tap:@"Apply changes"]) failCheck(__LINE__); break;
        case 3: {
            UIAlertController *alert = (UIAlertController *)self.root.presentedViewController;
            if (![alert isKindOfClass:[UIAlertController class]] || alert.actions.count != 2) return;
            [self.root dismissViewControllerAnimated:NO completion:^{ [self.root submit]; }]; break;
        }
        case 4:
            if (!findView(self.root.view,[UILabel class],@"Shrinking HFS")) return;
            [self save:@"progress.png"];
            // Drop the entire client and reopen it. The fixture receipt outlives the controller.
            [[NSNotificationCenter defaultCenter] postNotificationName:UIApplicationDidEnterBackgroundNotification object:nil];
            [self attachClient]; break;
        case 5:
            if (!findView(self.root.view,[UILabel class],@"Filesystem verified")) return;
            [self save:@"result.png"]; if (![self tap:@"Done"]) failCheck(__LINE__); break;
        case 6:
            if (!findView(self.root.view,[UILabel class],@"Storage overview")) return;
            if (!findView(self.root.view,[UILabel class],@"Linux") || ![self tap:@"Adjust size"]) failCheck(__LINE__);
            if (![self tap:@"Leave unallocated"] || ![self tap:@"Erase following partitions: No"]) failCheck(__LINE__);
            {
                UITextField *field = (UITextField *)findView(self.root.view,[UITextField class],@"New HFS size in GiB");
                field.text = @"44.125";
                [field sendActionsForControlEvents:UIControlEventEditingChanged];
            }
            self.service.disconnected = YES;
            break;
        case 7:
            if (!findView(self.root.view,[UILabel class],@"Reconnecting to storage")) return;
            self.service.disconnected = NO;
            break;
        case 8: {
            UITextField *field = (UITextField *)findView(self.root.view,[UITextField class],@"New HFS size in GiB");
            if (!field) return;
            if (![field.text isEqual:@"44.125"]) failCheck(__LINE__);
            // Another client starts a reviewed grow while the editor is open.
            NSError *error = nil;
            RHStorage *s = [self.service inspect:&error];
            RHPlan *p = [self.service planOn:s bytes:60701716480ULL space:LEAVE_FREE replace:YES error:&error];
            if (!p || !p->layout.erased || ![self.service start:p error:&error]) failCheck(__LINE__);
            break;
        }
        case 9:
            if (!findView(self.root.view,[UILabel class],@"Growing HFS") &&
                !findView(self.root.view,[UILabel class],@"Verifying storage")) return;
            self.service.disconnected = YES;
            break;
        case 10:
            if (!findView(self.root.view,[UILabel class],@"Reconnecting to storage")) return;
            self.service.disconnected = NO;
            break;
        case 11:
            if (!findView(self.root.view,[UILabel class],@"Filesystem verified")) return;
            if (![self tap:@"Done"]) failCheck(__LINE__);
            break;
        case 12:
            if (!findView(self.root.view,[UILabel class],@"Storage overview")) return;
            if (findView(self.root.view,[UILabel class],@"Linux") || self.service.starts != 2) failCheck(__LINE__);
            puts("Passed size review, controller restart, verified shrink, preserved editor, external grow, automatic reconnect and Done.");
            exit(0);
    }
    ++self.stage;
}
@end

int main(int argc, char **argv) {
    @autoreleasepool { return UIApplicationMain(argc,argv,nil,NSStringFromClass([Smoke class])); }
}
