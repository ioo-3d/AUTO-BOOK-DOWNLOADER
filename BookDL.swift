import Cocoa
import WebKit
import Darwin

let PORT = 8007

func portOpen(_ port: Int) -> Bool {
    let fd = socket(AF_INET, SOCK_STREAM, 0)
    if fd < 0 { return false }
    var sa = sockaddr_in()
    sa.sin_family = sa_family_t(AF_INET)
    sa.sin_port = UInt16(port).bigEndian
    sa.sin_addr.s_addr = inet_addr("127.0.0.1")
    let rc = withUnsafePointer(to: &sa) { ptr in
        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            connect(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
        }
    }
    close(fd)
    return rc == 0
}

func findProject() -> String? {
    var cands: [String?] = [
        ProcessInfo.processInfo.environment["BOOKDL_PROJECT"],
        NSHomeDirectory() + "/AUTO-BOOK-DOWNLOADER",
        "/Volumes/WDB4T/AUTO-BOOK-DOWNLOADER",
    ]
    if let res = Bundle.main.resourceURL {
        cands.append(res.deletingLastPathComponent()
            .appendingPathComponent("AUTO-BOOK-DOWNLOADER").path)
    }
    for c in cands.compactMap({ $0 }) {
        if FileManager.default.fileExists(atPath: c + "/plan_server.py") { return c }
    }
    return nil
}

class AppDelegate: NSObject, NSApplicationDelegate {
    var window: NSWindow!
    var server: Process?
    var spawned = false

    func applicationDidFinishLaunching(_ note: Notification) {
        let project = findProject() ?? NSHomeDirectory()

        // Own the server lifecycle: start plan_server.py unless one is already
        // serving :8007 (e.g. a manual background process).
        var serverUp = portOpen(PORT)
        if !serverUp {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            p.arguments = ["-u", project + "/plan_server.py"]
            p.currentDirectoryURL = URL(fileURLWithPath: project)
            // Log server output (internal disk — never TCC-blocked).
            let logURL = NSHomeDirectory() + "/Library/Logs/BookDL-server.log"
            FileManager.default.createFile(atPath: logURL, contents: nil)
            if let fh = FileHandle(forWritingAtPath: logURL) {
                p.standardOutput = fh
                p.standardError = fh
            }
            do {
                try p.run()
                server = p
                spawned = true
            } catch { }
            for _ in 0..<100 {
                if portOpen(PORT) { serverUp = true; break }
                usleep(100_000)
            }
        }

        let w: CGFloat = 1240, h: CGFloat = 860
        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: w, height: h),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered, defer: false)
        window.title = "AUTO-BOOK-DOWNLOADER"
        window.center()
        window.setFrameAutosaveName("BookDLMainWindow")
        let web = WKWebView(frame: window.contentLayoutRect,
                            configuration: WKWebViewConfiguration())
        web.allowsBackForwardNavigationGestures = true
        window.contentView = web
        web.load(URLRequest(url: URL(string: "http://127.0.0.1:\(PORT)/")!))
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        // If the server wasn't up yet (first spawn, or waiting on a TCC
        // permission prompt), keep retrying the load for up to ~2 minutes.
        if !serverUp {
            var tries = 0
            Timer.scheduledTimer(withTimeInterval: 2.0, repeats: true) { t in
                tries += 1
                if tries > 60 { t.invalidate(); return }
                if portOpen(PORT) {
                    web.load(URLRequest(url: URL(string: "http://127.0.0.1:\(PORT)/")!))
                    t.invalidate()
                }
            }
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ app: NSApplication) -> Bool {
        true
    }

    func applicationWillTerminate(_ note: Notification) {
        if spawned, let s = server, s.isRunning {
            s.terminate()
            Thread.sleep(forTimeInterval: 0.3)
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()