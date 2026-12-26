// 微信/企微连接器 — native macOS shell for local, receive-only message analysis.
// First launch: auto-locate WeChat data, reuse/acquire keys, start services, register MCP into local agent tools.
// Receive-only: this app has no way to send WeChat messages. Tokens/keys are never logged.
import Cocoa
import WebKit

let HOME = FileManager.default.homeDirectoryForCurrentUser.path
let BUNDLE = Bundle.main.bundleURL.path
let PAYLOAD: String = {
    let candidates = ["\(BUNDLE)/Contents/Resources/payload",
                      (Bundle.main.resourceURL?.appendingPathComponent("payload").path) ?? ""]
    for c in candidates where FileManager.default.fileExists(atPath: "\(c)/setup/bootstrap.sh") { return c }
    // Dev / source-tree fallback: run from the repo that contains this .app's build.
    let fromDist = (Bundle.main.bundleURL.deletingLastPathComponent().deletingLastPathComponent().path)
    if FileManager.default.fileExists(atPath: "\(fromDist)/setup/bootstrap.sh") { return fromDist }
    return candidates[0]
}()
let MANAGED_ROOT = "\(HOME)/.local/share/wechatdesk/runtime"
let TOKEN_FILE = "\(HOME)/.config/wechat-frontend/gateway-token"
let BASE = "http://127.0.0.1:8088"
let READER_URL = "http://127.0.0.1:5678/"
let LA_DIR = "\(HOME)/Library/LaunchAgents"
let READER_LABEL = "com.gly.wechatreader.serve"
let FRONT_LABEL = "com.gly.wechatfrontend"
let KEEP_LABEL = "com.gly.wechatkeepalive"
let UID_STR = String(getuid())

func platformRoot() -> String {
    if let p = UserDefaults.standard.string(forKey: "PlatformRoot"), !p.isEmpty,
       FileManager.default.fileExists(atPath: "\(p)/wechat-realtime-reader/bin/wechat-reader") { return p }
    if FileManager.default.fileExists(atPath: "\(HOME)/wechat-platform/wechat-realtime-reader/bin/wechat-reader") {
        return "\(HOME)/wechat-platform"
    }
    return MANAGED_ROOT
}

func readToken() -> String {
    (try? String(contentsOfFile: TOKEN_FILE, encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
}

@discardableResult
func run(_ exe: String, _ args: [String], env: [String: String]? = nil) -> Int32 {
    let p = Process(); p.executableURL = URL(fileURLWithPath: exe); p.arguments = args
    p.standardOutput = FileHandle.nullDevice; p.standardError = FileHandle.nullDevice
    if let env = env { var e = ProcessInfo.processInfo.environment; e.merge(env) { _, n in n }; p.environment = e }
    do { try p.run() } catch { return -1 }
    p.waitUntilExit(); return p.terminationStatus
}

enum Backend {
    static func loaded(_ label: String) -> Bool { run("/bin/launchctl", ["print", "gui/\(UID_STR)/\(label)"]) == 0 }
    static func restart(_ label: String) { run("/bin/launchctl", ["kickstart", "-k", "gui/\(UID_STR)/\(label)"]) }
    static func stop(_ label: String) { run("/bin/launchctl", ["bootout", "gui/\(UID_STR)/\(label)"]) }
}

let session: URLSession = {
    let c = URLSessionConfiguration.ephemeral
    c.connectionProxyDictionary = [:]
    c.timeoutIntervalForRequest = 4
    return URLSession(configuration: c)
}()

func httpStatus(_ url: String, token: String? = nil) async -> Int {
    var req = URLRequest(url: URL(string: url)! )
    if let t = token, !t.isEmpty { req.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization") }
    do { let (_, resp) = try await session.data(for: req); return (resp as? HTTPURLResponse)?.statusCode ?? 0 }
    catch { return 0 }
}

/// Streaming runner for bootstrap / capture scripts. Parses @@step / @@need / @@done lines.
final class ScriptRunner {
    private var proc: Process?
    private var pipe: Pipe?
    var onLine: ((String) -> Void)?
    var onDone: ((Int32) -> Void)?

    func start(_ exe: String, _ args: [String], env: [String: String]) {
        let p = Process(); p.executableURL = URL(fileURLWithPath: exe); p.arguments = args
        var e = ProcessInfo.processInfo.environment; e.merge(env) { _, n in n }; p.environment = e
        let pipe = Pipe(); p.standardOutput = pipe; p.standardError = pipe
        self.pipe = pipe; self.proc = p
        pipe.fileHandleForReading.readabilityHandler = { [weak self] h in
            let data = h.availableData
            if data.isEmpty { return }
            guard let s = String(data: data, encoding: .utf8) else { return }
            for line in s.split(separator: "\n", omittingEmptySubsequences: false) {
                let t = String(line)
                if !t.isEmpty { DispatchQueue.main.async { self?.onLine?(t) } }
            }
        }
        p.terminationHandler = { [weak self] proc in
            DispatchQueue.main.async {
                self?.pipe?.fileHandleForReading.readabilityHandler = nil
                self?.onDone?(proc.terminationStatus)
            }
        }
        do { try p.run() } catch {
            DispatchQueue.main.async { self.onDone?(-1) }
        }
    }
    func cancel() { proc?.terminate() }
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler, NSWindowDelegate {
    var window: NSWindow!
    var web: WKWebView!
    var panel: NSPanel?
    var panelWeb: WKWebView?
    var statusItem: NSStatusItem!
    var ready = false
    var pendingPath = "/sidebar"
    var bootLines: [(id: String, status: String, text: String)] = []
    var bootNeed: (code: String, text: String)?
    var bootExtra: [String] = []
    var runner: ScriptRunner?
    var mode: String = "boot"   // boot | capture | qq
    let qqBridge = QQBridge()
    var qqPendingAccount: String?
    var qqPendingDBPath: String?
    var hideDockOnClose: Bool = {
        if UserDefaults.standard.object(forKey: "HideDockOnClose") == nil {
            return true
        }
        return UserDefaults.standard.bool(forKey: "HideDockOnClose")
    }()
    var dockMenuItem: NSMenuItem?

    func makeConfig() -> WKWebViewConfiguration {
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()
        cfg.userContentController.add(self, name: "wfCopy")
        cfg.userContentController.add(self, name: "wfSetup")
        cfg.preferences.javaScriptCanOpenWindowsAutomatically = false
        return cfg
    }

    func applicationDidFinishLaunching(_ n: Notification) {
        _ = NSApp.setActivationPolicy(.regular)
        buildMenu(); buildStatusItem()
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 520, height: 720),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "微信/企微连接器"
        window.minSize = NSSize(width: 400, height: 520)
        window.setFrameAutosaveName("SidebarMainWindow")
        if window.frame.origin == .zero { window.center() }
        window.delegate = self
        web = WKWebView(frame: window.contentView!.bounds, configuration: makeConfig())
        web.autoresizingMask = [.width, .height]
        web.navigationDelegate = self; web.uiDelegate = self
        window.contentView!.addSubview(web)
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        qqBridge.tryAutoStartMirrorIfAuthorized()
        Task { await self.boot() }
    }

    // MARK: progress UI
    func esc(_ s: String) -> String {
        s.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;").replacingOccurrences(of: ">", with: "&gt;")
    }
    func showProgress(title: String, error: Bool = false, actions: [(String, String)] = []) {
        let items = bootLines.map { row -> String in
            let icon: String
            switch row.status {
            case "ok": icon = "✓"
            case "warn": icon = "!"
            case "fail": icon = "✗"
            case "skip": icon = "–"
            default: icon = "…"
            }
            let color: String
            switch row.status {
            case "ok": color = "#07c160"
            case "warn": color = "#d48806"
            case "fail": color = "#e5484d"
            default: color = "#6b7280"
            }
            return "<li style=\"color:\(color)\"><b>\(icon)</b> \(esc(row.text))</li>"
        }.joined()
        let extra = bootExtra.map { "<p style=\"color:#6b7280;font-size:12px;margin:2px 0\">\(esc($0))</p>" }.joined()
        var needHTML = ""
        if let n = bootNeed {
            needHTML = "<div style=\"margin:16px 0;padding:12px 14px;background:#fff7e6;border:1px solid #ffd591;border-radius:10px\">" +
                       "<p style=\"margin:0 0 8px;color:#873800\"><b>需要你操作一步</b></p>" +
                       "<p style=\"margin:0;color:#1d2129\">\(esc(n.text))</p></div>"
        }
        let btns = actions.map { a in
            "<button onclick=\"webkit.messageHandlers.wfSetup.postMessage('\(a.1)')\" " +
            "style=\"margin:4px 8px 4px 0;padding:8px 16px;border:0;border-radius:8px;background:#07c160;color:#fff;font:14px -apple-system,'PingFang SC';cursor:pointer\">\(esc(a.0))</button>"
        }.joined()
        let html = """
        <!doctype html><meta charset="utf-8"><body style="font:15px -apple-system,'PingFang SC';margin:0;background:#f5f6f8;color:#1d2129">
        <div style="max-width:640px;margin:40px auto;padding:0 24px">
          <h2 style="color:\(error ? "#e5484d" : "#07c160")">\(esc(title))</h2>
          <ul style="line-height:1.9;padding-left:4px;list-style:none">\(items)</ul>
          \(extra)\(needHTML)
          <div style="margin-top:12px">\(btns)</div>
          <p style="color:#6b7280;font-size:12px;margin-top:24px">只读：只读取本机微信数据并展示，没有发送功能。密钥和令牌不会显示。</p>
        </div></body>
        """
        web.loadHTMLString(html, baseURL: nil)
    }

    func upsertStep(id: String, status: String, text: String) {
        if let i = bootLines.firstIndex(where: { $0.id == id }) {
            bootLines[i] = (id, status, text)
        } else {
            bootLines.append((id, status, text))
        }
    }

    // MARK: boot
    func boot() async {
        mode = "boot"
        bootLines = []; bootNeed = nil; bootExtra = []
        await MainActor.run { self.showProgress(title: "正在准备…") }
        // Fast path: services already healthy → skip the full bootstrap.
        let tok = readToken()
        // Only take the fast path when the install in use is current (has the agent/MCP module);
        // an older install (e.g. v1.1.x source clone) goes through bootstrap, which switches to the bundled runtime.
        let current = FileManager.default.fileExists(atPath: "\(platformRoot())/wechat-frontend/app/sources/registry.py")
            && FileManager.default.fileExists(atPath: "\(platformRoot())/wechat-frontend/app/sources/qq.py")
            && FileManager.default.fileExists(atPath: "\(platformRoot())/setup/qq-decrypt")
        let installedVersion = (try? String(contentsOfFile: "\(platformRoot())/VERSION"))?.trimmingCharacters(in: .whitespacesAndNewlines)
        let payloadVersion = (try? String(contentsOfFile: "\(PAYLOAD)/VERSION"))?.trimmingCharacters(in: .whitespacesAndNewlines)
        if !tok.isEmpty && current && installedVersion == payloadVersion {
            let h = await httpStatus("\(BASE)/api/health", token: tok)
            let sources = await httpStatus("\(BASE)/api/sources", token: tok)
            if h == 200 && sources == 200 {
                await self.syncWindowBehaviorFromGateway()
                await MainActor.run {
                    self.upsertStep(id: "ready", status: "ok", text: "后台服务已就绪")
                    self.ready = true; self.load(self.pendingPath)
                }
                // Soft: keep agent registrations up to date in the background.
                DispatchQueue.global(qos: .utility).async { self.runAgentsAuto() }
                return
            }
        }
        await MainActor.run { self.startBootstrap() }
    }

    func startBootstrap(personal: Bool = false) {
        mode = "boot"; bootLines = []; bootNeed = nil; bootExtra = []
        showProgress(title: "首次启动 · 自动配置")
        let script = "\(PAYLOAD)/setup/bootstrap.sh"
        guard FileManager.default.isExecutableFile(atPath: script) else {
            upsertStep(id: "env", status: "fail", text: "安装包不完整：找不到 setup/bootstrap.sh")
            showProgress(title: "无法启动", error: true, actions: [("重试", "retry")])
            return
        }
        var env: [String: String] = [
            "WD_PAYLOAD": PAYLOAD,
            "WD_HOME": HOME,
            "WD_ROOT": platformRoot() == MANAGED_ROOT ? MANAGED_ROOT : platformRoot(),
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        ]
        if personal { env["WD_SETUP_PERSONAL"] = "1" }
        // Reuse keys from a previous install on this Mac when possible (same account).
        let live = "\(HOME)/.config/wechat-realtime-reader"
        if !FileManager.default.fileExists(atPath: "\(live)/keys.json"),
           FileManager.default.fileExists(atPath: "\(HOME)/.config/wechat-realtime-reader/keys.json") {
            // no-op: live IS the default
        }
        // Prefer importing from the already-running production config when testing under a scratch HOME
        // is not in play; on a normal machine the live config is what we want.
        if FileManager.default.fileExists(atPath: "\(live)/keys.json") {
            env["WD_IMPORT_KEYS_FROM"] = live
        }
        let r = ScriptRunner()
        r.onLine = { [weak self] line in self?.handleBootLine(line) }
        r.onDone = { [weak self] code in self?.handleBootDone(code) }
        runner = r
        r.start("/bin/bash", [script], env: env)
    }

    func startCapture() {
        mode = "capture"; bootLines = []; bootNeed = nil; bootExtra = []
        showProgress(title: "抓取微信数据库密钥")
        let script = "\(PAYLOAD)/setup/capture-gui.sh"
        guard FileManager.default.isExecutableFile(atPath: script) else {
            upsertStep(id: "env", status: "fail", text: "安装包不完整：找不到 setup/capture-gui.sh")
            showProgress(title: "无法抓取", error: true, actions: [("返回", "retry")])
            return
        }
        let root = platformRoot()
        let env: [String: String] = [
            "WD_ROOT": root, "WD_HOME": HOME, "WD_READER_LABEL": READER_LABEL,
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        ]
        let r = ScriptRunner(); runner = r
        r.onLine = { [weak self] line in self?.handleBootLine(line) }
        r.onDone = { [weak self] code in
            if code == 0 {
                self?.upsertStep(id: "done", status: "ok", text: "抓取完成，正在继续启动…")
                self?.showProgress(title: "密钥就绪")
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) { self?.startBootstrap() }
            } else if code == 10 {
                // need already shown
            } else {
                self?.showProgress(title: "抓取未完成", error: true,
                                   actions: [("重试", "capture"), ("取消，返回启动", "retry")])
            }
        }
        r.start("/bin/bash", [script], env: env)
    }

    func handleBootLine(_ line: String) {
        if line.hasPrefix("@@step\t") {
            let parts = line.split(separator: "\t", maxSplits: 3, omittingEmptySubsequences: false).map(String.init)
            guard parts.count >= 4 else { return }
            upsertStep(id: parts[1], status: parts[2], text: parts[3])
            showProgress(title: mode == "capture" ? "抓取微信数据库密钥" : "首次启动 · 自动配置")
        } else if line.hasPrefix("@@need\t") {
            let parts = line.split(separator: "\t", maxSplits: 2, omittingEmptySubsequences: false).map(String.init)
            guard parts.count >= 3 else { return }
            bootNeed = (parts[1], parts[2])
            showProgress(title: mode == "capture" ? "抓取微信数据库密钥" : "首次启动 · 自动配置",
                         actions: actionsForNeed(parts[1]))
        } else if line.hasPrefix("@@root\t") {
            let root = String(line.dropFirst(7))
            if !root.isEmpty {
                UserDefaults.standard.set(root, forKey: "PlatformRoot")
            }
        } else if line.hasPrefix("@@done\t") {
            // handled in onDone
        } else {
            let t = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if !t.isEmpty && !t.contains("token=") && !t.lowercased().contains("bearer ") {
                bootExtra.append(t)
                if bootExtra.count > 8 { bootExtra.removeFirst() }
                showProgress(title: mode == "capture" ? "抓取微信数据库密钥" : "首次启动 · 自动配置")
            }
        }
    }

    func actionsForNeed(_ code: String) -> [(String, String)] {
        switch code {
        case "keys", "keys_failed":
            return [("开始抓取密钥", "capture"), ("稍后重试", "retry")]
        case "wechat_quit":
            return [("我已退出，继续", "capture"), ("取消", "retry")]
        case "data_permission":
            return [("打开系统设置", "open_fda"), ("在访达中显示读取器", "reveal_reader"), ("我已授权，重试", "retry")]
        case "clt":
            return [("安装命令行工具", "install_clt"), ("我已装好，重试", "retry")]
        case "wechat_missing":
            return [("打开 App Store 搜索微信", "open_wechat_store"), ("我已安装，重试", "retry")]
        case "wechat_login":
            return [("打开微信", "open_wechat"), ("我已登录，重试", "retry")]
        default:
            return [("重试", "retry")]
        }
    }

    func handleBootDone(_ code: Int32) {
        if code == 0 {
            upsertStep(id: "done", status: "ok", text: "配置完成，正在打开界面…")
            showProgress(title: "就绪")
            Task { await self.waitReady() }
        } else if code == 10 {
            // need already rendered with actions
        } else {
            showProgress(title: "启动未完成", error: true, actions: [("重试", "retry")])
        }
    }

    func waitReady() async {
        var readerUp = false, health = 0
        for i in 0..<60 {
            if !readerUp { readerUp = await httpStatus(READER_URL) > 0 }
            health = await httpStatus("\(BASE)/api/health", token: readToken())
            if health == 200 { break }
            if i == 20 && health == 0 { Backend.restart(FRONT_LABEL) }
            try? await Task.sleep(nanoseconds: 1_000_000_000)
        }
        if health == 200 {
            await self.syncWindowBehaviorFromGateway()
            await MainActor.run { self.ready = true; self.load(self.pendingPath) }
            DispatchQueue.global(qos: .utility).async { self.runAgentsAuto() }
        } else {
            await MainActor.run {
                self.upsertStep(id: "ready", status: "fail",
                                text: readerUp ? "网关健康检查失败（HTTP \(health)）" : "读取服务无响应")
                self.showProgress(title: "服务未就绪", error: true,
                                  actions: [("重启后台服务", "restart"), ("重试启动", "retry")])
            }
        }
    }

    func runAgentsAuto() {
        let root = platformRoot()
        let py = "\(root)/wechat-frontend/.venv/bin/python"
        let reg = "\(root)/wechat-frontend/app/agent_register.py"
        let bin = "\(root)/wechat-realtime-reader/bin/wechat-reader"
        guard FileManager.default.isExecutableFile(atPath: py),
              FileManager.default.fileExists(atPath: reg),
              FileManager.default.fileExists(atPath: "\(HOME)/.config/wechat-realtime-reader/source-config.json"),
              FileManager.default.fileExists(atPath: "\(HOME)/.config/wechat-realtime-reader/keys.json") else { return }
        _ = run(py, [reg, "auto", "--bin", bin, "--config-dir", "\(HOME)/.config/wechat-realtime-reader"])
    }

    // MARK: load UI
    func load(_ path: String, in view: WKWebView? = nil) {
        let target = view ?? web!
        guard ready else { pendingPath = path; return }
        let token = readToken()
        var props: [HTTPCookiePropertyKey: Any] = [
            .name: "wf_gateway", .value: token, .domain: "127.0.0.1", .path: "/",
            .expires: Date().addingTimeInterval(86400 * 365), HTTPCookiePropertyKey("HttpOnly"): "TRUE",
        ]
        props[.sameSitePolicy] = HTTPCookieStringPolicy.sameSiteStrict
        let url = URL(string: BASE + path)!
        if let cookie = HTTPCookie(properties: props), !token.isEmpty {
            WKWebsiteDataStore.default().httpCookieStore.setCookie(cookie) { target.load(URLRequest(url: url)) }
        } else {
            target.load(URLRequest(url: url))
        }
    }

    // MARK: menus
    func buildMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem(); main.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "关于 微信/企微连接器", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "设置…", action: #selector(openSettings), keyEquivalent: ",")
        appMenu.addItem(withTitle: "重新运行首次配置…", action: #selector(rerunSetup), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "隐藏 微信/企微连接器", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "退出并停止后台服务", action: #selector(quitAndStop), keyEquivalent: "")
        appMenu.addItem(withTitle: "退出 微信/企微连接器", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu

        let editItem = NSMenuItem(); main.addItem(editItem)
        let edit = NSMenu(title: "编辑")
        edit.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        edit.addItem(.separator())
        edit.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit

        let viewItem = NSMenuItem(); main.addItem(viewItem)
        let view = NSMenu(title: "视图")
        view.addItem(withTitle: "连接器浮窗", action: #selector(openSidebarInMain), keyEquivalent: "2")
        view.addItem(withTitle: "连接器浮窗（置顶小窗）", action: #selector(togglePanel), keyEquivalent: "3")
        view.addItem(withTitle: "设置", action: #selector(openSettings), keyEquivalent: "")
        view.addItem(.separator())
        view.addItem(withTitle: "重新加载", action: #selector(reloadPage), keyEquivalent: "r")
        view.addItem(withTitle: "重启后台服务", action: #selector(restartBackend), keyEquivalent: "")
        viewItem.submenu = view

        let winItem = NSMenuItem(); main.addItem(winItem)
        let win = NSMenu(title: "窗口")
        win.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        win.addItem(withTitle: "关闭", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        winItem.submenu = win
        NSApp.windowsMenu = win
        NSApp.mainMenu = main
    }

    func buildStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let b = statusItem.button {
            if let img = NSImage(systemSymbolName: "bubble.left.and.text.bubble.right", accessibilityDescription: "微信/企微连接器") {
                img.isTemplate = true; b.image = img
            } else { b.title = "微" }
        }
        let m = NSMenu()
        m.addItem(withTitle: "显示/隐藏主窗口", action: #selector(toggleWindow), keyEquivalent: "")
        m.addItem(withTitle: "连接器浮窗", action: #selector(openSidebarInMain), keyEquivalent: "")
        m.addItem(withTitle: "连接器浮窗（置顶小窗）", action: #selector(togglePanel), keyEquivalent: "")
        m.addItem(withTitle: "设置…", action: #selector(openSettings), keyEquivalent: "")
        m.addItem(.separator())
        let dockItem = NSMenuItem(title: "关闭窗口后隐藏 Dock 图标", action: #selector(toggleHideDockOnClose), keyEquivalent: "")
        dockItem.state = hideDockOnClose ? .on : .off
        m.addItem(dockItem)
        dockMenuItem = dockItem
        m.addItem(.separator())
        m.addItem(withTitle: "重启后台服务", action: #selector(restartBackend), keyEquivalent: "")
        m.addItem(withTitle: "重新运行首次配置…", action: #selector(rerunSetup), keyEquivalent: "")
        m.addItem(.separator())
        m.addItem(withTitle: "退出（后台服务保持运行）", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "")
        m.addItem(withTitle: "退出并停止后台服务", action: #selector(quitAndStop), keyEquivalent: "")
        statusItem.menu = m
    }

    func hideMainToTrayIfNeeded() {
        guard hideDockOnClose else { return }
        let apply = {
            guard !self.window.isVisible else { return }
            if !(self.panel?.isVisible ?? false) {
                NSApp.deactivate()
            }
            _ = NSApp.setActivationPolicy(.accessory)
        }
        DispatchQueue.main.async(execute: apply)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.08, execute: apply)
    }

    func setHideDockOnClose(_ enabled: Bool, syncBackend: Bool = false) {
        hideDockOnClose = enabled
        UserDefaults.standard.set(enabled, forKey: "HideDockOnClose")
        dockMenuItem?.state = enabled ? .on : .off
        if !enabled {
            if NSApp.activationPolicy() != .regular {
                _ = NSApp.setActivationPolicy(.regular)
            }
        } else if !window.isVisible {
            hideMainToTrayIfNeeded()
        }
        if syncBackend {
            Task {
                var req = URLRequest(url: URL(string: "\(BASE)/api/ui-config")!)
                req.httpMethod = "PUT"
                req.setValue("Bearer \(readToken())", forHTTPHeaderField: "Authorization")
                req.setValue("application/json", forHTTPHeaderField: "Content-Type")
                req.httpBody = try? JSONSerialization.data(withJSONObject: ["hide_dock_on_close": enabled])
                _ = try? await session.data(for: req)
                await MainActor.run {
                    if self.window.isVisible, self.web.url?.path == "/settings" {
                        self.web.reload()
                    }
                }
            }
        }
    }

    func syncWindowBehaviorFromGateway() async {
        let tok = readToken()
        guard !tok.isEmpty else { return }
        var req = URLRequest(url: URL(string: "\(BASE)/api/ui-config")!)
        req.setValue("Bearer \(tok)", forHTTPHeaderField: "Authorization")
        guard let (data, resp) = try? await session.data(for: req),
              (resp as? HTTPURLResponse)?.statusCode == 200,
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let val = obj["hide_dock_on_close"] as? Bool else { return }
        await MainActor.run {
            self.setHideDockOnClose(val, syncBackend: false)
        }
    }

    @objc func toggleHideDockOnClose() {
        setHideDockOnClose(!hideDockOnClose, syncBackend: true)
    }

    func showMain() {
        if NSApp.activationPolicy() != .regular {
            _ = NSApp.setActivationPolicy(.regular)
        }
        if NSApp.isHidden {
            NSApp.unhide(nil)
        }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) {
            self.window.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
        }
    }
    @objc func toggleWindow() {
        if window.isVisible && NSApp.isActive {
            window.orderOut(nil)
            hideMainToTrayIfNeeded()
        } else {
            showMain()
        }
    }
    @objc func openSidebarInMain() { showMain(); load("/sidebar") }
    @objc func openSettings() { showMain(); load("/settings") }
    @objc func reloadPage() { if ready { web.reload() } else { Task { await boot() } } }
    @objc func rerunSetup() {
        ready = false; showMain(); startBootstrap()
    }
    @objc func restartBackend() {
        ready = false; showMain()
        bootLines = [(id: "restart", status: "run", text: "正在重启后台服务…")]
        showProgress(title: "重启中")
        Backend.restart(READER_LABEL); Backend.restart(FRONT_LABEL)
        Task { try? await Task.sleep(nanoseconds: 1_500_000_000); await self.waitReady() }
    }
    @objc func quitAndStop() {
        let a = NSAlert()
        a.messageText = "退出并停止后台服务？"
        a.informativeText = "会停止读取服务和网关（launchd）。停止后浏览器/飞书秒搭也无法访问，直到下次打开本应用。微信本身不受影响。"
        a.addButton(withTitle: "停止并退出"); a.addButton(withTitle: "取消")
        if a.runModal() == .alertFirstButtonReturn {
            Backend.stop(FRONT_LABEL); Backend.stop(READER_LABEL)
            NSApp.terminate(nil)
        }
    }

    @objc func togglePanel() {
        if let p = panel, p.isVisible { p.orderOut(nil); return }
        if panel == nil {
            let p = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 400, height: 780),
                            styleMask: [.titled, .closable, .resizable, .utilityWindow], backing: .buffered, defer: false)
            p.title = "微信/企微连接器 · 浮窗"; p.level = .floating; p.isFloatingPanel = true
            p.hidesOnDeactivate = false
            p.delegate = self
            p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
            p.setFrameAutosaveName("CompanionPanel")
            if p.frame.origin == .zero, let s = NSScreen.main {
                p.setFrameTopLeftPoint(NSPoint(x: s.visibleFrame.maxX - 420, y: s.visibleFrame.maxY - 20))
            }
            let w = WKWebView(frame: p.contentView!.bounds, configuration: makeConfig())
            w.autoresizingMask = [.width, .height]
            w.navigationDelegate = self; w.uiDelegate = self
            p.contentView!.addSubview(w)
            panel = p; panelWeb = w
        }
        panel!.orderFront(nil)
        if let w = panelWeb { load("/sidebar", in: w) }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        sender.orderOut(nil)
        if sender === window || !window.isVisible {
            hideMainToTrayIfNeeded()
        }
        return false
    }
    func applicationShouldHandleReopen(_ s: NSApplication, hasVisibleWindows: Bool) -> Bool { showMain(); return true }
    func applicationShouldTerminateAfterLastWindowClosed(_ s: NSApplication) -> Bool { false }

    // MARK: WebView + JS bridge
    func isLocal(_ url: URL?) -> Bool {
        guard let u = url else { return true }
        if u.scheme == "about" || u.scheme == "data" || u.scheme == "blob" { return true }
        return u.host == "127.0.0.1" || u.host == "localhost"
    }
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if !isLocal(action.request.url), action.navigationType == .linkActivated, let u = action.request.url {
            NSWorkspace.shared.open(u); decisionHandler(.cancel); return
        }
        decisionHandler(.allow)
    }
    func webView(_ webView: WKWebView, createWebViewWith c: WKWebViewConfiguration, for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let u = action.request.url {
            if isLocal(u) { webView.load(action.request) } else { NSWorkspace.shared.open(u) }
        }
        return nil
    }
    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let a = NSAlert(); a.messageText = message; a.addButton(withTitle: "好"); a.runModal(); completionHandler()
    }
    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let a = NSAlert(); a.messageText = message; a.addButton(withTitle: "确定"); a.addButton(withTitle: "取消")
        completionHandler(a.runModal() == .alertFirstButtonReturn)
    }
    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let a = NSAlert(); a.messageText = prompt
        let f = NSTextField(frame: NSRect(x: 0, y: 0, width: 300, height: 24)); f.stringValue = defaultText ?? ""
        a.accessoryView = f; a.addButton(withTitle: "确定"); a.addButton(withTitle: "取消")
        completionHandler(a.runModal() == .alertFirstButtonReturn ? f.stringValue : nil)
    }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { handleLoadError(webView, error) }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { handleLoadError(webView, error) }
    func handleLoadError(_ v: WKWebView, _ e: Error) {
        if (e as NSError).code == NSURLErrorCancelled { return }
        if v === web {
            bootLines = [(id: "page", status: "fail", text: "页面加载失败：\(e.localizedDescription)")]
            showProgress(title: "加载失败", error: true, actions: [("重启后台服务", "restart"), ("重试", "retry")])
        }
    }

    func userContentController(_ c: WKUserContentController, didReceive message: WKScriptMessage) {
        if message.name == "wfCopy", let s = message.body as? String {
            NSPasteboard.general.clearContents(); NSPasteboard.general.setString(s, forType: .string)
            return
        }
        guard message.name == "wfSetup", let cmd = message.body as? String else { return }
        switch cmd {
        case "retry": ready = false; startBootstrap()
        case "capture": ready = false; startCapture()
        case "personal_setup": ready = false; startBootstrap(personal: true)
        case "wecom_connect": firstClientConnect("wecom")
        case "wecom_allow": allowClientDirectory("wecom")
        case "wecom_restore": restoreClient("wecom")
        case "qq_connect": startQQOneClickWizard()
        case "qq_allow": allowQQDirectoryDirectly()
        case "qq_restore": restoreClient("qq")
        case "qq_wizard_continue": startQQOneClickWizard()
        case "qq_wizard_capture": confirmAndRunQQCapture()
        case "qq_wizard_back": ready = true; load("/settings")
        case "dock_hide:1": setHideDockOnClose(true, syncBackend: false)
        case "dock_hide:0": setHideDockOnClose(false, syncBackend: false)
        case "open_qq_privacy":
            if let u = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles") {
                NSWorkspace.shared.open(u)
            }
        case "restart": restartBackend()
        case "open_fda":
            if let u = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles") {
                NSWorkspace.shared.open(u)
            }
        case "reveal_reader":
            let bin = "\(platformRoot())/wechat-realtime-reader/bin/wechat-reader"
            NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: bin)])
        case "install_clt":
            _ = run("/usr/bin/xcode-select", ["--install"])
        case "open_wechat":
            NSWorkspace.shared.open(URL(fileURLWithPath: "/Applications/WeChat.app"))
        case "open_wechat_store":
            if let u = URL(string: "macappstore://search.itunes.apple.com/WebObjects/MZSearch.woa/wa/search?q=%E5%BE%AE%E4%BF%A1") {
                NSWorkspace.shared.open(u)
            }
        default: break
        }
    }

    func clientMeta(_ source: String) -> (label: String, bundleId: String, appPath: String, container: String) {
        if source == "qq" {
            return ("QQ", "com.tencent.qq", "/Applications/QQ.app", "\(HOME)/Library/Containers/com.tencent.qq/Data")
        }
        return ("企业微信", "com.tencent.WeWorkMac", "/Applications/企业微信.app", "\(HOME)/Library/Containers/com.tencent.WeWorkMac/Data")
    }

    func clientRequest(_ source: String, _ op: String, confirmed: Bool = true) async -> Bool {
        var request = URLRequest(url: URL(string: "\(BASE)/api/\(source)/connection")!)
        request.httpMethod = "POST"
        request.setValue("Bearer \(readToken())", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: ["op": op, "confirmed": confirmed])
        do {
            let (_, response) = try await session.data(for: request)
            return (response as? HTTPURLResponse)?.statusCode == 200
        } catch { return false }
    }

    func firstClientConnect(_ source: String) {
        let meta = clientMeta(source)
        let alert = NSAlert()
        alert.messageText = "连接 \(meta.label)"
        alert.informativeText = "先复制一份独立临时客户端并签名。准备完成后会再次确认是否正常退出 \(meta.label) 并启动副本。原安装与 SIP 保持不变；临时客户端可能需要重新登录。"
        alert.addButton(withTitle: "准备临时副本"); alert.addButton(withTitle: "取消")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        Task {
            guard await clientRequest(source, "prepare") else { return }
            for _ in 0..<600 {
                try? await Task.sleep(nanoseconds: 1_000_000_000)
                var req = URLRequest(url: URL(string: "\(BASE)/api/\(source)/connection")!)
                req.setValue("Bearer \(readToken())", forHTTPHeaderField: "Authorization")
                guard let (data, _) = try? await session.data(for: req),
                      let status = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
                if (status["status"] as? [String: Any])?["code"] as? String == "prepare_error" {
                    _ = await MainActor.run { self.web.reload() }; return
                }
                if status["runtime_ready"] as? Bool == true {
                    await MainActor.run { self.askClientStart(source) }; return
                }
            }
        }
    }

    func askClientStart(_ source: String) {
        let meta = clientMeta(source)
        let alert = NSAlert(); alert.messageText = "\(meta.label) 临时副本已准备"
        alert.informativeText = "请先保存正在编辑的内容。确认后仅请求正常退出当前 \(meta.label)；15 秒内未退出将取消启动。"
        alert.addButton(withTitle: "正常退出并连接"); alert.addButton(withTitle: "暂不启动")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        gracefulClientQuit(source) { success in
            if success { Task { _ = await self.clientRequest(source, "start_runtime"); _ = await MainActor.run { self.web.reload() } } }
        }
    }

    func gracefulClientQuit(_ source: String, completion: @escaping (Bool) -> Void) {
        let meta = clientMeta(source)
        let clients = NSWorkspace.shared.runningApplications.filter {
            $0.bundleIdentifier == meta.bundleId || $0.localizedName == meta.label
        }
        clients.forEach { _ = $0.terminate() }
        var checks = 0
        Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { timer in
            checks += 1
            if clients.allSatisfy({ $0.isTerminated }) { timer.invalidate(); completion(true) }
            else if checks >= 15 {
                timer.invalidate(); completion(false)
                let alert = NSAlert(); alert.messageText = "\(meta.label) 未正常退出，已取消操作"; alert.runModal()
            }
        }
    }

    func restoreClient(_ source: String) {
        let meta = clientMeta(source)
        let alert = NSAlert(); alert.messageText = "恢复官方 \(meta.label)"
        alert.informativeText = "请保存正在编辑的内容。将请求正常退出当前客户端，然后打开 /Applications 中的官方 \(meta.label)。"
        alert.addButton(withTitle: "恢复官方客户端"); alert.addButton(withTitle: "取消")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        gracefulClientQuit(source) { success in
            if success { Task {
                _ = await self.clientRequest(source, "restored")
                _ = await MainActor.run { NSWorkspace.shared.open(URL(fileURLWithPath: meta.appPath)) }
            } }
        }
    }

    func allowQQDirectoryDirectly() {
        let res = qqBridge.syncMirrorOnce()
        if res.ok {
            UserDefaults.standard.set(true, forKey: "QQMirrorEnabled")
            qqBridge.startBackgroundMirror()
            Task { _ = await clientRequest("qq", "retry"); _ = await MainActor.run { self.web.reload() } }
            return
        }
        let panel = NSOpenPanel(); panel.canChooseFiles = false; panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false; panel.prompt = "允许读取"
        panel.message = "点击右下角「允许读取」，授权微信/企微连接器读取 QQ 本地数据目录"
        panel.directoryURL = URL(fileURLWithPath: qqBridge.qqContainer)
        if panel.runModal() == .OK, let url = panel.url {
            qqBridge.saveBookmark(for: url)
            let res2 = qqBridge.syncMirrorOnce()
            if res2.ok {
                UserDefaults.standard.set(true, forKey: "QQMirrorEnabled")
                qqBridge.startBackgroundMirror()
                Task { _ = await clientRequest("qq", "retry"); _ = await MainActor.run { self.web.reload() } }
                return
            }
        }
        let alert = NSAlert()
        alert.messageText = "需要开启「完全磁盘访问权限」"
        alert.informativeText = "macOS 限制了读取 QQ 沙盒容器。点击「打开系统设置」后，只需打开「微信/企微连接器」这一个开关（无需添加 Python 或命令行工具），回来点刷新即可。"
        alert.addButton(withTitle: "打开系统设置"); alert.addButton(withTitle: "稍后")
        if alert.runModal() == .alertFirstButtonReturn,
           let u = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles") {
            NSWorkspace.shared.open(u)
        }
    }

    func startQQOneClickWizard() {
        mode = "qq"
        bootLines = []; bootNeed = nil; bootExtra = []
        qqPendingAccount = nil; qqPendingDBPath = nil
        upsertStep(id: "perm", status: "run", text: "正在检测并申请 QQ 本地数据目录读取权限…")
        showProgress(title: "一键连接 QQ")

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self = self else { return }
            var mirror = self.qqBridge.syncMirrorOnce()
            if mirror.permissionDenied {
                // Trigger NSOpenPanel once on main thread so user can approve with a single click
                let sem = DispatchSemaphore(value: 0)
                DispatchQueue.main.async {
                    let panel = NSOpenPanel()
                    panel.canChooseFiles = false; panel.canChooseDirectories = true
                    panel.allowsMultipleSelection = false; panel.prompt = "允许读取"
                    panel.message = "请点击右下角「允许读取」授权读取 QQ 本地数据目录"
                    panel.directoryURL = URL(fileURLWithPath: self.qqBridge.qqContainer)
                    if panel.runModal() == .OK, let url = panel.url {
                        self.qqBridge.saveBookmark(for: url)
                    }
                    sem.signal()
                }
                sem.wait()
                mirror = self.qqBridge.syncMirrorOnce()
            }

            if mirror.permissionDenied {
                DispatchQueue.main.async {
                    self.upsertStep(id: "perm", status: "warn", text: "等待授权读取 QQ 数据目录")
                    self.bootNeed = ("qq_perm", "请在弹出的系统设置中仅打开「微信/企微连接器」这一个开关（无需配置 Python 或其他工具），打开后点击下方「我已开启，继续」。")
                    self.showProgress(title: "一键连接 QQ", actions: [
                        ("打开系统隐私设置", "open_qq_privacy"),
                        ("我已开启，继续", "qq_wizard_continue"),
                        ("返回设置", "qq_wizard_back"),
                    ])
                }
                return
            }

            guard mirror.ok, let acc = mirror.accountHash, let mdir = mirror.mirrorDir else {
                DispatchQueue.main.async {
                    self.upsertStep(id: "perm", status: "fail", text: mirror.detail)
                    self.showProgress(title: "一键连接 QQ", error: true, actions: [
                        ("重试", "qq_wizard_continue"), ("返回设置", "qq_wizard_back"),
                    ])
                }
                return
            }

            UserDefaults.standard.set(true, forKey: "QQMirrorEnabled")
            self.qqBridge.startBackgroundMirror()
            let dbPath = "\(mdir)/nt_msg.db"
            let root = platformRoot()

            DispatchQueue.main.async {
                self.upsertStep(id: "perm", status: "ok", text: "已获得 QQ 数据读取权限并建立本地只读镜像")
                self.upsertStep(id: "key", status: "run", text: "正在检查系统钥匙串中的 QQ 数据库密钥…")
                self.showProgress(title: "一键连接 QQ")
            }

            if self.qqBridge.hasValidSavedKey(accountHash: acc, dbPath: dbPath, root: root)
                || self.qqBridge.verifyKey("", dbPath: dbPath, root: root) != nil {
                Task {
                    _ = await self.clientRequest("qq", "retry")
                    await MainActor.run {
                        self.upsertStep(id: "key", status: "ok", text: "密钥校验通过，QQ 已连接！")
                        self.showProgress(title: "QQ 已就绪")
                        DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) {
                            self.ready = true; self.load("/settings")
                        }
                    }
                }
                return
            }

            DispatchQueue.main.async {
                self.upsertStep(id: "key", status: "ok", text: "首次连接需提取一次 QQ 数据库密钥（存入钥匙串后自动复用）")
                self.upsertStep(id: "prep", status: "run", text: "正在准备临时 QQ 副本（不修改官方 QQ、不关 SIP）…")
                self.showProgress(title: "一键连接 QQ")
            }

            let prep = self.qqBridge.prepareTemporaryQQ(root: root)
            guard prep.ok else {
                DispatchQueue.main.async {
                    self.upsertStep(id: "prep", status: "fail", text: prep.detail)
                    self.showProgress(title: "一键连接 QQ", error: true, actions: [
                        ("重试", "qq_wizard_continue"), ("返回设置", "qq_wizard_back"),
                    ])
                }
                return
            }

            DispatchQueue.main.async {
                self.qqPendingAccount = acc
                self.qqPendingDBPath = dbPath
                self.upsertStep(id: "prep", status: "ok", text: prep.detail)
                self.bootNeed = ("qq_quit", "即将正常退出当前 QQ 并启动临时副本自动捕获密钥（如弹出 QQ 登录确认请点登录），完成后将自动恢复官方 QQ。")
                self.showProgress(title: "一键连接 QQ", actions: [
                    ("退出 QQ 并自动取钥", "qq_wizard_capture"),
                    ("取消并返回", "qq_wizard_back"),
                ])
            }
        }
    }

    func confirmAndRunQQCapture() {
        guard let acc = qqPendingAccount, let dbPath = qqPendingDBPath else {
            startQQOneClickWizard(); return
        }
        bootNeed = nil
        upsertStep(id: "capture", status: "run", text: "正在正常退出官方 QQ…")
        showProgress(title: "一键连接 QQ")

        gracefulClientQuit("qq") { [weak self] success in
            guard let self = self else { return }
            guard success else {
                self.upsertStep(id: "capture", status: "fail", text: "官方 QQ 未在 15 秒内退出，请手动退出 QQ 后点重试")
                self.showProgress(title: "一键连接 QQ", error: true, actions: [
                    ("我已退出，继续取钥", "qq_wizard_capture"), ("返回设置", "qq_wizard_back"),
                ])
                return
            }
            self.upsertStep(id: "capture", status: "run", text: "正在启动临时 QQ 副本并挂载密钥监听…")
            self.showProgress(title: "一键连接 QQ")
            let root = platformRoot()
            self.qqBridge.captureKeyInApp(accountHash: acc, dbPath: dbPath, root: root, onStatus: { [weak self] msg in
                self?.upsertStep(id: "capture", status: "run", text: msg)
                self?.showProgress(title: "一键连接 QQ")
            }, completion: { [weak self] ok, detail in
                guard let self = self else { return }
                if ok {
                    self.upsertStep(id: "capture", status: "ok", text: detail)
                    self.upsertStep(id: "restore", status: "run", text: "正在恢复官方 QQ 并同步消息快照…")
                    self.showProgress(title: "一键连接 QQ")
                    NSWorkspace.shared.open(URL(fileURLWithPath: "/Applications/QQ.app"))
                    Task {
                        _ = await self.clientRequest("qq", "retry")
                        await MainActor.run {
                            self.upsertStep(id: "restore", status: "ok", text: "官方 QQ 已恢复运行，连接完成！")
                            self.showProgress(title: "QQ 已连接")
                            DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) {
                                self.ready = true; self.load("/settings")
                            }
                        }
                    }
                } else {
                    NSWorkspace.shared.open(URL(fileURLWithPath: "/Applications/QQ.app"))
                    self.upsertStep(id: "capture", status: "fail", text: detail)
                    self.showProgress(title: "捕获未完成", error: true, actions: [
                        ("重试取钥", "qq_wizard_capture"), ("返回设置", "qq_wizard_back"),
                    ])
                }
            })
        }
    }

    func allowClientDirectory(_ source: String) {
        let meta = clientMeta(source)
        let panel = NSOpenPanel(); panel.canChooseFiles = false; panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false; panel.prompt = "允许读取"
        panel.message = "允许微信/企微连接器读取 \(meta.label) 的本机数据目录"
        panel.directoryURL = URL(fileURLWithPath: meta.container)
        if panel.runModal() == .OK, let url = panel.url {
            _ = url.startAccessingSecurityScopedResource()
            Task { _ = await clientRequest(source, "retry"); _ = await MainActor.run { self.web.reload() } }
        }
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
