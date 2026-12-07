// SPDX-License-Identifier: MIT
#import <UIKit/UIKit.h>
#import "Storage.h"

UIColor *RHTint(unsigned rgb);
#define RHBackground RHTint(0x1a1b26)
#define RHPanel RHTint(0x222432)
#define RHInk RHTint(0xc0caf5)
#define RHMuted RHTint(0xa1abc9)
#define RHBlue RHTint(0x82aaff)
#define RHGreen RHTint(0x9ece6a)
#define RHAmber RHTint(0xe0af68)
#define RHPurple RHTint(0xbb9af7)
UIFont *RHFont(CGFloat size, BOOL bold);
UILabel *RHLabel(NSString *text, CGFloat size, UIColor *color, BOOL bold);
UIStackView *RHStack(NSArray *views, CGFloat gap);
UIView *RHCard(UIStackView *content);
UIView *RHRow(NSString *name, NSString *value, UIColor *swatch);
UIView *RHBar(NSArray *sizes, NSArray *colors, NSString *description);
UIButton *RHButton(NSString *title, id owner, SEL action, BOOL primary);
NSString *RHSize(uint64_t bytes);
NSString *RHFigure(uint64_t bytes);
NSString *RHPartitionName(const struct partition *p);
UIColor *RHPartitionColor(const struct layout *l, unsigned index);
UIView *RHMap(const struct layout *l);
UISlider *RHBoundarySlider(void);
