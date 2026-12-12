// MacMiniAgent: a native window around the local agent server.
// Starts `venv/bin/python src/server.py`, waits for it, shows ui/index.html in a
// WKWebView, and stops the server on quit. Build with ./build.sh.

import AppKit
import WebKit

let preferredPort: UInt16 = 8765

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate {
    var window: NSWindow!
    var webView: WKWebView!
    var server: Process?
    var port: UInt16 = preferredPort
    let token = UUID().uuidString.replacingOccurrences(of: "-", with: "")
    var repoPath = ""
    var logPath = ""

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMenu()

        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.setValue(false, forKey: "drawsBackground")

        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1100, height: 760),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered, defer: false)
        window.title = "MacMiniAgent"
        window.minSize = NSSize(width: 640, height: 420)
        window.contentView = webView
        window.setFrameAutosaveName("MacMiniAgentWindow")
        if !window.setFrameUsingName("MacMiniAgentWindow") { window.center() }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        startServer()
    }

    // MARK: Server

    func startServer() {
        guard let repo = Bundle.main.object(forInfoDictionaryKey: "AgentRepoPath") as? String else {
            return showStatus("Missing AgentRepoPath in Info.plist. Rebuild with build.sh.", error: true)
        }
        repoPath = repo
        let python = "\(repo)/venv/bin/python"
        guard FileManager.default.isExecutableFile(atPath: python) else {
            return showStatus("Python not found at \(python)", error: true)
        }

        port = isPortFree(preferredPort) ? preferredPort : freePort()
        showStatus("Starting agent…")

        try? FileManager.default.createDirectory(atPath: "\(repo)/logs", withIntermediateDirectories: true)
        logPath = "\(repo)/logs/ui-server.log"
        FileManager.default.createFile(atPath: logPath, contents: nil)
        let log = FileHandle(forWritingAtPath: logPath)

        let p = Process()
        p.executableURL = URL(fileURLWithPath: python)
        p.arguments = ["src/server.py", "--port", String(port)]
        p.currentDirectoryURL = URL(fileURLWithPath: repo)
        var env = ProcessInfo.processInfo.environment
        env["AGENT_UI_TOKEN"] = token
        env["PYTHONUNBUFFERED"] = "1"
        p.environment = env
        p.standardOutput = log
        p.standardError = log
        p.terminationHandler = { [weak self] proc in
            DispatchQueue.main.async {
                guard let self, self.server === proc, !self.quitting else { return }
                self.showStatus("The agent server stopped (exit \(proc.terminationStatus)). See \(self.logPath)", error: true)
            }
        }

        do { try p.run() } catch {
            return showStatus("Could not start server: \(error.localizedDescription)", error: true)
        }
        server = p
        waitForServer(deadline: Date().addingTimeInterval(90))
    }

    func waitForServer(deadline: Date) {
        guard let server, server.isRunning else { return }
        let url = URL(string: "http://127.0.0.1:\(port)/api/health")!
        URLSession.shared.dataTask(with: url) { [weak self] _, response, _ in
            DispatchQueue.main.async {
                guard let self else { return }
                if (response as? HTTPURLResponse)?.statusCode == 200 {
                    self.webView.load(URLRequest(url: URL(string: "http://127.0.0.1:\(self.port)/#token=\(self.token)")!))
                } else if Date() < deadline {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { self.waitForServer(deadline: deadline) }
                } else {
                    self.showStatus("The server didn't start in time. See \(self.logPath)", error: true)
                }
            }
        }.resume()
    }

    var quitting = false

    func applicationWillTerminate(_ notification: Notification) {
        quitting = true
        guard let server, server.isRunning else { return }
        server.terminate()  // SIGTERM: uvicorn shuts down and closes MCP sessions
        let deadline = Date().addingTimeInterval(5)
        while server.isRunning && Date() < deadline { usleep(50_000) }
        if server.isRunning { kill(server.processIdentifier, SIGKILL) }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    // MARK: Status page

    func showStatus(_ message: String, error: Bool = false) {
        let escaped = message
            .replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;")
        let color = error ? "#b3261e" : "#75716a"
        let spinner = error ? "" : "<div class='s'></div>"
        let html = """
        <html><head><style>
          body{font:14px -apple-system,sans-serif;display:flex;align-items:center;justify-content:center;
               height:100vh;margin:0;color:\(color);background:#faf9f7;gap:10px;padding:24px;text-align:center}
          @media (prefers-color-scheme: dark){body{background:#1e1d1b}}
          .s{width:14px;height:14px;border:2px solid #ccc;border-top-color:#c4623d;border-radius:50%;animation:r .8s linear infinite}
          @keyframes r{to{transform:rotate(360deg)}}
        </style></head><body>\(spinner)<div>\(escaped)</div></body></html>
        """
        webView.loadHTMLString(html, baseURL: nil)
    }

    // MARK: Web view delegates

    // Open external links in the default browser.
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if let url = action.request.url, let host = url.host,
           !(host == "127.0.0.1" || host == "localhost") {
            NSWorkspace.shared.open(url)
            return decisionHandler(.cancel)
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url { NSWorkspace.shared.open(url) }
        return nil
    }

    // window.confirm(): used by "Delete chat".
    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "Delete")
        alert.addButton(withTitle: "Cancel")
        alert.beginSheetModal(for: window) { completionHandler($0 == .alertFirstButtonReturn) }
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.beginSheetModal(for: window) { _ in completionHandler() }
    }

    // MARK: Menu

    @objc func reload(_ sender: Any?) { webView.reload() }

    @objc func restartServer(_ sender: Any?) {
        quitting = true
        server?.terminate()
        server?.waitUntilExit()
        quitting = false
        startServer()
    }

    @objc func showLog(_ sender: Any?) {
        NSWorkspace.shared.open(URL(fileURLWithPath: logPath))
    }

    func buildMenu() {
        let main = NSMenu()

        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "About MacMiniAgent", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Hide MacMiniAgent", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(withTitle: "Quit MacMiniAgent", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        main.addItem(appItem)

        let editItem = NSMenuItem()
        let edit = NSMenu(title: "Edit")
        edit.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        edit.addItem(.separator())
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit
        main.addItem(editItem)

        let viewItem = NSMenuItem()
        let view = NSMenu(title: "Agent")
        view.addItem(withTitle: "Reload", action: #selector(reload(_:)), keyEquivalent: "r")
        view.addItem(withTitle: "Restart Agent Server", action: #selector(restartServer(_:)), keyEquivalent: "R")
        view.addItem(withTitle: "Show Server Log", action: #selector(showLog(_:)), keyEquivalent: "l")
        viewItem.submenu = view
        main.addItem(viewItem)

        let windowItem = NSMenuItem()
        let windowMenu = NSMenu(title: "Window")
        windowMenu.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windowMenu.addItem(withTitle: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        windowItem.submenu = windowMenu
        main.addItem(windowItem)
        NSApp.windowsMenu = windowMenu

        NSApp.mainMenu = main
    }
}

// MARK: Ports

func bindLoopback(_ port: UInt16) -> (Int32, UInt16)? {
    let fd = socket(AF_INET, SOCK_STREAM, 0)
    guard fd >= 0 else { return nil }
    var addr = sockaddr_in()
    addr.sin_family = sa_family_t(AF_INET)
    addr.sin_port = port.bigEndian
    addr.sin_addr.s_addr = inet_addr("127.0.0.1")
    let ok = withUnsafePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) }
    }
    guard ok == 0 else { close(fd); return nil }
    var len = socklen_t(MemoryLayout<sockaddr_in>.size)
    _ = withUnsafeMutablePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { getsockname(fd, $0, &len) }
    }
    return (fd, UInt16(bigEndian: addr.sin_port))
}

func isPortFree(_ port: UInt16) -> Bool {
    guard let (fd, _) = bindLoopback(port) else { return false }
    close(fd)
    return true
}

func freePort() -> UInt16 {
    guard let (fd, port) = bindLoopback(0) else { return preferredPort }
    close(fd)
    return port
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
