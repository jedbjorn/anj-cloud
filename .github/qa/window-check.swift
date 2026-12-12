import AppKit
import CoreGraphics

guard CommandLine.arguments.count == 2, let pid = Int(CommandLine.arguments[1]) else { exit(64) }
let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
let windows = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] ?? []
for window in windows {
    guard window[kCGWindowOwnerPID as String] as? Int == pid,
          window[kCGWindowLayer as String] as? Int == 0,
          let bounds = window[kCGWindowBounds as String] as? [String: CGFloat],
          (bounds["Width"] ?? 0) > 400, (bounds["Height"] ?? 0) > 300 else { continue }
    let body = try JSONSerialization.data(withJSONObject: ["bounds": bounds])
    print(String(decoding: body, as: UTF8.self))
    exit(0)
}
exit(1)
