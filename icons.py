"""Monochrome macOS icons (SF Symbols) for the menu and the menu bar. Template images follow light/dark mode."""
from AppKit import (NSColor, NSFont, NSFontAttributeName, NSForegroundColorAttributeName, NSImage,
                    NSImageSymbolConfiguration, NSAttributedString)

BAR_HEIGHT = 22
SYMBOL_POINTS = 13
SYMBOL_GAP = 3  # symbol -> its value
GROUP_GAP = 11  # value -> next symbol


def symbol(name, points=SYMBOL_POINTS):
    image = NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, None)
    if image is None:
        return None
    image = image.imageWithSymbolConfiguration_(NSImageSymbolConfiguration.configurationWithPointSize_weight_(points, 0.0))
    image.setTemplate_(True)
    return image


def spacer(width=16):
    return NSImage.alloc().initWithSize_((width, width))


def battery_symbol(soc):
    if not isinstance(soc, (int, float)):
        return "battery.0"
    return "battery.100" if soc >= 88 else "battery.75" if soc >= 63 else "battery.50" if soc >= 38 \
        else "battery.25" if soc >= 13 else "battery.0"


def bar_image(parts):
    """One template image for the menu bar from [("sym", name) | ("txt", text)], drawn in the menu bar font."""
    font = NSFont.menuBarFontOfSize_(0)
    attrs = {NSFontAttributeName: font, NSForegroundColorAttributeName: NSColor.blackColor()}
    items, width = [], 0.0
    for kind, value in parts:
        if kind == "sym":
            image = symbol(value)
            if image is None:
                continue
            size = image.size()
            items.append(("sym", image, width, size))
            width += size.width + SYMBOL_GAP
        else:
            text = NSAttributedString.alloc().initWithString_attributes_(value, attrs)
            size = text.size()
            items.append(("txt", text, width, size))
            width += size.width + GROUP_GAP
    width = max(width - GROUP_GAP, 1) if items and items[-1][0] == "txt" else width

    def draw(rect):
        for kind, obj, x, size in items:
            y = (BAR_HEIGHT - size.height) / 2
            if kind == "sym":
                obj.drawInRect_((( x, y), (size.width, size.height)))
            else:
                obj.drawAtPoint_((x, y))
        return True

    image = NSImage.imageWithSize_flipped_drawingHandler_((max(width, 1), BAR_HEIGHT), False, draw)
    image.setTemplate_(True)
    return image
