// macOS pointer-input driver for scripts/e2e/bundle_e2e.py (--drive-afk).
//
// Usage: macos_pointer SECONDS
//
// Posts real mouse-moved events to the HID tap for SECONDS, so the system's
// seconds-since-last-event counter (what aw-watcher-afk reads) resets.
// CGWarpMouseCursorPosition would move the pointer without counting as input.
import CoreGraphics
import Foundation

let seconds = CommandLine.arguments.count > 1 ? Double(CommandLine.arguments[1]) ?? 10 : 10
let end = Date().addingTimeInterval(seconds)
var step: CGFloat = 40
while Date() < end {
    step = -step
    let here = CGEvent(source: nil)?.location ?? CGPoint(x: 200, y: 200)
    let target = CGPoint(x: here.x + step, y: here.y)
    CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: target, mouseButton: .left)?
        .post(tap: .cghidEventTap)
    Thread.sleep(forTimeInterval: 0.5)
}
