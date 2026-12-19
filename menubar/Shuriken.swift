// Shuriken menu bar item: runs the shuriken proxy as a child (so it inherits this app's
// ~/Documents access, where ds4 lives) and shows every model on every back-end in one menu.
// Built by build.sh with swiftc (no Xcode project needed), which embeds shuriken.py as
// proxySourceBase64: the proxy runs from the signed binary, never from a file anyone can edit.
import AppKit

let control = "http://127.0.0.1:8031"
let stateDir = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/share/shuriken")
let logURL = stateDir.appendingPathComponent("proxy.log")

/// The state dir must be a real directory we own, not a symlink planted to redirect our writes.
func stateDirIsSafe() -> Bool {
    try? FileManager.default.createDirectory(at: stateDir, withIntermediateDirectories: true,
                                             attributes: [.posixPermissions: 0o700])
    var st = stat()
    guard lstat(stateDir.path, &st) == 0, st.st_mode & S_IFMT == S_IFDIR, st.st_uid == getuid() else { return false }
    chmod(stateDir.path, 0o700)
    return true
}

// binary GB (GiB), as Activity Monitor and Apple's specs count RAM: a 128 GB Mac reads 128, not 137
func gb(_ v: Any?) -> Double { (v as? Double ?? Double(v as? Int ?? 0)) / 1_073_741_824 }

final class App: NSObject, NSApplicationDelegate, NSMenuDelegate {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    let menu = NSMenu()
    var proxy: Process?
    var quitting = false
    var restarts = 0
    var status: [String: Any]?
    var pending: Set<String> = []  // models the menu asked to load/unload, until the proxy answers
    var spin: Timer?
    var angle: CGFloat = 0

    func applicationDidFinishLaunching(_ n: Notification) {
        menu.delegate = self
        item.menu = menu
        addEditMenu()
        item.button?.imagePosition = .imageLeading
        guard stateDirIsSafe() else {
            alert("Shuriken", "\(stateDir.path) isn't a directory owned by you (is it a symlink?), so Shuriken won't start.")
            NSApp.terminate(nil)
            return
        }
        startProxy()
        redraw()
        Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { [weak self] _ in self?.refresh() }
    }

    // MARK: the proxy child process

    func startProxy() {
        // the source is part of this signed binary and goes to python over a pipe, so there's no
        // file on disk that another process could swap for its own code
        guard let source = Data(base64Encoded: proxySourceBase64) else { return }
        let fd = open(logURL.path, O_WRONLY | O_APPEND | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0o600)
        let log = fd >= 0 ? FileHandle(fileDescriptor: fd, closeOnDealloc: true) : FileHandle.nullDevice
        let input = Pipe()
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        p.arguments = ["-I", "-"]
        // a clean environment: nothing from launchd's (user-editable) LaunchAgent reaches the
        // proxy, and the ds4 path is the one compiled in
        p.environment = [
            "HOME": NSHomeDirectory(),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "DS4_DIR": String(decoding: Data(base64Encoded: ds4DirBase64) ?? Data(), as: UTF8.self),
        ]
        p.standardInput = input
        p.standardOutput = log
        p.standardError = log
        p.terminationHandler = { [weak self] _ in
            DispatchQueue.main.async {
                guard let self = self, !self.quitting else { return }
                // back off if it keeps dying (e.g. port 8030 taken)
                self.restarts += 1
                let delay = min(60.0, 2.0 * Double(self.restarts))
                DispatchQueue.main.asyncAfter(deadline: .now() + delay) { self.startProxy() }
            }
        }
        do {
            try p.run()
            proxy = p
            // python reads the whole script before running it; EOF tells it that's all
            DispatchQueue.global().async {
                input.fileHandleForWriting.write(source)
                try? input.fileHandleForWriting.close()
            }
        } catch { NSLog("shuriken: can't start proxy: \(error)") }
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let p = proxy, p.isRunning else { return .terminateNow }
        quitting = true
        p.terminate()  // the proxy stops ds4-server (up to 30 s) before exiting; oMLX keeps running
        DispatchQueue.global().async {
            p.waitUntilExit()
            DispatchQueue.main.async { sender.reply(toApplicationShouldTerminate: true) }
        }
        return .terminateLater
    }

    // MARK: talking to it

    func call(_ method: String, _ path: String, _ body: [String: Any]? = nil, done: (([String: Any]?) -> Void)? = nil) {
        var req = URLRequest(url: URL(string: control + path)!)
        req.httpMethod = method
        req.timeoutInterval = method == "GET" ? 8 : 1800
        let token = (try? String(contentsOf: stateDir.appendingPathComponent("token"), encoding: .utf8)) ?? ""
        req.setValue(token.trimmingCharacters(in: .whitespacesAndNewlines), forHTTPHeaderField: "X-Token")
        if let body = body { req.httpBody = try? JSONSerialization.data(withJSONObject: body) }
        URLSession.shared.dataTask(with: req) { data, _, _ in
            let s = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            DispatchQueue.main.async {
                if let s = s, s["models"] != nil { self.status = s; self.restarts = 0 } else if method == "GET" { self.status = nil }
                self.redraw()
                done?(s)
            }
        }.resume()
    }

    func refresh() { call("GET", "/status") }

    /// A POST that can take minutes (loading a model): mark the model busy in the menu meanwhile.
    func post(_ path: String, _ body: [String: Any], model: String? = nil) {
        if let m = model { pending.insert(m) }
        redraw()
        call("POST", path, body) { r in
            if let m = model { self.pending.remove(m) }
            if let err = r?["error"] as? String, !err.isEmpty { self.alert("Shuriken", err) }
            if r == nil { self.alert("Shuriken", "The Shuriken service didn't answer.") }
            self.refresh()
        }
    }

    // MARK: state

    var models: [[String: Any]] { status?["models"] as? [[String: Any]] ?? [] }
    var backends: [[String: Any]] { status?["backends"] as? [[String: Any]] ?? [] }
    func state(_ m: [String: Any]) -> String {
        let id = m["id"] as? String ?? ""
        let s = m["state"] as? String ?? "idle"
        if pending.contains(id) && s != "ready" { return "loading" }
        return s
    }
    var loaded: [[String: Any]] { models.filter { state($0) == "ready" } }
    var moving: Bool { models.contains { ["loading", "stopping"].contains(state($0)) } || !pending.isEmpty }

    // MARK: the icon: bright = a model is loaded, dim = none, spinning = loading/unloading

    lazy var logo: NSImage? = {
        let img = Bundle.main.image(forResource: "logo")
        img?.isTemplate = true
        img?.accessibilityDescription = "Shuriken"
        return img
    }()

    func rotated(_ img: NSImage, _ deg: CGFloat) -> NSImage {
        let out = NSImage(size: img.size, flipped: false) { r in
            let t = NSAffineTransform()
            t.translateX(by: r.midX, yBy: r.midY)
            t.rotate(byDegrees: deg)
            t.translateX(by: -r.midX, yBy: -r.midY)
            t.concat()
            img.draw(in: r)
            return true
        }
        out.isTemplate = true
        return out
    }

    func redraw() {
        guard let button = item.button, let logo = logo else { return }
        if status == nil {
            button.image = logo
            button.appearsDisabled = true
            button.title = " ✕"
            stopSpin()
            return
        }
        button.title = ""
        button.appearsDisabled = loaded.isEmpty && !moving
        if moving {
            if spin == nil {
                spin = Timer.scheduledTimer(withTimeInterval: 1.0 / 30, repeats: true) { [weak self] _ in
                    guard let self = self, let logo = self.logo else { return }
                    self.angle -= 6  // clockwise, one turn every 2 s
                    self.item.button?.image = self.rotated(logo, self.angle)
                }
            }
        } else {
            stopSpin()
            button.image = logo
        }
        if backends.contains(where: { ($0["error"] as? String ?? "") != "" }) && loaded.isEmpty && !moving {
            button.title = " ⚠︎"
        }
    }

    func stopSpin() {
        spin?.invalidate()
        spin = nil
        angle = 0
    }

    // MARK: the menu

    func menuNeedsUpdate(_ m: NSMenu) {
        refresh()
        m.removeAllItems()
        guard let s = status else {
            m.addItem(info("Shuriken service isn't answering, restarting it…"))
            addFooter(m)
            return
        }
        let n = loaded.count
        m.addItem(info(String(format: "%@ · %.0f GB free of %.0f",
                              n == 0 ? "No model loaded" : n == 1 ? "1 model loaded" : "\(n) models loaded",
                              gb(s["free_bytes"]), gb(s["ram_bytes"]))))
        m.addItem(currentMenu())

        for b in backends {
            let name = b["name"] as? String ?? "?"
            m.addItem(.separator())
            m.addItem(NSMenuItem.sectionHeader(title: name))
            if let err = b["error"] as? String, !err.isEmpty { m.addItem(info("⚠︎ " + wrap(err))) }
            if let other = b["other"] as? [String: Any] {
                m.addItem(info("Paused: another ds4 is running (pid \(other["pid"] ?? "?"))"))
            }
            for md in models where md["backend"] as? String == name {
                m.addItem(modelItem(md))
                if let detail = detail(md, b) { m.addItem(info("      " + detail)) }
            }
        }

        m.addItem(.separator())
        m.addItem(recentMenu())
        m.addItem(action("Copy Endpoint  \(s["endpoint"] as? String ?? "")", #selector(copyEndpoint)))
        let idle = NSMenuItem(title: "Unload After", action: nil, keyEquivalent: "")
        idle.submenu = NSMenu()
        for mins in [5, 15, 30, 60, 120] {
            let it = action(mins < 60 ? "\(mins) min idle" : "\(mins / 60) h idle", #selector(setIdle(_:)))
            it.tag = mins
            it.state = s["idle_min"] as? Int == mins ? .on : .off
            idle.submenu?.addItem(it)
        }
        m.addItem(idle)
        m.addItem(backendsMenu())
        addFooter(m)
    }

    func modelItem(_ md: [String: Any]) -> NSMenuItem {
        let id = md["id"] as? String ?? ""
        let st = state(md)
        let (dot, color): (String, NSColor) = {
            switch st {
            case "ready": return ("●", .systemGreen)
            case "loading", "stopping": return ("◐", .systemOrange)
            case "external": return ("◇", .secondaryLabelColor)
            default: return ("○", .tertiaryLabelColor)
            }
        }()
        let size = gb(md["bytes"])
        let title = NSMutableAttributedString(string: dot + "  ", attributes: [.foregroundColor: color])
        title.append(NSAttributedString(string: md["name"] as? String ?? id))
        if size > 0 {
            title.append(NSAttributedString(string: String(format: "   %.0f GB", size),
                                            attributes: [.foregroundColor: NSColor.secondaryLabelColor]))
        }
        if md["pinned"] as? Bool == true {
            title.append(NSAttributedString(string: "  📌"))
        }
        if isCurrent(id) {
            title.append(NSAttributedString(string: "  ★", attributes: [.foregroundColor: NSColor.systemYellow]))
        }
        let it = NSMenuItem(title: id, action: nil, keyEquivalent: "")
        it.attributedTitle = title
        it.toolTip = id

        let sub = NSMenu()
        let managed = md["managed"] as? Bool ?? true
        if managed {
            if st == "ready" || st == "loading" {
                sub.addItem(modelAction("Unload", #selector(unloadModel(_:)), id))
            } else {
                sub.addItem(modelAction("Load Now", #selector(loadModel(_:)), id))
            }
            let pin = modelAction("Keep Loaded", #selector(togglePin(_:)), id)
            pin.state = md["pinned"] as? Bool == true ? .on : .off
            sub.addItem(pin)
            sub.addItem(.separator())
        } else {
            sub.addItem(info("Loaded by \(md["backend"] as? String ?? "its server") on first request"))
        }
        let cur = modelAction("Make Current", #selector(makeCurrent(_:)), id)
        cur.state = isCurrent(id) ? .on : .off
        sub.addItem(cur)
        sub.addItem(modelAction("Copy Model ID  \(id)", #selector(copyModelID(_:)), id))
        it.submenu = sub
        return it
    }

    func detail(_ md: [String: Any], _ b: [String: Any]) -> String? {
        switch state(md) {
        case "loading":
            if let t = b["loading_for"] as? Int, t > 0 { return "Loading… \(t)s" }
            return "Loading…"
        case "stopping": return "Unloading…"
        case "ready":
            var parts: [String] = []
            if md["busy"] as? Bool == true {
                parts.append("Working on a request")
            } else if md["pinned"] as? Bool == true {
                parts.append("Kept loaded")
            } else if let left = md["unload_in"] as? Int {
                parts.append("Unloads in \(max(1, (left + 59) / 60)) min if idle")
            }
            if let last = md["last"] as? [String: Any] {
                parts.append("Last: " + replySummary(last))
            }
            return parts.isEmpty ? nil : parts.joined(separator: " · ")
        default: return nil
        }
    }

    // MARK: current model and measured replies

    var currentID: String? { status?["current"] as? String }
    var alias: String { status?["current_alias"] as? String ?? "shuriken" }
    func isCurrent(_ id: String) -> Bool { id == currentID }
    func name(_ id: String) -> String {
        models.first { $0["id"] as? String == id }?["name"] as? String ?? id
    }

    /// "Current: Mistral 5 Nano ▸" with every model to pick from; clients asking for the alias get it.
    func currentMenu() -> NSMenuItem {
        let it = NSMenuItem(title: "Current: \(currentID.map(name) ?? "none")", action: nil, keyEquivalent: "")
        let sub = NSMenu()
        sub.addItem(info("Clients asking for model “\(alias)” get this one"))
        sub.addItem(.separator())
        for md in models {
            let id = md["id"] as? String ?? ""
            let pick = modelAction("\(md["name"] as? String ?? id)  ·  \(md["backend"] as? String ?? "")",
                                   #selector(makeCurrent(_:)), id)
            pick.state = isCurrent(id) ? .on : .off
            sub.addItem(pick)
        }
        sub.addItem(.separator())
        sub.addItem(action("Copy Model Name  \(alias)", #selector(copyAlias)))
        it.submenu = sub
        return it
    }

    func recentMenu() -> NSMenuItem {
        let it = NSMenuItem(title: "Recent Requests", action: nil, keyEquivalent: "")
        let sub = NSMenu()
        let recent = status?["recent"] as? [[String: Any]] ?? []
        if recent.isEmpty { sub.addItem(info("No requests yet")) }
        let clock = DateFormatter()
        clock.dateFormat = "HH:mm"
        for r in recent {
            let when = clock.string(from: Date(timeIntervalSince1970: r["at"] as? Double ?? Double(r["at"] as? Int ?? 0)))
            sub.addItem(info("\(when)  \(r["name"] as? String ?? "?")  —  \(replySummary(r))"))
        }
        it.submenu = sub
        return it
    }

    /// "82 tok/s · 3.1k tok · 41 s" (with ~ when the back-end didn't report token counts)
    func replySummary(_ r: [String: Any]) -> String {
        let num = { (k: String) in r[k] as? Double ?? Double(r[k] as? Int ?? 0) }
        let toks = num("completion_tokens")
        let count = toks >= 1000 ? String(format: "%.1fk", toks / 1000) : String(format: "%.0f", toks)
        let approx = r["estimated"] as? Bool == true ? "~" : ""
        var parts = [String(format: "%@%.0f tok/s", approx, num("gen_tps")), "\(approx)\(count) tok"]
        let secs = num("seconds")
        parts.append(secs >= 90 ? String(format: "%.1f min", secs / 60) : String(format: "%.0f s", secs))
        if r["cold"] as? Bool == true {
            parts.append("incl. load")
        } else if r["prefill_tps"] is Double || r["prefill_tps"] is Int {
            parts.append(String(format: "prompt %.0f tok/s", num("prefill_tps")))
        }
        return parts.joined(separator: " · ")
    }

    func addFooter(_ m: NSMenu) {
        m.addItem(action("Open Log", #selector(openLog)))
        m.addItem(action("Open Settings File", #selector(openSettings)))
        m.addItem(.separator())
        m.addItem(action("Quit Shuriken", #selector(quit)))
    }

    func info(_ t: String) -> NSMenuItem {
        let it = NSMenuItem(title: t, action: nil, keyEquivalent: "")
        it.isEnabled = false
        return it
    }

    func action(_ t: String, _ sel: Selector) -> NSMenuItem {
        let it = NSMenuItem(title: t, action: sel, keyEquivalent: "")
        it.target = self
        return it
    }

    func modelAction(_ t: String, _ sel: Selector, _ id: String) -> NSMenuItem {
        let it = action(t, sel)
        it.representedObject = id
        return it
    }

    func wrap(_ s: String) -> String { s.count > 90 ? String(s.prefix(90)) + "…" : s }

    // MARK: actions

    @objc func loadModel(_ it: NSMenuItem) {
        guard let id = it.representedObject as? String else { return }
        post("/load", ["model": id], model: id)
    }

    @objc func unloadModel(_ it: NSMenuItem) {
        guard let id = it.representedObject as? String else { return }
        post("/unload", ["model": id])
    }

    @objc func togglePin(_ it: NSMenuItem) {
        guard let id = it.representedObject as? String else { return }
        post("/settings", ["pin": ["model": id, "on": it.state != .on]])
    }

    @objc func setIdle(_ it: NSMenuItem) { post("/settings", ["idle_min": it.tag]) }

    @objc func makeCurrent(_ it: NSMenuItem) {
        guard let id = it.representedObject as? String else { return }
        post("/settings", ["current": id])
    }

    @objc func copyAlias() { copy(alias) }

    // MARK: back-ends

    func backendsMenu() -> NSMenuItem {
        let it = NSMenuItem(title: "Back-ends", action: nil, keyEquivalent: "")
        let sub = NSMenu()
        for b in backends where b["restartable"] as? Bool == true {
            let r = action("Restart \(b["name"] as? String ?? "?")", #selector(restartBackend(_:)))
            r.representedObject = b["name"]
            sub.addItem(r)
        }
        sub.addItem(.separator())
        sub.addItem(action("Add OpenAI-Compatible Server…", #selector(addServer)))
        let removable = backends.filter { $0["removable"] as? Bool == true }
        if !removable.isEmpty { sub.addItem(.separator()) }
        for b in removable {
            let r = action("Remove \(b["name"] as? String ?? "?")…", #selector(removeServer(_:)))
            r.representedObject = b["name"]
            r.toolTip = b["url"] as? String
            sub.addItem(r)
        }
        it.submenu = sub
        return it
    }

    /// A form for any server that speaks the OpenAI API. Shuriken tests it before adding it; on an
    /// error the form comes back with what was typed.
    @objc func addServer() { serverForm(["", "", "", ""]) }

    func serverForm(_ values: [String], error: String? = nil) {
        let a = NSAlert()
        a.messageText = "Add an OpenAI-compatible server"
        a.informativeText = error.map { "⚠︎ " + $0 } ??
            "LM Studio, Ollama, llama-server, vLLM, another Mac or a cloud API. Its models show up in the menu and on Shuriken's endpoint."
        a.addButton(withTitle: "Add")
        a.addButton(withTitle: "Cancel")
        let specs: [(String, String, Bool)] = [
            ("Name", "LM Studio", false),
            ("URL", "http://127.0.0.1:1234/v1", false),
            ("API key", "optional", true),
            ("Models", "optional: only these ids, comma-separated", false),
        ]
        var fields: [NSTextField] = []
        var rows: [[NSView]] = []
        for (i, (label, hint, secret)) in specs.enumerated() {
            let f: NSTextField = secret ? NSSecureTextField() : NSTextField()
            f.placeholderString = hint
            f.stringValue = values[i]
            f.frame.size.width = 320
            fields.append(f)
            let l = NSTextField(labelWithString: label + ":")
            l.alignment = .right
            rows.append([l, f])
        }
        let grid = NSGridView(views: rows)
        grid.rowSpacing = 8
        grid.column(at: 1).width = 320
        grid.frame = NSRect(x: 0, y: 0, width: 420, height: 130)
        a.accessoryView = grid
        a.window.initialFirstResponder = fields[0]
        NSApp.activate(ignoringOtherApps: true)
        guard a.runModal() == .alertFirstButtonReturn else { return }
        let typed = fields.map { $0.stringValue.trimmingCharacters(in: .whitespacesAndNewlines) }
        call("POST", "/backends/add", ["name": typed[0], "url": typed[1], "api_key": typed[2], "only": typed[3]]) { r in
            if let err = r?["error"] as? String, !err.isEmpty {
                self.serverForm(typed, error: err)
            } else if r == nil {
                self.serverForm(typed, error: "The Shuriken service didn't answer.")
            }
            self.refresh()
        }
    }

    @objc func removeServer(_ it: NSMenuItem) {
        guard let name = it.representedObject as? String else { return }
        let a = NSAlert()
        a.messageText = "Remove \(name)?"
        a.informativeText = "Its models disappear from Shuriken. The server itself isn't touched."
        a.addButton(withTitle: "Remove")
        a.addButton(withTitle: "Cancel")
        NSApp.activate(ignoringOtherApps: true)
        guard a.runModal() == .alertFirstButtonReturn else { return }
        post("/backends/remove", ["name": name])
    }

    /// Menu bar apps have no Edit menu, so ⌘V/⌘C/⌘X/⌘A/⌘Z do nothing in text fields; this
    /// invisible one gives the form its shortcuts back.
    func addEditMenu() {
        let main = NSMenu()
        let editItem = NSMenuItem()
        let edit = NSMenu(title: "Edit")
        for (title, sel, key) in [("Undo", "undo:", "z"), ("Cut", "cut:", "x"), ("Copy", "copy:", "c"),
                                  ("Paste", "paste:", "v"), ("Select All", "selectAll:", "a")] {
            edit.addItem(NSMenuItem(title: title, action: Selector(sel), keyEquivalent: key))
        }
        editItem.submenu = edit
        main.addItem(editItem)
        NSApp.mainMenu = main
    }

    @objc func restartBackend(_ it: NSMenuItem) {
        guard let name = it.representedObject as? String else { return }
        post("/restart", ["backend": name])
    }

    @objc func copyEndpoint() { copy(status?["endpoint"] as? String ?? "http://127.0.0.1:8030/v1") }
    @objc func copyModelID(_ it: NSMenuItem) { copy(it.representedObject as? String ?? "") }

    func copy(_ s: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(s, forType: .string)
    }

    @objc func openLog() { NSWorkspace.shared.open(logURL) }

    @objc func openSettings() {
        // TextEdit, not the default .json app, which might be a browser or an IDE
        let te = URL(fileURLWithPath: "/System/Applications/TextEdit.app")
        NSWorkspace.shared.open([stateDir.appendingPathComponent("settings.json")], withApplicationAt: te,
                                configuration: NSWorkspace.OpenConfiguration())
    }

    @objc func quit() { NSApp.terminate(nil) }

    func alert(_ title: String, _ text: String) {
        let a = NSAlert()
        a.messageText = title
        a.informativeText = text
        NSApp.activate(ignoringOtherApps: true)
        a.runModal()
    }
}

// launchd (logout, install.sh) sends SIGTERM; go through the normal quit so ds4 unloads cleanly
signal(SIGTERM, SIG_IGN)
let sigterm = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
sigterm.setEventHandler { NSApp.terminate(nil) }
sigterm.resume()

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
