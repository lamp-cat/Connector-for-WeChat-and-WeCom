// QQBridge: in-app macOS TCC container mirroring + guided temporary-copy Frida key capture.
// Runs directly under WeChatWeComConnector.app so all macOS privacy prompts belong to ONE app
// (users never need to grant Full Disk Access to Python.app or /bin/bash).
import Cocoa
import CryptoKit
import Foundation

struct QQMirrorResult {
    let ok: Bool
    let permissionDenied: Bool
    let accountHash: String?
    let mirrorDir: String?
    let detail: String
}

final class QQBridge {
    let home = FileManager.default.homeDirectoryForCurrentUser.path
    var qqContainer: String { "\(home)/Library/Containers/com.tencent.qq/Data" }
    var qqDataRoot: String { "\(qqContainer)/Library/Application Support/QQ" }
    var companionRoot: String { "\(home)/Library/Application Support/QQCompanion" }
    var mirrorRoot: String { "\(companionRoot)/Mirror" }
    var runtimeApp: String { "\(companionRoot)/Runtime/QQ.app" }
    let dbNames = ["nt_msg.db", "group_info.db", "profile_info.db", "recent_contact.db"]

    private let syncQueue = DispatchQueue(label: "com.gly.wechatdesk.qqmirror", qos: .utility)
    private var mirrorTimer: DispatchSourceTimer?
    private var lastFingerprints: [String: String] = [:]
    private var securityScopedURL: URL?
    private var activeFrida: Process?
    private var activeTempQQPID: pid_t = 0
    private let bookmarkKey = "QQContainerBookmark"

    init() {
        restoreBookmarkIfAvailable()
    }

    private func restoreBookmarkIfAvailable() {
        guard let data = UserDefaults.standard.data(forKey: bookmarkKey) else { return }
        var stale = false
        if let url = try? URL(resolvingBookmarkData: data, options: [.withSecurityScope], relativeTo: nil, bookmarkDataIsStale: &stale),
           url.startAccessingSecurityScopedResource() {
            securityScopedURL = url
        }
    }

    func saveBookmark(for url: URL) {
        if url.startAccessingSecurityScopedResource() {
            securityScopedURL?.stopAccessingSecurityScopedResource()
            securityScopedURL = url
            if let data = try? url.bookmarkData(options: [.withSecurityScope], includingResourceValuesForKeys: nil, relativeTo: nil) {
                UserDefaults.standard.set(data, forKey: bookmarkKey)
            }
        }
    }

    private func sha256Hex(_ text: String) -> String {
        let digest = SHA256.hash(data: Data(text.utf8))
        return digest.map { String(format: "%02x", $0) }.joined()
    }

    private func isPermissionError(_ error: Error) -> Bool {
        let ns = error as NSError
        if ns.domain == NSCocoaErrorDomain && (ns.code == NSFileReadNoPermissionError || ns.code == NSFileWriteNoPermissionError) {
            return true
        }
        if ns.domain == NSPOSIXErrorDomain && (ns.code == Int(EPERM) || ns.code == Int(EACCES)) {
            return true
        }
        if let under = ns.userInfo[NSUnderlyingErrorKey] as? Error {
            return isPermissionError(under)
        }
        return false
    }

    private func fileFingerprint(_ path: String) -> String {
        var st = stat()
        guard stat(path, &st) == 0 else { return "-" }
        return "\(st.st_ino):\(st.st_size):\(st.st_mtimespec.tv_sec).\(st.st_mtimespec.tv_nsec)"
    }

    private func dirFingerprint(_ dir: String) -> String {
        let targets = dbNames + dbNames.map { "\($0)-wal" }
        return targets.map { fileFingerprint("\(dir)/\($0)") }.joined(separator: "|")
    }

    /// Directly accesses ~/Library/Containers/com.tencent.qq/... inside the GUI app process.
    /// On first run, macOS shows the native 1-click "Allow access to data from other apps" prompt.
    func syncMirrorOnce() -> QQMirrorResult {
        let fm = FileManager.default
        let entries: [String]
        do {
            entries = try fm.contentsOfDirectory(atPath: qqDataRoot)
        } catch {
            if isPermissionError(error) {
                return QQMirrorResult(ok: false, permissionDenied: true, accountHash: nil, mirrorDir: nil, detail: "需要授权读取 QQ 数据目录")
            }
            return QQMirrorResult(ok: false, permissionDenied: false, accountHash: nil, mirrorDir: nil, detail: "未找到 QQ 本地数据目录，请先登录一次 QQ")
        }

        var bestDir: (name: String, ntDB: String, mtime: Double)?
        for name in entries where name.hasPrefix("nt_qq_") {
            let ntDB = "\(qqDataRoot)/\(name)/nt_db"
            let msgDB = "\(ntDB)/nt_msg.db"
            guard fm.fileExists(atPath: msgDB) else { continue }
            var st = stat()
            var mt: Double = 0
            if stat(msgDB, &st) == 0 { mt = Double(st.st_mtimespec.tv_sec) }
            if stat("\(ntDB)/nt_msg.db-wal", &st) == 0 { mt = max(mt, Double(st.st_mtimespec.tv_sec)) }
            if bestDir == nil || mt > bestDir!.mtime {
                bestDir = (name, ntDB, mt)
            }
        }
        guard let chosen = bestDir else {
            return QQMirrorResult(ok: false, permissionDenied: false, accountHash: nil, mirrorDir: nil, detail: "未发现已登录的 QQ 账号消息库")
        }

        let canonical = chosen.ntDB
        let accountHash = sha256Hex(canonical)
        let destDBDir = "\(mirrorRoot)/\(chosen.name)/nt_db"
        let fp = dirFingerprint(canonical)
        if lastFingerprints[chosen.name] == fp && fm.fileExists(atPath: "\(destDBDir)/nt_msg.db") {
            return QQMirrorResult(ok: true, permissionDenied: false, accountHash: accountHash, mirrorDir: destDBDir, detail: "镜像已是最新")
        }

        do {
            try fm.createDirectory(atPath: companionRoot, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            try fm.createDirectory(atPath: mirrorRoot, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        } catch {
            return QQMirrorResult(ok: false, permissionDenied: false, accountHash: accountHash, mirrorDir: nil, detail: "创建本地镜像目录失败")
        }

        let targets = dbNames + dbNames.map { "\($0)-wal" }
        for _ in 0..<3 {
            let before = dirFingerprint(canonical)
            let stage = "\(mirrorRoot)/.stage-\(UUID().uuidString)"
            defer { try? fm.removeItem(atPath: stage) }
            do {
                try fm.createDirectory(atPath: stage, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
                var copiedAny = false
                for f in targets {
                    let src = "\(canonical)/\(f)"
                    guard fm.fileExists(atPath: src) else { continue }
                    let dst = "\(stage)/\(f)"
                    try fm.copyItem(atPath: src, toPath: dst)
                    chmod(dst, 0o600)
                    copiedAny = true
                }
                guard copiedAny else { continue }
                let after = dirFingerprint(canonical)
                if before != after { continue }

                let meta: [String: Any] = ["canonical_source": canonical, "updated_at": Date().timeIntervalSince1970]
                if let metaData = try? JSONSerialization.data(withJSONObject: meta) {
                    try metaData.write(to: URL(fileURLWithPath: "\(stage)/.mirror-meta.json"), options: .atomic)
                    chmod("\(stage)/.mirror-meta.json", 0o600)
                }

                try fm.createDirectory(atPath: destDBDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
                for f in targets + [".mirror-meta.json"] {
                    let srcF = "\(stage)/\(f)"
                    let dstF = "\(destDBDir)/\(f)"
                    if fm.fileExists(atPath: srcF) {
                        if fm.fileExists(atPath: dstF) { try? fm.removeItem(atPath: dstF) }
                        try fm.moveItem(atPath: srcF, toPath: dstF)
                    } else if fm.fileExists(atPath: dstF) {
                        try? fm.removeItem(atPath: dstF)
                    }
                }
                lastFingerprints[chosen.name] = after
                return QQMirrorResult(ok: true, permissionDenied: false, accountHash: accountHash, mirrorDir: destDBDir, detail: "QQ 数据库镜像同步完成")
            } catch {
                if isPermissionError(error) {
                    return QQMirrorResult(ok: false, permissionDenied: true, accountHash: accountHash, mirrorDir: nil, detail: "读取 QQ 数据库文件权限不足")
                }
            }
        }
        return QQMirrorResult(ok: false, permissionDenied: false, accountHash: accountHash, mirrorDir: nil, detail: "QQ 正在写入数据库，请稍后重试")
    }

    func startBackgroundMirror() {
        syncQueue.async { [weak self] in
            guard let self = self else { return }
            if self.mirrorTimer != nil { return }
            let timer = DispatchSource.makeTimerSource(queue: self.syncQueue)
            timer.schedule(deadline: .now() + 4, repeating: 4.0)
            timer.setEventHandler { [weak self] in
                _ = self?.syncMirrorOnce()
            }
            self.mirrorTimer = timer
            timer.resume()
        }
    }

    func tryAutoStartMirrorIfAuthorized() {
        guard UserDefaults.standard.bool(forKey: "QQMirrorEnabled")
                || FileManager.default.fileExists(atPath: mirrorRoot) else { return }
        syncQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.syncMirrorOnce()
            if res.ok {
                self.startBackgroundMirror()
            }
        }
    }

    // MARK: Native helpers (all invoked directly from GUI app so TCC & Keychain stay unified)
    private func runJSONHelper(_ exe: String, args: [String] = [], stdinData: Data) -> (Int32, [String: Any]) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: exe)
        p.arguments = args
        let inPipe = Pipe(); let outPipe = Pipe()
        p.standardInput = inPipe; p.standardOutput = outPipe; p.standardError = FileHandle.nullDevice
        do {
            try p.run()
            inPipe.fileHandleForWriting.write(stdinData)
            inPipe.fileHandleForWriting.closeFile()
            let data = outPipe.fileHandleForReading.readDataToEndOfFile()
            p.waitUntilExit()
            let obj = (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
            return (p.terminationStatus, obj)
        } catch {
            return (-1, [:])
        }
    }

    func verifyKey(_ candidate: String, dbPath: String, root: String) -> [String: String]? {
        let decryptBin = "\(root)/setup/qq-decrypt"
        guard FileManager.default.isExecutableFile(atPath: decryptBin) else { return nil }
        let (rc, res) = runJSONHelper(decryptBin, args: ["verify", "--db", dbPath], stdinData: Data((candidate + "\n").utf8))
        guard rc == 0, res["ok"] as? Bool == true else { return nil }
        return [
            "key": candidate,
            "kdf": (res["kdf"] as? String) ?? "sha512",
            "hmac": (res["hmac"] as? String) ?? "sha1",
            "iter": String((res["iter"] as? Int) ?? 4000),
            "header_offset": String((res["header_offset"] as? Int) ?? 1024),
        ]
    }

    func hasValidSavedKey(accountHash: String, dbPath: String, root: String) -> Bool {
        let helper = "\(root)/setup/qq-keychain"
        guard FileManager.default.isExecutableFile(atPath: helper) else { return false }
        let payload = (try? JSONSerialization.data(withJSONObject: ["op": "read", "account": accountHash])) ?? Data()
        let (rc, res) = runJSONHelper(helper, stdinData: payload)
        guard rc == 0, let keys = res["keys"] as? [String: String], let key = keys["key"], !key.isEmpty else {
            return false
        }
        return verifyKey(key, dbPath: dbPath, root: root) != nil
    }

    func saveKeyToKeychain(accountHash: String, keyInfo: [String: String], root: String) -> Bool {
        let helper = "\(root)/setup/qq-keychain"
        guard FileManager.default.isExecutableFile(atPath: helper) else { return false }
        let payload = (try? JSONSerialization.data(withJSONObject: ["op": "write", "account": accountHash, "keys": keyInfo])) ?? Data()
        let (rc, res) = runJSONHelper(helper, stdinData: payload)
        return rc == 0 && (res["ok"] as? Bool == true)
    }

    func prepareTemporaryQQ(root: String) -> (ok: Bool, detail: String) {
        let fm = FileManager.default
        let appSrc = "/Applications/QQ.app"
        guard fm.fileExists(atPath: appSrc) else {
            return (false, "未找到 /Applications/QQ.app，请先安装 macOS 版 QQ")
        }
        let infoPlist = "\(appSrc)/Contents/Info.plist"
        guard let infoData = fm.contents(atPath: infoPlist),
              let plist = try? PropertyListSerialization.propertyList(from: infoData, format: nil) as? [String: Any] else {
            return (false, "无法读取 QQ 版本信息")
        }
        let ver = "\(plist["CFBundleVersion"] ?? "")-\(plist["CFBundleShortVersionString"] ?? "")"
        let parent = (runtimeApp as NSString).deletingLastPathComponent
        let marker = "\(parent)/version.txt"
        if let saved = try? String(contentsOfFile: marker, encoding: .utf8),
           saved.trimmingCharacters(in: .whitespacesAndNewlines) == ver,
           fm.fileExists(atPath: runtimeApp),
           run("/usr/bin/codesign", ["--verify", "--deep", "--strict", runtimeApp]) == 0 {
            return (true, "临时副本已就绪（复用已有签名副本）")
        }

        do {
            try fm.createDirectory(atPath: parent, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        } catch {
            return (false, "创建临时运行目录失败")
        }
        let staging = "\(parent)/staging-\(Int(Date().timeIntervalSince1970)).app"
        defer { try? fm.removeItem(atPath: staging) }
        let ent = "\(root)/wechat-realtime-reader/skills/wechat-db-keys/references/capture-entitlements.plist"
        guard run("/usr/bin/ditto", ["--noextattr", "--noqtn", appSrc, staging]) == 0 else {
            return (false, "复制 QQ 临时副本失败")
        }
        guard run("/usr/bin/codesign", ["--force", "--deep", "--sign", "-", "--entitlements", ent, staging]) == 0 else {
            return (false, "临时副本签名失败")
        }
        guard run("/usr/bin/codesign", ["--verify", "--deep", "--strict", staging]) == 0 else {
            return (false, "临时副本签名校验失败")
        }
        if fm.fileExists(atPath: runtimeApp) { try? fm.removeItem(atPath: runtimeApp) }
        do {
            try fm.moveItem(atPath: staging, toPath: runtimeApp)
            try ver.write(toFile: marker, atomically: true, encoding: .utf8)
            return (true, "临时副本已准备完成（未修改官方 QQ）")
        } catch {
            return (false, "移动临时副本失败")
        }
    }

    private func findFridaInject(root: String) -> String? {
        let fm = FileManager.default
        let staged = "\(home)/.local/share/wechatdesk/frida"
        if let subs = try? fm.contentsOfDirectory(atPath: staged) {
            for s in subs {
                let p = "\(staged)/\(s)/frida-inject"
                if fm.isExecutableFile(atPath: p) { return p }
            }
        }
        let bundled = "\(root)/wechat-realtime-reader/skills/wechat-db-keys/vendor/frida/frida-inject-arm64"
        if fm.isExecutableFile(atPath: bundled) { return bundled }
        return nil
    }

    func stopCapture() {
        if let f = activeFrida, f.isRunning { f.terminate() }
        activeFrida = nil
        if activeTempQQPID > 0 {
            kill(activeTempQQPID, SIGTERM)
            activeTempQQPID = 0
        }
        _ = run("/usr/bin/pkill", ["-f", "\(runtimeApp)/Contents/MacOS/QQ"])
    }

    private func writeCaptureDiag(_ lines: [String]) {
        let logDir = "\(home)/Library/Logs/WeChatDesk"
        try? FileManager.default.createDirectory(atPath: logDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let path = "\(logDir)/qq-capture.log"
        let text = lines.joined(separator: "\n") + "\n"
        try? text.write(toFile: path, atomically: true, encoding: .utf8)
        chmod(path, 0o600)
    }

    /// Spawns temporary signed QQ directly via `frida-inject -f` (avoids macOS dyld4 SIGTRAP on
    /// externally suspended processes), verifies candidates against mirrored nt_msg.db, saves key to Keychain.
    func captureKeyInApp(accountHash: String, dbPath: String, root: String,
                         onStatus: @escaping (String) -> Void,
                         completion: @escaping (Bool, String) -> Void) {
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self = self else { return }
            let hookJS = "\(root)/wechat-frontend/app/sources/qq_hook.js"
            let qqExec = "\(self.runtimeApp)/Contents/MacOS/QQ"
            guard FileManager.default.isExecutableFile(atPath: qqExec),
                  FileManager.default.fileExists(atPath: hookJS),
                  let fridaBin = self.findFridaInject(root: root) else {
                DispatchQueue.main.async { completion(false, "缺少 QQ 取钥组件（Runtime/QQ.app / frida-inject）") }
                return
            }

            let frida = Process()
            frida.executableURL = URL(fileURLWithPath: fridaBin)
            frida.arguments = ["-f", qqExec, "-s", hookJS]
            frida.currentDirectoryURL = URL(fileURLWithPath: self.qqContainer)
            var env = ProcessInfo.processInfo.environment
            env["HOME"] = self.qqContainer
            env["CFFIXED_USER_HOME"] = self.qqContainer
            frida.environment = env
            let inPipe = Pipe(); let outPipe = Pipe(); let errPipe = Pipe()
            frida.standardInput = inPipe; frida.standardOutput = outPipe; frida.standardError = errPipe
            self.activeFrida = frida

            do {
                try frida.run()
            } catch {
                DispatchQueue.main.async { completion(false, "启动 Frida 监听失败") }
                return
            }

            var verifiedInfo: [String: String]?
            var pendingHexCandidates: [String] = []
            var diagLines: [String] = ["ts=\(Date()) mode=frida-spawn"]
            var lineBuf = Data()
            var candidateCount = 0
            let deadline = Date().addingTimeInterval(90)
            let readHandle = outPipe.fileHandleForReading

            DispatchQueue.main.async {
                onStatus("临时 QQ 正在启动，如弹出登录界面请确认登录；系统正在自动捕获数据库密钥（最长等待 90 秒）…")
            }

            let lock = NSLock()
            readHandle.readabilityHandler = { [weak self] handle in
                guard let self = self else { return }
                let chunk = handle.availableData
                if chunk.isEmpty {
                    handle.readabilityHandler = nil
                    return
                }
                lock.lock()
                defer { lock.unlock() }
                if verifiedInfo != nil { return }
                lineBuf.append(chunk)
                while let nl = lineBuf.firstIndex(of: 0x0A) {
                    let lineData = lineBuf.subdata(in: 0..<nl)
                    lineBuf.removeSubrange(0...nl)
                    guard var ev = try? JSONSerialization.jsonObject(with: lineData) as? [String: Any] else { continue }
                    if ev["type"] as? String == "send", let payload = ev["payload"] as? [String: Any] {
                        ev = payload
                    }
                    let kind = ev["type"] as? String ?? ""
                    if kind == "installed" {
                        if let p = ev["pid"] as? Int { self.activeTempQQPID = pid_t(p) }
                        diagLines.append("installed hooks=\(ev["count"] ?? 0) pid=\(ev["pid"] ?? 0)")
                    } else if kind == "activity" {
                        diagLines.append("activity hooks=\(ev["hooks"] ?? 0) cands=\(ev["candidates"] ?? 0) pbkdf=\(ev["pbkdf_calls"] ?? 0)")
                    } else if kind == "candidate", let val = ev["value"] as? String, !val.isEmpty {
                        candidateCount += 1
                        diagLines.append("candidate #\(candidateCount) kind=\(ev["kind"] ?? "") iter=\(ev["iter"] ?? 0) len=\(val.count)")
                        if val.hasPrefix("hex:") {
                            if !pendingHexCandidates.contains(val) { pendingHexCandidates.append(val) }
                        } else if let info = self.verifyKey(val, dbPath: dbPath, root: root) {
                            verifiedInfo = info
                            diagLines.append("verified=passphrase kdf=\(info["kdf"] ?? "") hmac=\(info["hmac"] ?? "")")
                            handle.readabilityHandler = nil
                            frida.terminate()
                            return
                        }
                    }
                }
            }

            while Date() < deadline && frida.isRunning {
                lock.lock()
                let done = verifiedInfo != nil
                lock.unlock()
                if done { break }
                Thread.sleep(forTimeInterval: 0.25)
            }
            readHandle.readabilityHandler = nil
            if frida.isRunning { frida.terminate() }

            lock.lock()
            var finalCandidate = verifiedInfo
            let hexList = pendingHexCandidates
            lock.unlock()

            if finalCandidate == nil {
                for hexCand in hexList {
                    if let info = self.verifyKey(hexCand, dbPath: dbPath, root: root) {
                        finalCandidate = info
                        diagLines.append("verified=hex kdf=\(info["kdf"] ?? "") hmac=\(info["hmac"] ?? "")")
                        break
                    }
                }
            }

            let errData = errPipe.fileHandleForReading.availableData
            let errText = String(data: errData, encoding: .utf8) ?? ""
            if !errText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                diagLines.append("stderr=" + String(errText.prefix(500)))
            }
            self.writeCaptureDiag(diagLines)

            // Clean up temporary QQ copy
            self.stopCapture()

            guard let finalInfo = finalCandidate else {
                let low = errText.lowercased()
                let msg = (low.contains("permission") || low.contains("task_for_pid") || low.contains("unable to access"))
                    ? "Frida 附加临时 QQ 权限不足，请在系统弹窗允许「开发者工具」权限后重试"
                    : "未捕获到有效 QQ 数据库密钥（捕获候选 \(candidateCount) 条），请确认临时 QQ 窗口已登录并打开过聊天列表后重试"
                DispatchQueue.main.async { completion(false, msg) }
                return
            }

            _ = self.saveKeyToKeychain(accountHash: accountHash, keyInfo: finalInfo, root: root)
            _ = self.syncMirrorOnce()
            DispatchQueue.main.async { completion(true, "已捕获并安全保存 QQ 数据库密钥") }
        }
    }
}
