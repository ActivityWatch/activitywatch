// Tier 1 window focus driver. Owns its windows, so no Apple Events consent.
import AppKit
import Foundation

let args = Array(CommandLine.arguments.dropFirst())
guard args.count >= 3, let dwell = Double(args[0]), dwell > 0,
      let rounds = Int(args[1]), rounds > 0 else {
    fputs("usage: macos_windows.swift DWELL ROUNDS TITLE...\n", stderr)
    exit(2)
}
let titles = Array(args.dropFirst(2))
let app = NSApplication.shared
app.setActivationPolicy(.regular)
var windows: [NSWindow] = []
for title in titles {
    let window = NSWindow(contentRect: NSRect(x: 150, y: 150, width: 500, height: 300),
                          styleMask: [.titled, .closable], backing: .buffered, defer: false)
    window.title = title
    window.isReleasedWhenClosed = false
    windows.append(window)
}
var log: [[String: Any]] = []
var step = 0

func finish(_ error: String? = nil) {
    for window in windows { window.close() }
    if let error = error {
        fputs("\(error)\n", stderr)
        exit(2)
    }
    log.append(["title": NSNull(), "at": Date().timeIntervalSince1970])
    let data = try! JSONSerialization.data(withJSONObject: log, options: [.sortedKeys])
    print(String(data: data, encoding: .utf8)!)
    exit(0)
}

func focusNext() {
    if step == titles.count * rounds { finish(); return }
    let index = step % titles.count
    let window = windows[index]
    window.makeKeyAndOrderFront(nil)
    NSRunningApplication.current.activate(options: [.activateIgnoringOtherApps])
    let deadline = Date().addingTimeInterval(10)
    Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { timer in
        if window.isKeyWindow && NSWorkspace.shared.frontmostApplication?.processIdentifier == ProcessInfo.processInfo.processIdentifier {
            timer.invalidate()
            log.append(["title": titles[index], "at": Date().timeIntervalSince1970])
            step += 1
            DispatchQueue.main.asyncAfter(deadline: .now() + dwell) { focusNext() }
        } else if Date() > deadline {
            timer.invalidate()
            let front = NSWorkspace.shared.frontmostApplication
            finish("AppKit did not activate \(titles[index]) within 10s: key=\(window.isKeyWindow), active=\(app.isActive), front=\(front?.localizedName ?? "nil")/\(front?.processIdentifier ?? -1), self=\(ProcessInfo.processInfo.processIdentifier)")
        }
    }
}
app.finishLaunching()
DispatchQueue.main.async { focusNext() }
app.run()
