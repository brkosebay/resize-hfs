// SPDX-License-Identifier: MIT
#import "Controller.h"
#import "Views.h"
#import "../device/ios9/data_resize.h"
#import <QuartzCore/CALayer.h>
#include <math.h>

typedef NS_ENUM(NSUInteger, RHPage) { RHLoading, RHOverview, RHEdit, RHReview, RHWorking, RHResult, RHUnknown, RHReconnecting };
static NSString *const pendingKey = @"PendingResizePlan";
typedef id (^RHWork)(NSError **error);

@implementation RHController {
    RHService *_service;
    RHStorage *_storage;
    RHPlan *_plan;
    RHPage _page;
    UIScrollView *_scroll;
    UIStackView *_body, *_footer, *_preview;
    UITextField *_targetField, *_freeField;
    UISlider *_slider;
    UIButton *_reviewButton;
    UILabel *_exportStatus;
    NSDictionary *_operation, *_verified;
    NSString *_message, *_pending;
    enum space_choice _space;
    uint64_t _bytes, _recoveryTarget;
    BOOL _replace, _details, _busy, _visible, _submitting, _checking, _refreshQueued, _resumeEditor;
    NSUInteger _epoch, _viewRevision;
    NSTimeInterval _retryDelay;
    NSDate *_submittedAt;
    NSTimer *_timer;
}

- (UIStatusBarStyle)preferredStatusBarStyle { return UIStatusBarStyleLightContent; }

- (instancetype)initWithService:(RHService *)service {
    self = [super initWithNibName:nil bundle:nil];
    if (self) _service = service;
    return self;
}

- (void)viewDidLoad {
    [super viewDidLoad];
    self.view.backgroundColor = RHBackground;
    self.automaticallyAdjustsScrollViewInsets = NO;
    if (!_service) _service = [RHService new];
    _scroll = [UIScrollView new];
    _scroll.keyboardDismissMode = UIScrollViewKeyboardDismissModeInteractive;
    _scroll.alwaysBounceVertical = YES;
    _body = RHStack([NSArray array], 18);
    _footer = RHStack([NSArray array], 4);
    [self.view addSubview:_scroll];
    UIView *column = [UIView new];
    [_scroll addSubview:column];
    [column addSubview:_body];
    [self.view addSubview:_footer];
    for (UIView *v in @[_scroll, column, _body, _footer]) v.translatesAutoresizingMaskIntoConstraints = NO;
    NSLayoutConstraint *width = [_body.widthAnchor constraintEqualToAnchor:self.view.widthAnchor constant:-32];
    width.priority = UILayoutPriorityDefaultHigh;
    [NSLayoutConstraint activateConstraints:@[
        [_scroll.topAnchor constraintEqualToAnchor:self.topLayoutGuide.bottomAnchor],
        [_scroll.leadingAnchor constraintEqualToAnchor:self.view.leadingAnchor],
        [_scroll.trailingAnchor constraintEqualToAnchor:self.view.trailingAnchor],
        [_scroll.bottomAnchor constraintEqualToAnchor:_footer.topAnchor constant:-6],
        [column.topAnchor constraintEqualToAnchor:_scroll.topAnchor],
        [column.bottomAnchor constraintEqualToAnchor:_scroll.bottomAnchor],
        [column.leadingAnchor constraintEqualToAnchor:_scroll.leadingAnchor],
        [column.trailingAnchor constraintEqualToAnchor:_scroll.trailingAnchor],
        [column.widthAnchor constraintEqualToAnchor:self.view.widthAnchor],
        [_body.centerXAnchor constraintEqualToAnchor:column.centerXAnchor],
        [_body.widthAnchor constraintLessThanOrEqualToAnchor:column.widthAnchor constant:-32],
        [_body.widthAnchor constraintLessThanOrEqualToConstant:620], width,
        [_body.topAnchor constraintEqualToAnchor:column.topAnchor constant:14],
        [_body.bottomAnchor constraintEqualToAnchor:column.bottomAnchor constant:-16],
        [_footer.widthAnchor constraintEqualToAnchor:_body.widthAnchor],
        [_footer.centerXAnchor constraintEqualToAnchor:self.view.centerXAnchor],
        [_footer.bottomAnchor constraintEqualToAnchor:self.bottomLayoutGuide.topAnchor constant:-10]]];
    NSNotificationCenter *nc = [NSNotificationCenter defaultCenter];
    [nc addObserver:self selector:@selector(active) name:UIApplicationDidBecomeActiveNotification object:nil];
    [nc addObserver:self selector:@selector(sleepUI) name:UIApplicationDidEnterBackgroundNotification object:nil];
    [nc addObserver:self selector:@selector(keyboard:) name:UIKeyboardWillChangeFrameNotification object:nil];
    [nc addObserver:self selector:@selector(redraw) name:UIContentSizeCategoryDidChangeNotification object:nil];
    _pending = [[NSUserDefaults standardUserDefaults] stringForKey:pendingKey];
    [self redraw];
}

- (void)viewDidAppear:(BOOL)animated { [super viewDidAppear:animated]; [self active]; }
- (void)dealloc { [_timer invalidate]; [[NSNotificationCenter defaultCenter] removeObserver:self]; }
- (void)active {
    if (_visible) return;
    _visible = YES;
    if (_page == RHEdit || _page == RHReview) { _resumeEditor = YES; _plan = nil; _page = RHLoading; }
    [self refresh];
}
- (void)sleepUI {
    _visible = NO;
    [_timer invalidate]; _timer = nil;
    ++_epoch;
    _busy = _submitting = _checking = _refreshQueued = NO;
}
- (void)keyboard:(NSNotification *)note {
    CGRect screen = [note.userInfo[UIKeyboardFrameEndUserInfoKey] CGRectValue];
    CGRect keyboard = [self.view convertRect:screen fromView:nil];
    CGFloat overlap = MAX(0, CGRectGetMaxY(_scroll.frame) - CGRectGetMinY(keyboard));
    _scroll.contentInset = UIEdgeInsetsMake(0, 0, overlap, 0);
    _scroll.scrollIndicatorInsets = _scroll.contentInset;
    UITextField *field = _targetField.isFirstResponder ? _targetField : _freeField;
    if (field.isFirstResponder) [_scroll scrollRectToVisible:[field convertRect:field.bounds toView:_scroll] animated:YES];
}

- (void)run:(RHWork)work then:(void (^)(id, NSError *))completion {
    NSUInteger epoch = _epoch;
    dispatch_async(dispatch_get_global_queue(DISPATCH_QUEUE_PRIORITY_DEFAULT, 0), ^{
        NSError *error = nil;
        id result = work(&error);
        dispatch_async(dispatch_get_main_queue(), ^{
            if (epoch == self->_epoch && self->_visible) completion(result, error);
        });
    });
}

- (void)pollSoon {
    [_timer invalidate];
    BOOL idle = _page == RHOverview || _page == RHEdit || _page == RHReview || _page == RHResult;
    NSTimeInterval delay = _page == RHReconnecting ? _retryDelay : idle ? 4 : 1.4;
    if (_visible) _timer = [NSTimer scheduledTimerWithTimeInterval:delay target:self selector:@selector(watch)
                                                         userInfo:nil repeats:NO];
}
- (void)show:(RHPage)page {
    BOOL moved = page != _page;
    _page = page;
    [self redraw];
    if (moved) {
        ++_viewRevision;
        if ((page == RHReconnecting || page == RHWorking || page == RHResult || page == RHUnknown) &&
            [self.presentedViewController isKindOfClass:[UIAlertController class]])
            [self dismissViewControllerAnimated:NO completion:nil];
        [_scroll setContentOffset:CGPointZero animated:NO];
        UIAccessibilityPostNotification(UIAccessibilityScreenChangedNotification, nil);
    }
    if (page == RHResult || (_storage.nativePlan && (page == RHEdit || page == RHReview || page == RHOverview)))
        [self pollSoon];
}
- (void)unknown:(NSString *)message {
    [_timer invalidate]; _timer = nil;
    _busy = NO;
    _message = message;
    [self show:RHUnknown];
}
- (void)showError:(NSError *)error fallback:(NSString *)fallback {
    if (![error.domain isEqual:RHConnectionErrorDomain]) {
        [self unknown:error.localizedDescription ?: fallback];
        return;
    }
    _busy = NO;
    if (_page == RHEdit || _page == RHReview) _resumeEditor = YES;
    _message = error.localizedDescription;
    _retryDelay = _retryDelay ? MIN(10, _retryDelay * 2) : 1.4;
    [self show:RHReconnecting];
    [self pollSoon];
}
- (void)readOverview {
    _busy = YES;
    [self run:^id(NSError **e) { return [self->_service inspect:e]; } then:^(RHStorage *s, NSError *e) {
        self->_busy = NO;
        if (!s) { [self showError:e fallback:@"Could not read the mounted storage."]; return; }
        BOOL restore = self->_resumeEditor && s.hasTable && self->_storage.hasTable &&
            s.filesystem == self->_storage.filesystem && [s.volumeIdentity isEqual:self->_storage.volumeIdentity] &&
            !memcmp(s->disk.header,self->_storage->disk.header,LAYOUT_HEADER);
        self->_resumeEditor = NO;
        self->_storage = s;
        [self show:restore ? RHEdit : RHOverview];
    }];
}
- (void)refresh { [self checkStatus:YES]; }
- (void)watch {
    if (_exportStatus) [self updateExportStatus];
    [self checkStatus:NO];
}
- (void)checkStatus:(BOOL)requested {
    if (!_visible) return;
    if (_checking || _busy || _submitting) {
        _refreshQueued |= requested;
        [self pollSoon]; return;
    }
    _checking = YES;
    NSUInteger revision = _viewRevision;
    [self run:^id(NSError **e) { return [self->_service status:e]; } then:^(NSDictionary *op, NSError *e) {
        self->_checking = NO;
        if (self->_busy || self->_submitting || revision != self->_viewRevision) {
            [self pollSoon]; return;
        }
        BOOL refreshLayout = requested || self->_refreshQueued;
        self->_refreshQueued = NO;
        if (!op) {
            if (![e.domain isEqual:RHConnectionErrorDomain] && !self->_pending && !self->_operation[@"planID"] &&
                (self->_page == RHLoading || self->_page == RHReconnecting)) {
                // A read-only mount report is still useful on an unsupported device.
                self->_message = e.localizedDescription;
                [self readOverview];
            } else [self showError:e fallback:@"Could not read the operation receipt."];
            return;
        }
        self->_retryDelay = 0;
        NSString *identity = op[@"planID"];
        if (self->_pending && ![identity isEqual:self->_pending] && [self->_verified[@"planID"] isEqual:self->_pending]) {
            // The CLI can acknowledge the displayed result and start a new operation.
            [self remember:nil]; self->_verified = nil;
        }
        if (self->_pending && ![identity isEqual:self->_pending]) {
            if ((!identity.length || [op[@"acknowledged"] boolValue]) &&
                self->_submittedAt && -[self->_submittedAt timeIntervalSinceNow] < 8) {
                [self pollSoon]; return;
            }
            [self unknown:@"The helper has no matching receipt for this submission. Check its status over USB before making another change."];
            return;
        }
        NSString *previous = self->_operation[@"planID"];
        BOOL sameIdentity = self->_operation && (previous == identity || [previous isEqual:identity]);
        self->_operation = op;
        if ([op[@"state"] isEqual:@"no_request"] || [op[@"acknowledged"] boolValue]) {
            BOOL editing = self->_page == RHOverview || self->_page == RHEdit || self->_page == RHReview;
            if (!refreshLayout && !self->_pending && sameIdentity && editing) { [self pollSoon]; return; }
            if (self->_pending && [op[@"acknowledged"] boolValue]) [self remember:nil];
            self->_verified = nil;
            self->_message = nil;
            [self readOverview]; return;
        }
        [self remember:identity];
        self->_resumeEditor = NO;
        if (!refreshLayout && self->_page == RHResult && [self->_verified[@"planID"] isEqual:identity]) {
            [self pollSoon]; return;
        }
        if ([op[@"workerPID"] intValue] > 0 || [op[@"state"] isEqual:@"running"] ||
            ([op[@"state"] isEqual:@"kernel_returned"] && [op[@"scope"] isEqual:@"fixture"])) {
            [self show:RHWorking]; [self pollSoon]; return;
        }
        [self verify];
    }];
}
- (void)remember:(NSString *)identifier {
    if (_pending == identifier || [_pending isEqual:identifier]) return;
    _pending = [identifier copy];
    NSUserDefaults *defaults = [NSUserDefaults standardUserDefaults];
    if (identifier) [defaults setObject:identifier forKey:pendingKey];
    else [defaults removeObjectForKey:pendingKey];
    [defaults synchronize];
}
- (void)verify {
    _busy = YES;
    NSString *identity = _pending;
    [self show:RHWorking];
    [self run:^id(NSError **e) { return [self->_service verify:identity error:e]; } then:^(NSDictionary *r, NSError *e) {
        self->_busy = NO;
        if (!r || ![r[@"planID"] isEqual:identity]) { [self showError:e fallback:@"Readback differs from the reviewed operation."]; return; }
        self->_verified = r;
        [self show:RHResult];
    }];
}

- (void)empty:(UIStackView *)stack {
    for (UIView *v in stack.arrangedSubviews) { [stack removeArrangedSubview:v]; [v removeFromSuperview]; }
}
- (void)add:(UIView *)view { [_body addArrangedSubview:view]; }
- (void)heading:(NSString *)title { [self add:RHLabel(title, 26, RHInk, YES)]; }
- (void)section:(NSString *)title rows:(NSArray *)rows {
    [self add:RHStack(@[RHLabel(title, 13, RHMuted, YES), RHCard(RHStack(rows, 12))], 8)];
}
- (UIButton *)action:(NSString *)title selector:(SEL)selector primary:(BOOL)primary {
    UIButton *b = RHButton(title, self, selector, primary);
    [_footer addArrangedSubview:b];
    return b;
}
- (void)redraw {
    [self empty:_body]; [self empty:_footer];
    _preview = nil; _targetField = nil; _freeField = nil; _slider = nil; _exportStatus = nil;
    NSString *device = _storage.model ?: @"iOS storage";
    if ([device isEqual:@"iPad2,5"]) device = @"iPad mini · iPad2,5";
#if RH_USE_FIXTURE
    device = [@"Simulator fixture · " stringByAppendingString:device];
#endif
    NSString *sub = _storage.build ? [NSString stringWithFormat:@"%@ · %@", device, _storage.build] : device;
    UIImageView *icon = [[UIImageView alloc] initWithImage:[UIImage imageNamed:@"Icon"]];
    [icon.widthAnchor constraintEqualToConstant:42].active = YES;
    [icon.heightAnchor constraintEqualToConstant:42].active = YES;
    icon.layer.cornerRadius = 9; icon.clipsToBounds = YES;
    UIStackView *banner = [[UIStackView alloc] initWithArrangedSubviews:@[icon,
        RHStack(@[RHLabel(@"Resize HFS",17,RHInk,YES), RHLabel(sub,11,RHMuted,NO)], 2)]];
    banner.spacing = 12; banner.alignment = UIStackViewAlignmentCenter;
    [self add:banner];
    switch (_page) {
        case RHLoading: [self heading:@"Reading storage"]; break;
        case RHOverview: [self overview]; break;
        case RHEdit: [self editor]; break;
        case RHReview: [self reviewPage]; break;
        case RHWorking: [self working]; break;
        case RHResult: [self result]; break;
        case RHReconnecting:
            [self heading:@"Reconnecting to storage"];
            [self add:RHLabel(_message, 15, RHMuted, NO)];
            if (_pending) [self add:RHRow(@"Checking operation", [self shortID:_pending], nil)];
            [self add:RHLabel(@"Resize HFS will check the device’s receipt when the helper responds.", 14, RHMuted, NO)];
            [self action:@"Check now" selector:@selector(refresh) primary:YES];
            break;
        case RHUnknown:
            [self heading:@"Check storage status"];
            [self add:RHLabel(_message ?: @"Waiting for the storage helper.", 15, RHAmber, NO)];
            if (_pending) [self add:RHRow(@"Operation", [self shortID:_pending], nil)];
            [self action:@"Check status" selector:@selector(refresh) primary:YES];
            break;
    }
}
- (NSString *)shortID:(NSString *)identity {
    return [identity substringToIndex:MIN((NSUInteger)12, identity.length)];
}
- (void)overview {
    RHStorage *s = _storage;
    [self heading:@"Storage overview"];
    if (s.hasTable) {
        NSMutableArray *rows = [NSMutableArray arrayWithObjects:
            RHRow(@"Internal storage", RHSize(s->disk.media), nil), RHMap(&s->disk), nil];
        for (unsigned i = 0; i < s->disk.count; ++i) {
            const struct partition *p = &s->disk.parts[i];
            [rows addObject:RHRow(RHPartitionName(p), RHSize(p->end-p->begin), RHPartitionColor(&s->disk,i))];
        }
        [rows addObject:RHRow(@"Unallocated chunks", RHSize(s->disk.free_bytes), RHTint(0x4c526c))];
        [self section:@"Partition map" rows:rows];
    }
    [self section:[NSString stringWithFormat:@"%@ Data · %@", s.format, s.bsd] rows:@[
        RHRow(@"Filesystem size", RHSize(s.filesystem), nil),
        RHBar(@[@(s.filesystem-s.freeBytes), @(s.freeBytes)], @[RHBlue,RHTint(0x393e57)], @"Used and free inside HFS"),
        RHRow(@"Used", RHSize(s.filesystem-s.freeBytes), RHBlue), RHRow(@"Free in HFS", RHSize(s.freeBytes), nil),
        RHRow(@"Outside HFS, inside Data", RHSize(s.provider-s.filesystem), nil)]];
    if (s.hasTable) [self section:@"Orchard" rows:@[RHRow(@"Usable contiguous free space", RHSize(s->disk.orchard_bytes), RHPurple)]];
    [self recoveryCard];
    UIButton *details = RHButton(_details ? @"Hide technical details" : @"Technical details", self, @selector(toggleDetails), NO);
    [self add:details];
    if (_details) {
        NSMutableArray *rows = [NSMutableArray arrayWithObjects:RHRow(@"Data partition",RHSize(s.provider),nil),
            RHRow(@"Allocation block",RHSize(s.block),nil), nil];
        if (s.availableBytes) [rows addObject:RHRow(@"Reserved by HFS",
            RHSize(s.freeBytes-s.availableBytes.unsignedLongLongValue),nil)];
        if (s.hasTable) [rows addObjectsFromArray:@[RHRow(@"LwVM chunk",RHSize(s->disk.chunk),nil),
            RHRow(@"Journal",s.journaled ? @"Enabled" : @"Off",nil),
            RHRow(@"Content protection",s.protectedVolume ? @"Enabled" : @"Off",nil),
            RHRow(@"Data-end HFS header",s.providerEndMatches ? @"Matches" : @"Outside verified HFS",nil)]];
        [self section:@"Volume details" rows:rows];
    }
    if (s.issue || _message) [self add:RHLabel(s.issue ?: _message, 13, RHAmber, NO)];
    if (s.hasTable) [self action:@"Adjust size" selector:@selector(edit) primary:YES];
    [self action:@"Refresh storage" selector:@selector(refresh) primary:!s.hasTable];
}
- (void)toggleDetails { _details = !_details; [self redraw]; }

- (void)edit {
    if (_busy) return;
    _space = KEEP_PROVIDER; _replace = NO;
    _bytes = _storage.filesystem;
    [self show:RHEdit];
}
- (void)back {
    [self.view endEditing:YES];
    [self show:_page == RHReview ? RHEdit : RHOverview];
}
- (uint64_t)maximum {
    uint64_t max = _space == KEEP_PROVIDER ? _storage.provider : layout_maximum(&_storage->disk, _replace);
    return _storage.isP105Profile ? MIN(max, P105_DATA_BYTES) : max;
}
- (uint64_t)minimum {
    return _storage.minimumFilesystemSize;
}
- (void)positionSlider {
    uint64_t min = [self minimum], max = [self maximum];
    _slider.enabled = max > min;
    _slider.value = max ? (float)((double)MIN(MAX(_bytes,min),max)/max) : 0;
    _slider.accessibilityValue = RHSize(_bytes);
}
- (UITextField *)field:(NSString *)identifier {
    UITextField *f = [UITextField new];
    f.accessibilityLabel = identifier;
    f.font = RHFont(18, YES); f.textColor = RHInk; f.tintColor = RHBlue;
    f.adjustsFontSizeToFitWidth = YES; f.minimumFontSize = 12;
    f.keyboardType = UIKeyboardTypeDecimalPad; f.delegate = self;
    f.backgroundColor = RHBackground; f.layer.cornerRadius = 6;
    f.leftView = [[UIView alloc] initWithFrame:CGRectMake(0,0,10,10)]; f.leftViewMode = UITextFieldViewModeAlways;
    [f.heightAnchor constraintGreaterThanOrEqualToConstant:44].active = YES;
    [f addTarget:self action:@selector(changed:) forControlEvents:UIControlEventEditingChanged];
    UIToolbar *bar = [UIToolbar new];
    [bar sizeToFit];
    bar.items = @[[[UIBarButtonItem alloc] initWithBarButtonSystemItem:UIBarButtonSystemItemFlexibleSpace target:nil action:nil],
                  [[UIBarButtonItem alloc] initWithBarButtonSystemItem:UIBarButtonSystemItemDone target:self action:@selector(closeKeyboard)]];
    f.inputAccessoryView = bar;
    return f;
}
- (void)closeKeyboard { [self.view endEditing:YES]; }
- (BOOL)textFieldShouldReturn:(UITextField *)f { [f resignFirstResponder]; return YES; }
- (void)editor {
    [self heading:@"Adjust size"];
    _targetField = [self field:@"New HFS size in GiB"]; _freeField = [self field:@"Space after HFS in GiB"];
    _targetField.text = RHFigure(_bytes);
    uint64_t max = [self maximum];
    _freeField.text = _bytes <= max ? RHFigure(max-_bytes) : @"";
    _slider = RHBoundarySlider();
    [self positionSlider];
    [_slider addTarget:self action:@selector(slid) forControlEvents:UIControlEventValueChanged];
    UIStackView *fields = [[UIStackView alloc] initWithArrangedSubviews:@[
        RHStack(@[RHLabel(@"New HFS size (GiB)",13,RHMuted,NO), _targetField],5),
        RHStack(@[RHLabel(@"Space after HFS (GiB)",13,RHMuted,NO), _freeField],5)]];
    fields.spacing = 12; fields.distribution = UIStackViewDistributionFillEqually;
    fields.alignment = UIStackViewAlignmentBottom;
    [self section:@"Data filesystem" rows:@[fields, _slider,
        RHRow(_storage.nativePlan ? @"Minimum HFS size" : @"Preview minimum",
              [RHFigure([self minimum]) stringByAppendingString:@" GiB"],nil),
        RHButton(@"Use available space",self,@selector(useMaximum),NO)]];
    NSArray *choices = @[@"Keep Data partition", @"Leave unallocated", @"Create Linux partition"];
    NSMutableArray *buttons = [NSMutableArray array];
    for (NSUInteger i = 0; i < choices.count; ++i) {
        UIButton *b = RHButton(choices[i], self, @selector(choice:), NO);
        b.tag = (NSInteger)i; b.selected = i == (NSUInteger)_space;
        [b setTitleColor:RHInk forState:UIControlStateSelected];
        b.backgroundColor = b.selected ? RHTint(0x344365) : RHBackground;
        if (b.selected) b.accessibilityTraits |= UIAccessibilityTraitSelected;
        [buttons addObject:b];
    }
    if (_space != KEEP_PROVIDER && layout_can_replace_following(&_storage->disk)) {
        UIButton *b = RHButton(_replace ? @"Erase following partitions: Yes" : @"Erase following partitions: No",
                               self, @selector(toggleReplace), NO);
        [buttons addObject:b];
        for (unsigned i = _storage->disk.data + 1; i < _storage->disk.count; ++i) {
            const struct partition *p = &_storage->disk.parts[i];
            [buttons addObject:RHRow(RHPartitionName(p), RHSize(p->end - p->begin), RHPartitionColor(&_storage->disk,i))];
        }
    }
    [self section:@"Partition space" rows:buttons];
    _preview = RHStack([NSArray array],8); [self add:_preview];
    _reviewButton = [self action:@"Review changes" selector:@selector(reviewPlan) primary:YES];
    [self action:@"Back to storage" selector:@selector(back) primary:NO];
    [self updatePreview];
}
- (void)choice:(UIButton *)b {
    _space = (enum space_choice)b.tag; if (_space == KEEP_PROVIDER) _replace = NO;
    [self closeKeyboard]; [self redraw];
}
- (void)toggleReplace { _replace = !_replace; [self redraw]; }
- (void)slid {
    uint64_t min = [self minimum], max = [self maximum], chunk = _storage->disk.chunk;
    uint64_t chosen = (uint64_t)((double)max * _slider.value);
    _bytes = _slider.value >= 1 ? max : MAX(min, chosen / chunk * chunk);
    _targetField.text = RHFigure(_bytes); _freeField.text = RHFigure(max-_bytes);
    [self positionSlider];
    [self updatePreview];
}
- (void)useMaximum { _bytes = [self maximum]; [self closeKeyboard]; [self redraw]; }
- (void)changed:(UITextField *)field {
    NSString *v = [field.text stringByReplacingOccurrencesOfString:@"," withString:@"."];
    BOOL valid = [v rangeOfString:@"^([0-9]+([.][0-9]*)?|[.][0-9]+)$" options:NSRegularExpressionSearch].location != NSNotFound;
    double bytes = valid ? v.doubleValue * 1073741824.0 : -1;
    uint64_t max = [self maximum];
    // Round the entered decimal to a byte, then let the HFS planner align to an allocation block.
    valid = bytes >= 0 && bytes <= (double)max;
    uint64_t n = valid ? (uint64_t)(bytes + 0.5) : 0;
    _bytes = valid ? (field == _freeField ? max-n : n) : 0;
    if (field == _freeField) _targetField.text = valid ? RHFigure(_bytes) : @"";
    else _freeField.text = valid ? RHFigure(max-_bytes) : @"";
    [self positionSlider];
    [self updatePreview];
}
- (void)updatePreview {
    NSError *e = nil;
    _plan = [_service planOn:_storage bytes:_bytes space:_space replace:_replace error:&e];
    [self empty:_preview];
    if (_plan) {
        const struct layout *l = &_plan->layout.after;
        [_preview addArrangedSubview:RHLabel(@"Resulting layout",13,RHMuted,YES)];
        NSMutableArray *rows = [NSMutableArray arrayWithObjects:RHMap(l),
            RHRow(@"New HFS size",RHSize(_plan->layout.target),RHBlue),
            RHRow(@"Data partition",RHSize(l->parts[l->data].end-l->parts[l->data].begin),nil),
            RHRow(@"Unallocated space",RHSize(l->free_bytes),RHTint(0x4c526c)), nil];
        if (_plan->layout.created_linux) {
            const struct partition *linux = &l->parts[l->count-1];
            [rows addObject:RHRow(@"Linux · unformatted",RHSize(linux->end-linux->begin),RHPurple)];
        }
        [rows addObject:RHRow(@"Orchard free run",RHSize(l->orchard_bytes),RHPurple)];
        [_preview addArrangedSubview:RHCard(RHStack(rows,10))];
    }
    if (e || _plan.limit) [_preview addArrangedSubview:RHLabel(e.localizedDescription ?: _plan.limit,13,RHAmber,NO)];
    BOOL changed = _plan && (_plan->layout.target != _storage.filesystem ||
                             memcmp(_plan->layout.after.header,_storage->disk.header,LAYOUT_HEADER));
    _reviewButton.enabled = changed;
    _reviewButton.alpha = changed ? 1 : .45;
}
- (void)reviewPlan {
    if (!_plan || _busy) return;
    [self closeKeyboard];
    RHPlan *p = _plan; _busy = YES; _reviewButton.enabled = NO;
    [self run:^id(NSError **e){ return [self->_service review:p error:e]; } then:^(RHPlan *reviewed,NSError *e){
        self->_busy = NO;
        if (self->_page != RHEdit || self->_plan != p) return;
        if (!reviewed) { [self showError:e fallback:@"The helper could not review this target."]; return; }
        [self show:RHReview];
    }];
}
- (NSString *)change:(uint64_t)a to:(uint64_t)b {
    return a == b ? RHSize(a) : [NSString stringWithFormat:@"%@ → %@", RHSize(a), RHSize(b)];
}
- (void)reviewPage {
    [self heading:@"Review changes"];
    const struct layout *before = &_storage->disk, *after = &_plan->layout.after;
    uint64_t provider = after->parts[after->data].end - after->parts[after->data].begin;
    NSMutableArray *rows = [NSMutableArray arrayWithObjects:RHMap(after),
        RHRow(@"HFS filesystem", [self change:_storage.filesystem to:_plan->layout.target],RHBlue),
        RHRow(@"Exact HFS target",[NSString stringWithFormat:@"%llu bytes",(unsigned long long)_plan->layout.target],nil),
        RHRow(@"Data partition", [self change:_storage.provider to:provider],nil),
        RHRow(@"Unallocated", [self change:before->free_bytes to:after->free_bytes],nil),
        RHRow(@"Usable by Orchard", [self change:before->orchard_bytes to:after->orchard_bytes],RHPurple),nil];
    if (_plan->layout.created_linux) {
        const struct partition *p = &after->parts[after->count-1];
        [rows addObject:RHRow(@"Linux · unformatted",RHSize(p->end-p->begin),RHPurple)];
    }
    [self section:@"Before and after" rows:rows];
    if (_plan->layout.erased) {
        NSMutableArray *erased = [NSMutableArray array];
        for (unsigned i = before->data+1; i < before->count; ++i)
            [erased addObject:RHRow(RHPartitionName(&before->parts[i]),RHSize(before->parts[i].end-before->parts[i].begin),RHAmber)];
        [self section:@"Partitions to erase" rows:erased];
    }
    NSMutableArray *steps = [NSMutableArray array];
    if (provider > _storage.provider) [steps addObject:@"Expand Data and verify both LwVM copies."];
    if (_storage.filesystem != _plan->layout.target) [steps addObject:
        [NSString stringWithFormat:@"%@ HFS to %@. Verify its size and alternate headers.",
         _plan->layout.target < _storage.filesystem ? @"Shrink" : @"Grow", RHSize(_plan->layout.target)]];
    if (provider < _storage.provider) [steps addObject:@"Release Data’s trailing whole chunks after checking HFS."];
    if (_plan->layout.created_linux) [steps addObject:@"Create the unformatted Linux partition."];
    if (memcmp(before->header,after->header,LAYOUT_HEADER)) [steps addObject:@"Read back the partition map and check retained ownership."];
    if (_plan.requested != _plan->layout.target) [steps addObject:[NSString stringWithFormat:
        @"The allocation block rounds the target to %llu bytes.",(unsigned long long)_plan->layout.target]];
    if (steps.count) [self add:RHLabel([steps componentsJoinedByString:@"\n\n"],14,RHMuted,NO)];
    if (_plan.limit) [self add:RHLabel(_plan.limit,14,RHAmber,NO)];
    if (_plan.canApply) {
        [self action:@"Apply changes" selector:@selector(confirm) primary:YES];
        [self add:RHLabel(@"Back up your data before applying. Keep the device powered and unlocked while HFS runs.",13,RHAmber,NO)];
    }
    if (_plan.needsRecovery) [self action:@"Prepare recovery plan" selector:@selector(prepareRecovery) primary:YES];
    [self action:@"Back to size" selector:@selector(back) primary:!_plan.canApply && !_plan.needsRecovery];
}

- (void)prepareRecovery {
    if (_busy) return;
    RHPlan *p = _plan;
    _busy = YES;
    [self run:^id(NSError **e){ return [self->_service saveRecoveryPlan:p error:e]; } then:^(NSURL *url, NSError *e) {
        self->_busy = NO;
        if (!url) { [self showError:e fallback:@"Could not save the recovery plan."]; return; }
        [self show:RHOverview];
    }];
}

- (void)recoveryCard {
    NSData *saved = [NSData dataWithContentsOfURL:[_service recoveryURL]];
    if (!saved || !_storage.hasTable) return;
    NSDictionary *ticket = [NSJSONSerialization JSONObjectWithData:saved options:0 error:NULL];
    NSString *observed = [[NSData dataWithBytes:_storage->disk.header length:LAYOUT_HEADER] base64EncodedStringWithOptions:0];
    if (![ticket[@"volumeIdentity"] isEqual:[_storage.volumeIdentity base64EncodedStringWithOptions:0]]) return;
    uint64_t target = [ticket[@"targetBytes"] unsignedLongLongValue];
    BOOL before = [ticket[@"before"] isEqual:observed], after = [ticket[@"after"] isEqual:observed];
    NSString *description;
    NSMutableArray *rows = [NSMutableArray array];
    if (after && _storage.filesystem == target) {
        description = @"The mounted filesystem and both partition headers match your recovery plan.";
    } else if ((before && target <= _storage.provider && target != _storage.filesystem) ||
               (after && target > _storage.filesystem)) {
        description = before ? @"Resize and verify the filesystem before releasing its tail." :
            @"The expanded Data partition is visible. Run the recovery tool’s verify command over USB, then review the HFS grow.";
        _recoveryTarget = target;
        UIButton *resize = RHButton(@"Review filesystem resize",self,@selector(editRecoverySize),NO);
        [rows addObject:resize];
    } else if (before) {
        description = @"Export this plan to the Mac. The recovery tool checks unmounted Data before it writes the LwVM table.";
    } else {
        description = @"The current table differs from the saved plan. Inspect the device before continuing.";
    }
    [rows insertObject:RHLabel(description,13,RHMuted,NO) atIndex:0];
    [rows addObject:RHButton(@"Export recovery plan",self,@selector(exportRecovery),YES)];
    [rows addObject:RHButton(@"Share plan…",self,@selector(shareRecovery:),NO)];
    _exportStatus = RHLabel(@"",13,RHMuted,NO);
    [self updateExportStatus];
    [rows addObject:_exportStatus];
    [self section:after && _storage.filesystem == target ? @"Recovery layout verified" : @"Recovery plan" rows:rows];
}
- (void)editRecoverySize {
    if (_busy) return;
    _space = KEEP_PROVIDER; _replace = NO;
    _bytes = _recoveryTarget;
    [self show:RHEdit];
}
- (void)updateExportStatus {
    _exportStatus.text = [_service recoveryExportStatus];
    _exportStatus.hidden = !_exportStatus.text.length;
}
- (void)exportRecovery {
    NSError *error = nil;
    if ([_service queueRecoveryExport:&error]) {
        [self updateExportStatus];
        [self pollSoon];
    } else {
        _exportStatus.text = error.localizedDescription ?: @"Could not queue the recovery plan for USB.";
        _exportStatus.hidden = NO;
    }
}
- (void)shareRecovery:(UIButton *)sender {
    UIActivityViewController *sheet = [[UIActivityViewController alloc]
        initWithActivityItems:@[[_service recoveryURL]] applicationActivities:nil];
    sheet.popoverPresentationController.sourceView = sender;
    sheet.popoverPresentationController.sourceRect = sender.bounds;
    [self presentViewController:sheet animated:YES completion:nil];
}
- (void)confirm {
    if (!_plan.canApply || _busy || _submitting) return;
    NSString *note = [NSString stringWithFormat:@"Apply the reviewed %@ target (%llu bytes) on %@?%@",
        RHSize(_plan->layout.target), (unsigned long long)_plan->layout.target, _storage.model,
        _plan->layout.erased ? @" The listed partitions will be erased." : @""];
#if !RH_USE_FIXTURE
    note = [note stringByAppendingString:@" The measured P105 shrink requires an unlocked test iPad with its passcode off."];
#endif
    UIAlertController *dialog = [UIAlertController alertControllerWithTitle:@"Apply this plan?" message:note
                                                            preferredStyle:UIAlertControllerStyleAlert];
    [dialog addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
    [dialog addAction:[UIAlertAction actionWithTitle:@"Apply" style:UIAlertActionStyleDestructive
                                            handler:^(UIAlertAction *a) { [self submit]; }]];
    [self presentViewController:dialog animated:YES completion:nil];
}
- (void)submit {
    if (_submitting || _pending || _page != RHReview) return;
    RHPlan *p = _plan;
    _submitting = YES; _submittedAt = [NSDate date]; _operation = nil;
    [self remember:p.identifier];
    [self show:RHWorking];
    [self run:^id(NSError **e) { return [self->_service start:p error:e]; } then:^(NSDictionary *result, NSError *e) {
        self->_submitting = NO;
        if (e) self->_message = e.localizedDescription;
        [self refresh]; // A lost reply always reconnects through status.
    }];
}
- (void)working {
    BOOL verifying = [_operation[@"state"] isEqual:@"kernel_returned"] || [_operation[@"state"] isEqual:@"mounted_resize_verified"];
    NSNumber *target = _operation[@"targetBytes"] ?: (_plan ? @(_plan->layout.target) : nil);
    NSNumber *before = _operation[@"beforeBytes"] ?: (_storage ? @(_storage.filesystem) : nil);
    NSNumber *current = _operation[@"observedBytes"];
    NSString *title = !target || !before ? @"Checking storage" :
        target.unsignedLongLongValue > before.unsignedLongLongValue ? @"Growing HFS" : @"Shrinking HFS";
    [self heading:_submitting ? @"Submitting plan" : verifying ? @"Verifying storage" : title];
    UIActivityIndicatorView *spinner = [[UIActivityIndicatorView alloc] initWithActivityIndicatorStyle:UIActivityIndicatorViewStyleWhite];
    [spinner startAnimating];
    [self add:spinner];
    NSMutableArray *rows = [NSMutableArray arrayWithObject:RHRow(@"Operation",[self shortID:_pending],nil)];
    if (before) [rows addObject:RHRow(@"Started at",RHSize(before.unsignedLongLongValue),nil)];
    if (current) [rows addObject:RHRow(@"Last verified size",RHSize(current.unsignedLongLongValue),nil)];
    NSNumber *number = _operation[@"stepNumber"];
    if (number) [rows addObject:RHRow(@"Step",number.stringValue,nil)];
    NSNumber *step = _operation[@"stepBytes"];
    if (step && ![step isEqual:target]) [rows addObject:RHRow(@"Current step target",RHSize(step.unsignedLongLongValue),nil)];
    NSNumber *percent = _operation[@"stepRelocatedPercent"];
    if (percent) [rows addObject:RHRow(@"Block relocation this step",
        [NSString stringWithFormat:@"%@%%",percent],nil)];
    NSNumber *budget = _operation[@"stepDataBudgetBytes"], *seconds = _operation[@"previousStepSeconds"];
    if (budget) [rows addObject:RHRow(@"Planned relocation limit",RHSize(budget.unsignedLongLongValue),nil)];
    if (seconds) [rows addObject:RHRow(@"Previous kernel call",[NSString stringWithFormat:@"%@ s",seconds],nil)];
    if (target) [rows addObject:RHRow(@"Final target",RHSize(target.unsignedLongLongValue),RHBlue)];
    if (target && before && current && target.doubleValue != before.doubleValue) {
        UIProgressView *progress = [[UIProgressView alloc] initWithProgressViewStyle:UIProgressViewStyleDefault];
        progress.progress = (float)((current.doubleValue-before.doubleValue)/(target.doubleValue-before.doubleValue));
        progress.progressTintColor = RHBlue;
        progress.accessibilityLabel = @"Verified resize progress";
        [rows addObject:progress];
    }
    if ([_operation[@"workerPID"] intValue] > 0)
        [rows addObject:RHRow(@"Active worker",[_operation[@"workerPID"] stringValue],nil)];
    [self section:@"Operation status" rows:rows];
    if ([_operation[@"stopRequested"] boolValue])
        [self add:RHLabel(@"Stop requested. The worker will check the current step before stopping.",14,RHAmber,NO)];
    [self add:RHLabel(@"Keep power connected. Reopening Resize HFS checks this same operation.",14,RHMuted,NO)];
    if ([_operation[@"canStop"] boolValue] && ![_operation[@"stopRequested"] boolValue])
        [self action:@"Stop after this step" selector:@selector(confirmStop) primary:NO];
}
- (void)confirmStop {
    if (_busy || ![_operation[@"canStop"] boolValue]) return;
    NSString *identity = _pending;
    UIAlertController *alert = [UIAlertController alertControllerWithTitle:@"Stop after this step?"
        message:@"HFS will finish the current step and verify the filesystem size before stopping."
        preferredStyle:UIAlertControllerStyleAlert];
    [alert addAction:[UIAlertAction actionWithTitle:@"Keep resizing" style:UIAlertActionStyleCancel handler:nil]];
    [alert addAction:[UIAlertAction actionWithTitle:@"Stop after this step" style:UIAlertActionStyleDefault
        handler:^(UIAlertAction *action) {
            if ([self->_pending isEqual:identity] && [self->_operation[@"canStop"] boolValue]) [self stop];
        }]];
    [self presentViewController:alert animated:YES completion:nil];
}
- (void)stop {
    if (_busy) return;
    NSString *identity = _pending; _busy = YES;
    [self run:^id(NSError **e){ return [self->_service stop:identity error:e]; } then:^(id v, NSError *e) {
        self->_busy = NO; if (e) [self showError:e fallback:@"Check the worker’s stop request."]; else [self refresh];
    }];
}
- (void)result {
    if ([_verified[@"scope"] isEqual:@"completed_history"]) {
        [self heading:@"Previous resize completed"];
        [self add:RHLabel(@"The worker verified the earlier resize. The disk layout has changed since then.",14,RHMuted,NO)];
        [self section:@"Filesystem size" rows:@[
            RHRow(@"At completion",RHSize([_verified[@"recordedFilesystemBytes"] unsignedLongLongValue]),nil),
            RHRow(@"Currently mounted",RHSize([_verified[@"filesystemBytes"] unsignedLongLongValue]),RHBlue),
            RHRow(@"Current Data partition",RHSize([_verified[@"providerBytes"] unsignedLongLongValue]),nil)]];
        [self action:@"Done" selector:@selector(done) primary:YES];
        return;
    }
    BOOL stopped = [_operation[@"state"] isEqual:@"stopped"] || [_verified[@"stopped"] boolValue];
    [self heading:stopped ? @"Stopped at a verified size" : @"Filesystem verified"];
    if ([_operation[@"stopReason"] isEqual:@"available_space_changed"])
        [self add:RHLabel(@"Available HFS space fell during the resize. Review a new target from this size.",14,RHAmber,NO)];
    uint64_t fs = [_verified[@"filesystemBytes"] unsignedLongLongValue], provider = [_verified[@"providerBytes"] unsignedLongLongValue];
    NSMutableArray *rows = [NSMutableArray arrayWithObjects:RHRow(@"Filesystem", RHSize(fs), RHBlue),
        RHRow(@"Data partition", RHSize(provider), nil), RHRow(@"Newly unallocated",
        RHSize([_verified[@"newlyReleasedBytes"] unsignedLongLongValue]),RHPurple), nil];
    if (_verified[@"orchardBytes"]) [rows addObject:RHRow(@"Orchard free run", RHSize([_verified[@"orchardBytes"] unsignedLongLongValue]), nil)];
    [self section:@"Verified layout" rows:rows];
    if (provider > fs) [self add:RHLabel([NSString stringWithFormat:@"%@ remains inside Data beyond the filesystem. Releasing it for Orchard requires a partition change.",RHSize(provider-fs)],14,RHAmber,NO)];
    [self action:@"Done" selector:@selector(done) primary:YES];
}
- (void)done {
    if (_busy) return;
    _busy = YES; NSString *identity = _pending;
    [self run:^id(NSError **e){ return [self->_service done:identity error:e]; } then:^(NSDictionary *r, NSError *e) {
        self->_busy = NO;
        if (![r[@"acknowledged"] boolValue] || ![r[@"planID"] isEqual:identity]) {
            [self showError:e fallback:@"The helper has not acknowledged this result."]; return;
        }
        [self remember:nil]; self->_plan = nil; self->_verified = nil;
        [self readOverview];
    }];
}
@end
