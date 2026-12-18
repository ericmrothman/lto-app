// LTO App.app: a native window around the catalog's local web server.
//
// The app owns no catalog state. It finds or starts the Python server bundled in
// Contents/Resources/server, shows its page in a WKWebView, and adds what a browser tab
// cannot: native open and save panels, a real menu bar (Edit menu included, so copy and
// paste work in text fields), CSV downloads through a save panel, and a quit guard that
// never cuts a tape job off mid-read. Python is the only writer of settings.json; every
// catalog action goes through the page (window.ltoMenu) or the server's API.

import Cocoa
import UniformTypeIdentifiers
import WebKit

let python = "/usr/bin/python3"
let firstPort = 8765
let lastPort = 8770
let jobActivities: Set<String> = ["scanning", "deepscanning", "conveyor", "restoring"]
let resources = Bundle.main.resourceURL!
let serverDir = resources.appendingPathComponent("server")
let logURL = FileManager.default.homeDirectoryForCurrentUser
    .appendingPathComponent("Library/Logs/LTO App/server.log")

// MARK: - Small synchronous helpers (called off the main thread, except for quick menu fetches)

/// Run a program, wait up to `timeout` seconds. nil if it could not start or ran too long.
func runProgram(_ path: String, _ args: [String], timeout: TimeInterval) -> (status: Int32, output: String)? {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: path)
    p.arguments = args
    let out = Pipe()
    p.standardOutput = out
    p.standardError = FileHandle.nullDevice
    p.standardInput = FileHandle.nullDevice
    do { try p.run() } catch { return nil }
    let deadline = Date().addingTimeInterval(timeout)
    while p.isRunning && Date() < deadline { usleep(50_000) }
    if p.isRunning { p.terminate(); return nil }
    let data = out.fileHandleForReading.readDataToEndOfFile()
    return (p.terminationStatus, String(data: data, encoding: .utf8) ?? "")
}

enum Probe {
    case free                       // nothing listening
    case foreign                    // something that is not LTO App
    case catalog([String: Any])     // an LTO App server: its /api/ping
}

struct HTTPResult {
    let status: Int
    let json: [String: Any]?
    let refused: Bool
}

func http(_ method: String, port: Int, path: String, timeout: TimeInterval = 2) -> HTTPResult {
    var req = URLRequest(url: URL(string: "http://127.0.0.1:\(port)\(path)")!)
    req.httpMethod = method
    req.timeoutInterval = timeout
    req.cachePolicy = .reloadIgnoringLocalCacheData
    if method != "GET" {
        req.setValue("1", forHTTPHeaderField: "X-LTO-UI")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = Data("{}".utf8)
    }
    let done = DispatchSemaphore(value: 0)
    var result = HTTPResult(status: 0, json: nil, refused: false)
    URLSession.shared.dataTask(with: req) { data, response, error in
        let code = (response as? HTTPURLResponse)?.statusCode ?? 0
        let json = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
        let refused = (error as? URLError)?.code == .cannotConnectToHost
        result = HTTPResult(status: code, json: json, refused: refused)
        done.signal()
    }.resume()
    done.wait()
    return result
}

func probe(_ port: Int) -> Probe {
    let r = http("GET", port: port, path: "/api/ping", timeout: 1.5)
    if r.refused { return .free }
    if let j = r.json, j["app"] as? String == "lto-catalog" { return .catalog(j) }
    return .foreign
}

func activity(_ port: Int) -> String? {
    http("GET", port: port, path: "/api/status")
        .json?["activity"] as? String
}

// MARK: - The server: adopt the one on the port, replace an idle one from another build, or start ours

final class ServerManager {
    let buildID: String
    private(set) var port = firstPort
    private(set) var owned = false          // we started it (or replaced another build's): stop it on quit
    private(set) var note: String?          // shown as the window subtitle
    private var process: Process?
    private var lifeline: Pipe?             // the server's stdin; it stops (once idle) when this closes

    init() {
        let id = try? String(contentsOf: resources.appendingPathComponent("build-id"), encoding: .utf8)
        buildID = id?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    }

    /// Blocking: returns the port of a running catalog server, or nil. `onSlowStart` runs once on the
    /// main queue when our own server takes more than a few seconds to open its catalog (a migration).
    func start(onSlowStart: (() -> Void)? = nil) -> Int? {
        for p in firstPort...lastPort {
            switch probe(p) {
            case .foreign:
                continue
            case .free:
                if spawn(on: p, onSlowStart: onSlowStart) { return p }
            case .catalog(let ping):
                if ping["version"] as? String == buildID { return adopt(p, note: nil) }
                let act = (ping["activity"] as? String) ?? activity(p) ?? "unknown"
                if act != "idle" {
                    return adopt(p, note: "Using an older catalog server until its tape job ends; reopen the app then")
                }
                guard replace(p, ping: ping) else {
                    return adopt(p, note: "Using an older catalog server; quit it to use this version")
                }
                if spawn(on: p, onSlowStart: onSlowStart) { return p }
            }
        }
        return nil
    }

    private func adopt(_ p: Int, note: String?) -> Int {
        port = p
        self.note = note
        return p
    }

    /// Ask an idle server from another build to stop, and wait for the port to free up. A server without
    /// /api/shutdown (404/405) gets SIGTERM instead, which it handles by stopping cleanly; only when idle.
    private func replace(_ p: Int, ping: [String: Any]) -> Bool {
        let r = http("POST", port: p, path: "/api/shutdown")
        if r.status == 404 || r.status == 405, let pid = ping["pid"] as? Int, activity(p) == "idle" {
            kill(pid_t(pid), SIGTERM)
        } else if r.status != 200 {
            return false
        }
        for _ in 0..<50 {
            if case .free = probe(p) { return true }
            usleep(200_000)
        }
        return false
    }

    /// The server opens (and may migrate) the catalog before it binds the port, which can take minutes
    /// on a large catalog. A live process with the port still refused means "still opening": keep
    /// waiting. Killing it there would roll the migration back and start it again on the next port.
    private func spawn(on p: Int, onSlowStart: (() -> Void)? = nil) -> Bool {
        let fm = FileManager.default
        try? fm.createDirectory(at: logURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        if !fm.fileExists(atPath: logURL.path) { fm.createFile(atPath: logURL.path, contents: nil) }
        guard let log = try? FileHandle(forWritingTo: logURL) else { return false }
        log.seekToEndOfFile()
        let proc = Process()
        let pipe = Pipe()
        proc.executableURL = URL(fileURLWithPath: python)
        // -B: never write __pycache__ into the signed bundle. -E -s: ignore the user's Python setup.
        proc.arguments = ["-B", "-E", "-s", serverDir.appendingPathComponent("lto_web.py").path,
                          "--port", String(p), "--stdin-lifeline"]
        proc.currentDirectoryURL = fm.homeDirectoryForCurrentUser
        proc.standardInput = pipe
        proc.standardOutput = log
        proc.standardError = log
        do { try proc.run() } catch { return false }
        let started = Date()
        var slowNoted = false
        var foreignSince: Date?
        while proc.isRunning {                               // exits early: lost a race for the port
            switch probe(p) {
            case .catalog:
                process = proc
                lifeline = pipe
                owned = true
                port = p
                return true
            case .foreign:                                   // something else answers: give up after 15 s
                if foreignSince == nil { foreignSince = Date() }
                if Date().timeIntervalSince(foreignSince!) > 15 { proc.terminate(); return false }
            case .free:                                      // still opening the catalog
                foreignSince = nil
            }
            let waited = Date().timeIntervalSince(started)
            if !slowNoted && waited > 3, let cb = onSlowStart {
                slowNoted = true
                DispatchQueue.main.async(execute: cb)
            }
            if waited > 600 { proc.terminate(); return false }
            usleep(150_000)
        }
        return false
    }

    /// Quit: stop the server we own, if idle; the lifeline stops it later otherwise. Only when the
    /// server on the port is still our process: a catalog switch re-execs in place (same PID), but
    /// another app that took the port over after ours exited has a different PID and is left alone.
    func stopOwned() {
        guard owned, let proc = process, proc.isRunning,
              case .catalog(let ping) = probe(port),
              ping["pid"] as? Int == Int(proc.processIdentifier) else { return }
        _ = http("POST", port: port, path: "/api/shutdown")
    }
}

// MARK: - App

/// The page's web view without the browser-only parts of its context menu (Reload, Back, Forward,
/// Open Link, Download…). Copy, Paste, Look Up and Inspect Element stay. Matched by raw identifier, so
/// an identifier this WebKit doesn't use simply removes nothing.
final class CatalogWebView: WKWebView {
    static let browserOnly: Set<String> = [
        "WKMenuItemIdentifierReload", "WKMenuItemIdentifierGoBack", "WKMenuItemIdentifierGoForward",
        "WKMenuItemIdentifierOpenLink", "WKMenuItemIdentifierOpenLinkInNewWindow",
        "WKMenuItemIdentifierDownloadLinkedFile", "WKMenuItemIdentifierOpenImageInNewWindow",
        "WKMenuItemIdentifierDownloadImage", "WKMenuItemIdentifierOpenFrameInNewWindow",
        "WKMenuItemIdentifierOpenMediaInNewWindow", "WKMenuItemIdentifierDownloadMedia",
    ]

    override func willOpenMenu(_ menu: NSMenu, with event: NSEvent) {
        for item in menu.items where CatalogWebView.browserOnly.contains(item.identifier?.rawValue ?? "") {
            menu.removeItem(item)
        }
        // Tidy separators left at the ends or doubled up by the removals.
        var lastWasSeparator = true
        for item in menu.items {
            if item.isSeparatorItem && lastWasSeparator { menu.removeItem(item) } else { lastWasSeparator = item.isSeparatorItem }
        }
        if let last = menu.items.last, last.isSeparatorItem { menu.removeItem(last) }
        super.willOpenMenu(menu, with: event)
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate,
                         WKDownloadDelegate, WKScriptMessageHandlerWithReply, NSMenuDelegate {
    var window: NSWindow!
    var webView: WKWebView!
    let server = ServerManager()
    var port: Int?
    var titleObservation: NSKeyValueObservation?
    var recentMenu = NSMenu(title: "Open Recent")
    var recentItems: [[String: Any]] = []   // catalog.recent, pushed by the page on every setCatalog
    var quitting = false

    var baseURL: URL? { port.map { URL(string: "http://127.0.0.1:\($0)/")! } }

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMenus()
        buildWindow()
        DispatchQueue.global(qos: .userInitiated).async { self.preflightThenStart() }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        window.makeKeyAndOrderFront(nil)
        return true
    }

    // MARK: Window

    func buildWindow() {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()          // localStorage lives per bundle id: never change it
        config.preferences.setValue(true, forKey: "developerExtrasEnabled")   // right-click > Inspect Element
        config.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "lto")
        webView = CatalogWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        if #available(macOS 13.3, *) { webView.isInspectable = true }
        webView.loadHTMLString(placeholder("Starting the catalog…"), baseURL: nil)

        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1120, height: 860),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "LTO App"
        window.contentView = webView
        window.contentMinSize = NSSize(width: 560, height: 420)
        window.center()
        window.setFrameAutosaveName("LTOCatalogMain")
        window.isReleasedWhenClosed = false
        window.makeKeyAndOrderFront(nil)
        titleObservation = webView.observe(\.title, options: [.new]) { [weak self] wv, _ in
            if let t = wv.title, !t.isEmpty, t != "about:blank" { self?.window.title = t }
        }
    }

    func placeholder(_ text: String) -> String {
        let safe = text.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
        return """
        <!doctype html><meta charset="utf-8"><title>LTO App</title>
        <body style="margin:0;background:#FFF9EB;color:rgba(0,0,0,.6);font:15px -apple-system,sans-serif">
        <p style="padding:32px">\(safe)</p></body>
        """
    }

    // MARK: Startup

    func preflightThenStart() {
        while !pythonReady() {
            var choice = NSApplication.ModalResponse.cancel
            DispatchQueue.main.sync { choice = self.askForCommandLineTools() }
            if choice == .alertFirstButtonReturn {
                _ = runProgram("/usr/bin/xcode-select", ["--install"], timeout: 10)
            } else if choice == .alertThirdButtonReturn {
                DispatchQueue.main.async { self.quitting = true; NSApp.terminate(nil) }
                return
            }
        }
        let p = server.start(onSlowStart: {
            self.webView.loadHTMLString(self.placeholder("Opening the catalog… upgrading it can take a minute."), baseURL: nil)
        })
        DispatchQueue.main.async {
            guard let p = p else { return self.serverFailed() }
            self.port = p
            self.window.subtitle = self.server.note ?? ""
            self.webView.load(URLRequest(url: self.baseURL!))
        }
    }

    /// Without the Command Line Tools, /usr/bin/python3 is a stub that pops up an installer.
    /// Check where xcode-select points first, so a missing install never hangs or surprises.
    func pythonReady() -> Bool {
        guard let sel = runProgram("/usr/bin/xcode-select", ["-p"], timeout: 5), sel.status == 0 else { return false }
        let dev = sel.output.trimmingCharacters(in: .whitespacesAndNewlines)
        guard FileManager.default.isExecutableFile(atPath: dev + "/usr/bin/python3") else { return false }
        return runProgram(python, ["-B", "-E", "-s", "-c", "import sqlite3"], timeout: 5)?.status == 0
    }

    func askForCommandLineTools() -> NSApplication.ModalResponse {
        let a = NSAlert()
        a.messageText = "LTO App needs Apple’s Command Line Tools (Python 3)"
        a.informativeText = "They are a free download from Apple. Click Install…, follow the installer, then click Try Again."
        a.addButton(withTitle: "Install…")
        a.addButton(withTitle: "Try Again")
        a.addButton(withTitle: "Quit")
        return a.runModal()
    }

    func serverFailed() {
        webView.loadHTMLString(placeholder("The catalog server did not start."), baseURL: nil)
        let a = NSAlert()
        a.messageText = "The catalog server did not start"
        a.informativeText = "Ports \(firstPort)–\(lastPort) are taken or Python stopped. The server log has the details."
        a.addButton(withTitle: "Show Log")
        a.addButton(withTitle: "Quit")
        a.beginSheetModal(for: window) { r in
            if r == .alertFirstButtonReturn { NSWorkspace.shared.activateFileViewerSelecting([logURL]) }
            self.quitting = true
            NSApp.terminate(nil)
        }
    }

    // MARK: Menus

    func buildMenus() {
        let main = NSMenu()
        func submenu(_ title: String, _ items: [NSMenuItem]) -> NSMenu {
            let m = NSMenu(title: title)
            items.forEach { m.addItem($0) }
            let holder = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            holder.submenu = m
            main.addItem(holder)
            return m
        }
        func item(_ title: String, _ action: Selector?, _ key: String = "",
                  _ mods: NSEvent.ModifierFlags = .command, target: AnyObject? = nil) -> NSMenuItem {
            let i = NSMenuItem(title: title, action: action, keyEquivalent: key)
            i.keyEquivalentModifierMask = mods
            i.target = target
            return i
        }
        let sep = { NSMenuItem.separator() }

        _ = submenu("LTO App", [
            item("About LTO App", #selector(NSApplication.orderFrontStandardAboutPanel(_:)), ""),
            sep(),
            item("Hide LTO App", #selector(NSApplication.hide(_:)), "h"),
            item("Hide Others", #selector(NSApplication.hideOtherApplications(_:)), "h", [.command, .option]),
            item("Show All", #selector(NSApplication.unhideAllApplications(_:))),
            sep(),
            item("Quit LTO App", #selector(NSApplication.terminate(_:)), "q"),
        ])
        let recent = item("Open Recent", nil)
        recentMenu.delegate = self
        recent.submenu = recentMenu
        _ = submenu("File", [
            item("New Catalog…", #selector(newCatalog), "n", target: self),
            item("Open Catalog…", #selector(openCatalog), "o", target: self),
            recent,
            sep(),
            item("Export Copy…", #selector(exportCopy), "s", [.command, .shift], target: self),
            item("Show Catalog in Finder", #selector(revealCatalog), target: self),
            sep(),
            item("Open in Browser", #selector(openInBrowser), "b", target: self),
            item("Close Window", #selector(NSWindow.performClose(_:)), "w"),
        ])
        _ = submenu("Edit", [
            item("Undo", Selector(("undo:")), "z"),
            item("Redo", Selector(("redo:")), "z", [.command, .shift]),
            sep(),
            item("Cut", #selector(NSText.cut(_:)), "x"),
            item("Copy", #selector(NSText.copy(_:)), "c"),
            item("Paste", #selector(NSText.paste(_:)), "v"),
            item("Select All", #selector(NSText.selectAll(_:)), "a"),
            sep(),
            item("Find…", #selector(findInCatalog), "f", target: self),
        ])
        _ = submenu("View", [
            item("Reload", #selector(reloadPage), "r", target: self),
            sep(),
            item("Show Server Log in Finder", #selector(showLog), target: self),
        ])
        let windowMenu = submenu("Window", [
            item("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m"),
            item("Zoom", #selector(NSWindow.performZoom(_:))),
            sep(),
            item("Bring All to Front", #selector(NSApplication.arrangeInFront(_:))),
        ])
        NSApp.mainMenu = main
        NSApp.windowsMenu = windowMenu
    }

    /// Catalog actions run in the page, which asks the server; the window comes forward first.
    func menu(_ action: String, _ arg: String? = nil) {
        window.makeKeyAndOrderFront(nil)
        let a = jsString(action), v = arg.map(jsString) ?? "undefined"
        webView.evaluateJavaScript("window.ltoMenu && window.ltoMenu(\(a), \(v))", completionHandler: nil)
    }

    func jsString(_ s: String) -> String {
        let data = try? JSONSerialization.data(withJSONObject: [s])
        return data.flatMap { String(data: $0, encoding: .utf8) }.map { String($0.dropFirst().dropLast()) } ?? "''"
    }

    @objc func newCatalog() { menu("new") }
    @objc func openCatalog() { menu("open") }
    @objc func exportCopy() { menu("export") }
    @objc func revealCatalog() { menu("reveal") }
    @objc func findInCatalog() { menu("find") }
    @objc func openRecent(_ sender: NSMenuItem) { if let p = sender.representedObject as? String { menu("switch", p) } }
    @objc func reloadPage() { if let u = baseURL { webView.load(URLRequest(url: u)) } }
    @objc func openInBrowser() { if let u = baseURL { NSWorkspace.shared.open(u) } }
    @objc func showLog() { NSWorkspace.shared.activateFileViewerSelecting([logURL]) }

    /// Recent items have no shortcuts: tell AppKit so, or it fills the menu on every unhandled Cmd-key.
    func menuHasKeyEquivalent(_ menu: NSMenu, for event: NSEvent,
                              target: AutoreleasingUnsafeMutablePointer<AnyObject?>,
                              action: UnsafeMutablePointer<Selector?>) -> Bool {
        false
    }

    /// Open Recent comes from the list the page last pushed (Python computes names and "exists"), so
    /// opening the menu does no I/O at all: no HTTP, no fileExists on a sleeping network volume.
    func menuNeedsUpdate(_ m: NSMenu) {
        guard m === recentMenu else { return }
        m.removeAllItems()
        for r in recentItems {
            guard let path = r["path"] as? String, let name = r["name"] as? String else { continue }
            let current = r["current"] as? Bool ?? false, exists = r["exists"] as? Bool ?? false
            let i = NSMenuItem(title: exists ? name : "\(name) (not found)",
                               action: exists && !current ? #selector(openRecent(_:)) : nil, keyEquivalent: "")
            i.target = self
            i.representedObject = path
            i.toolTip = path
            i.state = current ? .on : .off
            m.addItem(i)
        }
        if m.items.isEmpty { m.addItem(NSMenuItem(title: "No Recent Catalogs", action: nil, keyEquivalent: "")) }
    }

    // MARK: Native panels for the page (window.webkit.messageHandlers.lto)

    func userContentController(_ ucc: WKUserContentController, didReceive message: WKScriptMessage,
                               replyHandler: @escaping (Any?, String?) -> Void) {
        guard let body = message.body as? [String: Any], let cmd = body["cmd"] as? String else {
            return replyHandler(nil, "bad message")
        }
        if cmd == "recent" {
            recentItems = body["items"] as? [[String: Any]] ?? []
            return replyHandler(["ok": true], nil)
        }
        let defaultName = body["defaultName"] as? String ?? ""
        let docs = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask).first
        let panel: NSSavePanel
        switch cmd {
        case "chooseFolder":
            let p = NSOpenPanel()
            p.canChooseDirectories = true
            p.canChooseFiles = false
            p.canCreateDirectories = true
            p.message = "Choose where restored files go"
            p.prompt = "Choose"
            panel = p
        case "chooseOpenDb":
            let p = NSOpenPanel()
            p.canChooseFiles = true
            p.canChooseDirectories = false
            p.allowedContentTypes = [UTType(filenameExtension: "db") ?? .data]
            p.message = "Open a catalog (a .db file)"
            p.prompt = "Open"
            panel = p
        case "chooseNewCatalog":
            panel = NSSavePanel()
            panel.message = "Name the new catalog. It is created as a folder holding catalog.db."
            panel.prompt = "Create"
            panel.nameFieldStringValue = defaultName
            panel.directoryURL = docs
        case "chooseExportDest":
            panel = NSSavePanel()
            let folder = body["folder"] as? Bool ?? false
            panel.message = folder ? "Name the folder for the catalog and its tape indexes"
                                   : "Save a browse-only copy of the catalog"
            panel.prompt = "Export"
            if !folder { panel.allowedContentTypes = [UTType(filenameExtension: "db") ?? .data] }
            panel.nameFieldStringValue = defaultName
            panel.directoryURL = docs
        default:
            return replyHandler(nil, "unknown command \(cmd)")
        }
        panel.beginSheetModal(for: window) { r in
            if r == .OK, let url = panel.url {
                replyHandler(["ok": true, "path": url.path], nil)
            } else {
                replyHandler(["ok": false, "cancelled": true], nil)
            }
        }
    }

    // MARK: Navigation: only this server's pages; everything else opens in the default browser

    func isLocal(_ url: URL) -> Bool {
        url.scheme == "http" && url.host == "127.0.0.1" && url.port == port
    }

    func webView(_ wv: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { return decisionHandler(.cancel) }
        if isLocal(url) { return decisionHandler(action.shouldPerformDownload ? .download : .allow) }
        if url.absoluteString == "about:blank" { return decisionHandler(.allow) }
        if ["http", "https", "mailto"].contains(url.scheme ?? "") { NSWorkspace.shared.open(url) }
        decisionHandler(.cancel)          // file:// from a Finder drop, and anything else
    }

    func webView(_ wv: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        let disposition = (response.response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Disposition") ?? ""
        let attachment = disposition.lowercased().hasPrefix("attachment")
        decisionHandler(attachment || !response.canShowMIMEType ? .download : .allow)
    }

    func webView(_ wv: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ wv: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webViewWebContentProcessDidTerminate(_ wv: WKWebView) {
        reloadPage()
    }

    // MARK: Downloads (Export CSV): a save panel, then a quiet subtitle while it streams

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                  suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = suggestedFilename.isEmpty ? "lto-catalog-all-files.csv" : suggestedFilename
        panel.directoryURL = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
        panel.beginSheetModal(for: window) { r in
            guard r == .OK, let url = panel.url else { return completionHandler(nil) }
            try? FileManager.default.removeItem(at: url)      // the panel already asked to replace it
            self.window.subtitle = "Saving \(url.lastPathComponent)…"
            completionHandler(url)
        }
    }

    func downloadDidFinish(_ download: WKDownload) {
        window.subtitle = server.note ?? ""
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        window.subtitle = server.note ?? ""
        let a = NSAlert()
        a.messageText = "The download did not finish"
        a.informativeText = error.localizedDescription
        a.beginSheetModal(for: window, completionHandler: nil)
    }

    // MARK: alert() / confirm() from the page, as sheets

    func webView(_ wv: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let a = NSAlert()
        a.messageText = message
        a.beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(_ wv: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let a = NSAlert()
        a.messageText = message
        a.addButton(withTitle: "OK")
        a.addButton(withTitle: "Cancel")
        a.beginSheetModal(for: window) { r in completionHandler(r == .alertFirstButtonReturn) }
    }

    func webView(_ wv: WKWebView, createWebViewWith config: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url {
            if isLocal(url) { wv.load(action.request) } else { NSWorkspace.shared.open(url) }
        }
        return nil
    }

    // MARK: Quit guard: never cut a tape job off mid-read

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard !quitting, let p = port else { return .terminateNow }
        quitting = true
        DispatchQueue.global().async {
            let act = activity(p) ?? "idle"
            DispatchQueue.main.async {
                if jobActivities.contains(act) { self.askToStop(port: p, act: act) } else { self.finishQuit() }
            }
        }
        return .terminateLater
    }

    func finishQuit() {
        DispatchQueue.global().async {
            self.server.stopOwned()
            DispatchQueue.main.async { NSApp.reply(toApplicationShouldTerminate: true) }
        }
    }

    func cancelQuit() {
        quitting = false
        NSApp.reply(toApplicationShouldTerminate: false)
    }

    func askToStop(port p: Int, act: String) {
        window.makeKeyAndOrderFront(nil)
        let a = NSAlert()
        switch act {
        case "scanning":
            // A plain scan can't be stopped (the server ignores stop for it), and it is short.
            a.messageText = "A tape scan is running. Quit when it finishes?"
            a.informativeText = "Reading a tape index only takes a few seconds."
            a.addButton(withTitle: "Quit When Done")
            a.addButton(withTitle: "Cancel")
        default:
            a.messageText = "A tape operation is running. Stop after the current read and quit?"
            a.informativeText = "Files already restored are kept. A stopped deep scan leaves the tape marked for another one."
            a.addButton(withTitle: "Stop and Quit")
            a.addButton(withTitle: "Cancel")
        }
        a.beginSheetModal(for: window) { r in
            guard r == .alertFirstButtonReturn else { return self.cancelQuit() }
            if act != "scanning" {
                DispatchQueue.global().async { _ = http("POST", port: p, path: "/api/drive/stop") }
            }
            self.showStopping(port: p, act: act)
        }
    }

    /// A small sheet while the job winds down. "Quit Now" never kills anything: the server keeps
    /// running on its lifeline until idle, so the job finishes its current step safely on its own.
    func showStopping(port p: Int, act: String) {
        let a = NSAlert()
        switch act {
        case "scanning":
            a.messageText = "Waiting for the scan to finish…"
            a.informativeText = "Reading a tape index only takes a few seconds.\n\nQuit Now closes the window; the scan finishes in the background."
        default:
            a.messageText = "Stopping the tape job…"
            a.informativeText = "The drive finishes its current read first. This can take a few minutes.\n\nQuit Now closes the window; the job finishes on its own in the background."
        }
        a.addButton(withTitle: "Quit Now")
        let spinner = NSProgressIndicator(frame: NSRect(x: 0, y: 0, width: 32, height: 32))
        spinner.style = .spinning
        spinner.startAnimation(nil)
        a.accessoryView = spinner
        var finished = false
        let timer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { t in
            DispatchQueue.global().async {
                let act = activity(p)
                DispatchQueue.main.async {
                    guard !finished, act == nil || act == "idle" else { return }
                    finished = true
                    t.invalidate()
                    self.window.endSheet(a.window)
                    self.finishQuit()
                }
            }
        }
        a.beginSheetModal(for: window) { _ in
            guard !finished else { return }       // ended by the timer: finishQuit is already running
            finished = true
            timer.invalidate()
            NSApp.reply(toApplicationShouldTerminate: true)    // Quit Now: the server finishes on its own
        }
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
