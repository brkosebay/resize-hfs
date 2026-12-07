// SPDX-License-Identifier: MIT
#import "Views.h"
#import <QuartzCore/CALayer.h>

UIColor *RHTint(unsigned rgb) {
    return [UIColor colorWithRed:((rgb >> 16) & 255)/255.0 green:((rgb >> 8) & 255)/255.0
                            blue:(rgb & 255)/255.0 alpha:1];
}
UIFont *RHFont(CGFloat size, BOOL bold) {
    CGFloat scale = [UIFont preferredFontForTextStyle:UIFontTextStyleBody].pointSize / 17;
    NSString *name = bold ? @"JetBrainsMono-SemiBold" : @"JetBrainsMono-Regular";
    return [UIFont fontWithName:name size:size * scale] ?: [UIFont systemFontOfSize:size * scale];
}
UILabel *RHLabel(NSString *text, CGFloat size, UIColor *color, BOOL bold) {
    UILabel *l = [UILabel new];
    l.text = text;
    l.font = RHFont(size, bold);
    l.textColor = color;
    l.numberOfLines = 0;
    return l;
}
UIStackView *RHStack(NSArray *views, CGFloat gap) {
    UIStackView *stack = [[UIStackView alloc] initWithArrangedSubviews:views];
    stack.axis = UILayoutConstraintAxisVertical;
    stack.spacing = gap;
    return stack;
}
UIView *RHCard(UIStackView *content) {
    UIView *card = [UIView new];
    card.backgroundColor = RHPanel;
    card.layer.cornerRadius = 11;
    card.layer.borderWidth = 1;
    card.layer.borderColor = RHTint(0x383b50).CGColor;
    [card addSubview:content];
    content.translatesAutoresizingMaskIntoConstraints = NO;
    [NSLayoutConstraint activateConstraints:@[
        [content.leadingAnchor constraintEqualToAnchor:card.leadingAnchor constant:16],
        [content.trailingAnchor constraintEqualToAnchor:card.trailingAnchor constant:-16],
        [content.topAnchor constraintEqualToAnchor:card.topAnchor constant:15],
        [content.bottomAnchor constraintEqualToAnchor:card.bottomAnchor constant:-15]]];
    return card;
}
UIView *RHRow(NSString *name, NSString *value, UIColor *swatch) {
    UILabel *l = RHLabel(name, 13, RHMuted, NO), *v = RHLabel(value, 13, RHInk, YES);
    v.textAlignment = NSTextAlignmentRight;
    [v setContentCompressionResistancePriority:UILayoutPriorityRequired-1 forAxis:UILayoutConstraintAxisHorizontal];
    UIStackView *row = [[UIStackView alloc] initWithArrangedSubviews:@[l, v]];
    row.spacing = 10;
    row.alignment = UIStackViewAlignmentCenter;
    if (swatch) {
        UIView *dot = [UIView new];
        dot.backgroundColor = swatch;
        dot.layer.cornerRadius = 3;
        [dot.widthAnchor constraintEqualToConstant:9].active = YES;
        [dot.heightAnchor constraintEqualToConstant:9].active = YES;
        [row insertArrangedSubview:dot atIndex:0];
    }
    row.isAccessibilityElement = YES;
    row.accessibilityLabel = name;
    row.accessibilityValue = value;
    return row;
}
UIView *RHBar(NSArray *sizes, NSArray *colors, NSString *description) {
    UIView *bar = [UIView new];
    bar.backgroundColor = RHTint(0x393e57);
    bar.layer.cornerRadius = 6;
    bar.clipsToBounds = YES;
    [bar.heightAnchor constraintEqualToConstant:18].active = YES;
    uint64_t total = 0;
    for (NSNumber *n in sizes) total += n.unsignedLongLongValue;
    NSLayoutXAxisAnchor *left = bar.leadingAnchor;
    for (NSUInteger i = 0; total && i < sizes.count; ++i) {
        if (![sizes[i] unsignedLongLongValue]) continue;
        UIView *segment = [UIView new];
        segment.backgroundColor = colors[i];
        segment.translatesAutoresizingMaskIntoConstraints = NO;
        [bar addSubview:segment];
        [NSLayoutConstraint activateConstraints:@[
            [segment.leadingAnchor constraintEqualToAnchor:left], [segment.topAnchor constraintEqualToAnchor:bar.topAnchor],
            [segment.bottomAnchor constraintEqualToAnchor:bar.bottomAnchor],
            [segment.widthAnchor constraintEqualToAnchor:bar.widthAnchor multiplier:[sizes[i] doubleValue] / total]]];
        left = segment.trailingAnchor;
    }
    bar.isAccessibilityElement = YES;
    bar.accessibilityLabel = description;
    return bar;
}
NSString *RHSize(uint64_t bytes) {
    if (!bytes) return @"0 B";
    if (bytes < 1048576) return [NSString stringWithFormat:@"%llu B", (unsigned long long)bytes];
    if (bytes < (1ULL << 30)) return [NSString stringWithFormat:@"%.2f MiB", bytes / 1048576.0];
    return [NSString stringWithFormat:@"%.2f GiB", bytes / 1073741824.0];
}
NSString *RHFigure(uint64_t bytes) {
    NSString *s = [NSString stringWithFormat:@"%.10f", bytes / 1073741824.0];
    while ([s hasSuffix:@"0"]) s = [s substringToIndex:s.length-1];
    if ([s hasSuffix:@"."]) s = [s substringToIndex:s.length-1];
    return s;
}
NSString *RHPartitionName(const struct partition *p) {
    return [NSString stringWithUTF8String:p->name] ?: @"Partition";
}
UIColor *RHPartitionColor(const struct layout *l, unsigned i) {
    if (i == l->data) return RHBlue;
    return l->parts[i].kind == PART_LINUX ? RHPurple : l->parts[i].kind == PART_BOOT ? RHAmber : RHTint(0x72819b);
}
@interface RHChunkMap : UIView
- (instancetype)initWithLayout:(const struct layout *)layout;
@end

@implementation RHChunkMap {
    struct layout _layout;
    NSArray *_colors;
}
- (instancetype)initWithLayout:(const struct layout *)layout {
    self = [super initWithFrame:CGRectZero];
    if (self) {
        _layout = *layout;
        NSMutableArray *colors = [NSMutableArray arrayWithObjects:RHTint(0x303346), RHTint(0x4c526c), nil];
        for (unsigned i = 0; i < layout->count; ++i) [colors addObject:RHPartitionColor(layout,i)];
        _colors = colors;
        self.contentMode = UIViewContentModeRedraw;
        self.layer.cornerRadius = 6;
        self.clipsToBounds = YES;
        [self.heightAnchor constraintEqualToConstant:18].active = YES;
        self.isAccessibilityElement = YES;
        self.accessibilityLabel = @"Physical chunk map";
        self.accessibilityValue = [NSString stringWithFormat:@"%@ unallocated", RHSize(layout->free_bytes)];
    }
    return self;
}
- (void)drawRect:(CGRect)rect {
    unsigned count = (unsigned)((_layout.media - 1) / _layout.chunk + 1);
    CGFloat width = self.bounds.size.width, height = self.bounds.size.height;
    unsigned first = 0;
    CGFloat left = 0;
    while (first < count) {
        int owner = layout_chunk_owner(&_layout, first);
        unsigned end = first + 1;
        while (end < count && layout_chunk_owner(&_layout, end) == owner) ++end;
        CGFloat right = end == count ? width : width * ((double)(end * _layout.chunk) / _layout.media);
        [_colors[owner - LAYOUT_RESERVED] setFill];
        UIRectFill(CGRectMake(left, 0, right - left, height));
        left = right;
        first = end;
    }
}
@end
UIView *RHMap(const struct layout *l) { return [[RHChunkMap alloc] initWithLayout:l]; }

@interface RHDataSlider : UISlider
@end
@implementation RHDataSlider
- (CGRect)trackRectForBounds:(CGRect)bounds {
    CGRect track = [super trackRectForBounds:bounds];
    track.origin.y = CGRectGetMidY(track) - 6;
    track.size.height = 12;
    return track;
}
@end
UISlider *RHBoundarySlider(void) {
    UISlider *slider = [RHDataSlider new];
    slider.minimumTrackTintColor = RHBlue;
    slider.maximumTrackTintColor = RHTint(0x4c526c);
    slider.accessibilityLabel = @"HFS boundary";
    slider.minimumValue = 0;
    slider.maximumValue = 1;
    [slider.heightAnchor constraintGreaterThanOrEqualToConstant:44].active = YES;
    return slider;
}
UIButton *RHButton(NSString *title, id owner, SEL action, BOOL primary) {
    UIButton *b = [UIButton buttonWithType:UIButtonTypeSystem];
    [b setTitle:title forState:UIControlStateNormal];
    [b setTitleColor:(primary ? RHBackground : RHBlue) forState:UIControlStateNormal];
    [b setTitleColor:RHMuted forState:UIControlStateDisabled];
    b.backgroundColor = primary ? RHBlue : [UIColor clearColor];
    b.layer.cornerRadius = 9;
    b.titleLabel.font = RHFont(15, YES);
    b.titleLabel.numberOfLines = 0;
    b.titleLabel.textAlignment = NSTextAlignmentCenter;
    b.contentEdgeInsets = UIEdgeInsetsMake(10, 12, 10, 12);
    [b.heightAnchor constraintGreaterThanOrEqualToConstant:44].active = YES;
    [b addTarget:owner action:action forControlEvents:UIControlEventTouchUpInside];
    return b;
}
