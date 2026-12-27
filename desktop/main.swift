import AppKit

@main
struct ServerPilotDesktopMain {
    @MainActor
    static func main() {
        let application = NSApplication.shared
        application.setActivationPolicy(ProcessInfo.processInfo.environment["SERVERPILOT_UI_TEST_PORT"] == nil ? .regular : .accessory)
        let delegate = DesktopAppDelegate()
        application.delegate = delegate
        application.run()
    }
}
