// Accessibility driver for tests/native_ui.py. Commands target the spawned
// instance's PID only. Never activate or synthesize keyboard events.
import AppKit
import ApplicationServices

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(1)
}

let args = Array(CommandLine.arguments.dropFirst())
guard args.count >= 2, let pid = pid_t(args[0]),
      NSRunningApplication(processIdentifier: pid)?.bundleIdentifier == "local.serverpilot.desktop"
else { fail("Expected the PID of the isolated ServerPilot process") }
guard AXIsProcessTrusted() else { fail("Accessibility permission required") }
let app = AXUIElementCreateApplication(pid)
func read(_ el: AXUIElement, _ attr: String) -> CFTypeRef? {
    var result: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, attr as CFString, &result) == .success else { return nil }
    return result
}

func child(_ el: AXUIElement, _ path: String) -> AXUIElement {
    var item = el
    for part in path.split(separator: ".") {
        if let index = Int(part) {
            let children = read(item, "AXChildren") as? [AXUIElement] ?? []
            guard children.indices.contains(index) else { fail("Stale AX path \(path)") }
            item = children[index]
        } else {
            guard let value = read(item, String(part)) else { fail("Missing AX root \(path)") }
            item = value as! AXUIElement
        }
    }
    return item
}

let fields = ["Title", "Description", "Value", "Identifier", "PlaceholderValue", "Enabled", "Focused", "Help"]
let attrs = (["AXRole", "AXFrame", "AXChildren"] + fields.map { "AX" + $0 }) as CFArray
var rows: [[String:Any]] = []
func walk(_ item: AXUIElement, _ path: String) {
    guard path.count < 120 else { return }
    var rawValues: CFArray?
    guard AXUIElementCopyMultipleAttributeValues(item, attrs, [], &rawValues) == .success,
          let values = rawValues as? [AnyObject], values.count == fields.count + 3 else { return }
    let role = values[0] as? String ?? ""
    var frame = CGRect.zero
    if CFGetTypeID(values[1]) == AXValueGetTypeID() {
        _ = AXValueGetValue(values[1] as! AXValue, .cgRect, &frame)
    }
    let rectangle = [frame.minX, frame.minY, frame.width, frame.height].map { $0.isFinite ? $0 : 0 }
    var row: [String:Any] = ["path": path, "role": role, "frame": rectangle]
    for (attr, raw) in zip(fields, values.dropFirst(3)) {
        if let string = raw as? String, !string.isEmpty { row[attr] = string }
        else if let number = raw as? NSNumber, number.doubleValue.isFinite { row[attr] = number }
    }
    rows.append(row)
    let children = values[2] as? [AXUIElement] ?? []
    for (i, sub) in children.enumerated() {
        walk(sub, path.isEmpty ? String(i) : "\(path).\(i)")
    }
}

func check(_ result: AXError) {
    guard result == .success else { fail("AX error \(result.rawValue)") }
}

switch args[1] {
case "background":
    guard NSWorkspace.shared.frontmostApplication?.processIdentifier != pid else {
        fail("Isolated test app unexpectedly launched in front")
    }
case "tree":
    let path = args.count > 2 ? args[2] : ""
    walk(child(app, path), path)
    print(String(data: try JSONSerialization.data(withJSONObject: rows), encoding: .utf8)!)
case "windows":
    let entries = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
        as? [[String:Any]] ?? []
    for entry in entries where (entry["kCGWindowOwnerPID"] as? Int32) == pid {
        let bounds = CGRect(dictionaryRepresentation: entry["kCGWindowBounds"] as! CFDictionary)!
        print(entry["kCGWindowNumber"]!, entry["kCGWindowLayer"]!, Int(bounds.minX), Int(bounds.minY),
              Int(bounds.width), Int(bounds.height))
    }
case "press":
    check(AXUIElementPerformAction(child(app, args[2]), "AXPress" as CFString))
case "dialog", "context", "quit":
    // A modal AppKit loop can keep the original AX request open. The
    // caller verifies the alert or menu before it sends the next action.
    let element = child(app, args[2])
    AXUIElementSetMessagingTimeout(element, 0.55)
    let action = args[1] == "context" ? "AXShowMenu" : "AXPress"
    let code = AXUIElementPerformAction(element, action as CFString)
    if code != .cannotComplete { check(code) }
case "size":
    let window = child(app, "AXMainWindow")
    var size = CGSize(width: Int(args[2])!, height: Int(args[3])!)
    check(AXUIElementSetAttributeValue(window, "AXSize" as CFString, AXValueCreate(.cgSize, &size)!))
case "set":
    let target = child(app, args[2])
    guard read(target, "AXRole") as? String == "AXTextField",
          let placeholder = read(target, "AXPlaceholderValue") as? String,
          ["搜索服务器、GPU、项目或任务", "搜索作业或项目"].contains(placeholder)
    else { fail("Only search controls accept input") }
    let wasFrontmost = NSWorkspace.shared.frontmostApplication?.processIdentifier == pid
    _ = AXUIElementSetAttributeValue(target, "AXFocused" as CFString, kCFBooleanTrue)
    guard wasFrontmost || NSWorkspace.shared.frontmostApplication?.processIdentifier != pid else {
        fail("Search focus unexpectedly foregrounded the test process")
    }
    check(AXUIElementSetAttributeValue(target, "AXValue" as CFString, args[3] as CFString))
default:
    fail("Unknown driver command")
}
