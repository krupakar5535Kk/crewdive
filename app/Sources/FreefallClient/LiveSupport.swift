import AVFoundation
import AppKit
import FreefallCore

extension AXNode: ContextNode {}

/// Answers `ax.query`: the actionable elements of the target app (or, only
/// in a session without a target, the frontmost app) with their frames in
/// screenshot pixels. The brain matches spoken targets ("the search field",
/// "the second result") against these before it pays for a grounding model.
public enum AXSearch {
    static let roles: Set<String> = AXNode.textRoles.union(AXNode.pressRoles).union([
        "AXStaticText", "AXCell", "AXRow", "AXImage", "AXLink", "AXDisclosureTriangle",
    ])

    /// The app AX may read. With a target set, only that target: the process
    /// instance the capture is bound to (pid plus start time) when there is
    /// one, else the target by name, bundle id or pid; nil when it is not
    /// running. Never another app then, not even the frontmost one. Only a
    /// session without a target falls back to the frontmost app.
    public static func app(target: String?, bound: ProcessIdentity? = nil) -> NSRunningApplication? {
        if let t = target {
            if let b = bound {
                guard ProcessIdentity.stillBound(b, current: ProcessIdentity.of(b.pid)) else { return nil }
                return NSRunningApplication(processIdentifier: b.pid)
            }
            return ScreenCapturer.targetProcess(t)
        }
        let own = ProcessInfo.processInfo.processIdentifier
        if let f = Apps.frontmost, f.processIdentifier != own { return f }
        return nil
    }

    /// Password fields (NSSecureTextField reports role AXTextField with
    /// subrole AXSecureTextField) are never listed, so their values never leave.
    public static func isSecure(role: String, subrole: String) -> Bool {
        ElementContext.isSecure(role: role, subrole: subrole)
    }

    /// The role the brain sees. A search field is a text field with subrole
    /// AXSearchField and is reported as AXSearchField: the safety gate lets
    /// Return there search without asking, and never trusts a field's label
    /// for that ("Email address" is a form field).
    public static func reportedRole(role: String, subrole: String) -> String {
        role == "AXTextField" && subrole == "AXSearchField" ? "AXSearchField" : role
    }

    public static func elements(of a: NSRunningApplication?, mapping: Mapping?, limit: Int = 300, maxNodes: Int = 4000) -> (String?, [AXElementInfo]) {
        let (name, found) = collect(of: a, mapping: mapping, limit: limit, maxNodes: maxNodes)
        return (name, found.map(\.1))
    }

    /// The walk behind `elements` and the element table (`ElementReader`):
    /// each listed element with its AX handle.
    static func collect(of a: NSRunningApplication?, mapping: Mapping?, limit: Int, maxNodes: Int) -> (String?, [(AXNode, AXElementInfo)]) {
        guard let a, let m = mapping else { return (nil, []) }
        let root = AXNode.application(pid: a.processIdentifier)
        var out: [(AXNode, AXElementInfo)] = []
        let windows = root.allWindows
        // Open menus, popovers, sheets and dialogs are walked first, so the
        // node and element caps never cut them for controls behind them.
        // Only this app's tree: the same root, the same secure-field rule.
        let transient = transientRoots(root, windows: windows)
        // Each node with the nearest named ancestor and the dialog text it
        // inherits (ElementContext), for the brain's safety gate, and the
        // open container it sits in (`layer`).
        // The last field is true only for an open container's own entry.
        var stack: [(AXNode, String, String, String?, Bool)] = windows.map { ($0, "", "", nil, false) }
        // An open container starts with the dialog text of the dialog it sits
        // in (a popover in a "Delete account?" dialog window), as it would
        // have had walked from its window: the gate reads it.
        stack += transient.reversed().map { ($0.node, "", ElementContext.inheritedDialogText($0.node), $0.layer, true) }
        var seen = 0
        while let (n, ancestor, dialog, inherited, isRoot) = stack.popLast(), seen < maxNodes, out.count < limit {
            seen += 1
            // An open container is walked once, from its own entry: not again
            // from its window, nor from a dialog window it sits in (a popover
            // or sheet inside a dialog).
            if !isRoot, transient.contains(where: { CFEqual($0.node.element, n.element) }) { continue }
            let role = n.role, subrole = n.subrole
            if isSecure(role: role, subrole: subrole) { continue }  // and nothing under it
            let layer = ElementContext.layer(role: role, subrole: subrole) ?? inherited
            let title = n.title, label = n.label
            if roles.contains(role), let f = n.frame, f.width > 1, f.height > 1,
               let p0 = m.toShot(f.minX, f.minY), let p1 = m.toShot(min(f.maxX, m.display.x + m.display.widthPt - 0.5),
                                                                     min(f.maxY, m.display.y + m.display.heightPt - 0.5))
            {
                let id = n.identifier
                let placeholder = n.string("AXPlaceholderValue") ?? ""
                let help = String((n.string(kAXHelpAttribute) ?? "").prefix(ElementContext.nameLimit))
                let value = String((n.value ?? "").prefix(120))
                let named = !(title.isEmpty && label.isEmpty && id.isEmpty && placeholder.isEmpty && value.isEmpty)
                if named || ElementContext.listsUnnamed(pressable: AXNode.pressRoles.contains(role), help: help, ancestor: ancestor) {
                    let unnamed = title.isEmpty && label.isEmpty && placeholder.isEmpty && help.isEmpty && id.isEmpty
                    out.append((n, AXElementInfo(role: reportedRole(role: role, subrole: subrole), title: title.nilIfEmpty, label: label.nilIfEmpty, placeholder: placeholder.nilIfEmpty,
                                                 id: id.nilIfEmpty, value: value.nilIfEmpty,
                                                 x: p0.x, y: p0.y, w: max(1, p1.x - p0.x), h: max(1, p1.y - p0.y),
                                                 help: help.nilIfEmpty, ancestor: unnamed ? ancestor.nilIfEmpty : nil,
                                                 dialog: dialog.nilIfEmpty, layer: layer)))
                }
            }
            // Text fields and buttons rarely hold more actionable children.
            if !AXNode.textRoles.contains(role) {
                let own = title.isEmpty ? label : title
                let childAncestor = ElementContext.ancestor(role: role, ownName: own, inherited: ancestor)
                let childDialog = ElementContext.isDialog(role: role, subrole: subrole, title: own) ? dialogText(n, title: own) : dialog
                stack.append(contentsOf: n.children.reversed().map { ($0, childAncestor, childDialog, layer, false) })
            }
        }
        return (a.localizedName, out)
    }

    /// The app's open menus, popovers, sheets and dialogs, found cheaply
    /// (a few attribute reads, no tree walk): dialog windows, sheets and
    /// popovers directly in a window, menus and popovers hanging off the
    /// app (context and pop-up menus), the open menu of the menu bar, and
    /// the container the focused element sits in. Closed menus have no
    /// frame and are left out. Never another app: everything comes from `root`.
    static func transientRoots(_ root: AXNode, windows: [AXNode]) -> [(node: AXNode, layer: String)] {
        var out: [(node: AXNode, layer: String)] = []
        func add(_ n: AXNode) {
            guard let layer = ElementContext.layer(role: n.role, subrole: n.subrole) else { return }
            guard let f = n.frame, f.width > 1, f.height > 1 else { return }
            if out.contains(where: { CFEqual($0.node.element, n.element) }) { return }
            out.append((n, layer))
        }
        root.children.forEach(add)  // context and pop-up menus
        for w in windows {
            add(w)  // a dialog or alert window
            w.children.forEach(add)  // its sheet or popover
        }
        // An open menu bar menu hangs off its selected item.
        if let bar = root.node(kAXMenuBarAttribute) {
            for item in bar.children where (item.attr(kAXSelectedAttribute) as? Bool) == true { item.children.forEach(add) }
        }
        // Focus sits in what just opened (a menu item, a popover's field).
        var p = root.focused
        for _ in 0..<16 {
            guard let n = p else { break }
            let role = n.role
            if ElementContext.layer(role: role, subrole: n.subrole) != nil {
                add(n)
                break
            }
            if role == "AXApplication" || role == "AXWindow" { break }
            p = n.parent
        }
        return out
    }

    /// A dialog's title and the text in it (static texts, a bounded walk,
    /// never under a password field), for the gate: "Delete “Report 12”?
    /// This cannot be undone."
    static func dialogText(_ d: AXNode, title: String, maxNodes: Int = 80) -> String {
        ElementContext.dialogText(of: d, title: title, maxNodes: maxNodes)
    }

    /// The focused element of the app AX may read (`app(target:bound:)`):
    /// its role, name (title, description, placeholder, help, else its
    /// nearest named ancestor) and the dialog around it. Never a value.
    /// Call it off the main thread: an app that hangs answers late.
    public static func focus(of a: NSRunningApplication?) -> (role: String, title: String, context: String)? {
        guard let a else { return nil }
        let root = AXNode.application(pid: a.processIdentifier)
        AXUIElementSetMessagingTimeout(root.element, 0.1)
        guard let f = root.focused else { return nil }
        let role = isSecure(role: f.role, subrole: f.subrole) ? "AXSecureTextField" : reportedRole(role: f.role, subrole: f.subrole)
        var title = ElementContext.name(title: f.title, label: f.label, placeholder: f.string("AXPlaceholderValue") ?? "",
                                        help: f.string(kAXHelpAttribute) ?? "")
        var context = ""
        var p = f.parent
        var depth = 0
        while let n = p, depth < 12, n.role != "AXApplication" {
            depth += 1
            let own = n.title.isEmpty ? n.label : n.title
            if title.isEmpty, n.role != "AXWindow", !own.isEmpty { title = String(own.prefix(ElementContext.nameLimit)) }
            if context.isEmpty, ElementContext.isDialog(role: n.role, subrole: n.subrole, title: own) {
                context = dialogText(n, title: own)
            }
            if !title.isEmpty && !context.isEmpty { break }
            p = n.parent
        }
        return (role, title, context)
    }

    /// The app's on-screen window rectangles in frame pixels (the same
    /// rectangles the capture mask keeps), so the brain can check that a
    /// frame shows nothing outside them.
    public static func windowRects(of a: NSRunningApplication?, mapping: Mapping?) -> [[Int]] {
        guard let a, let m = mapping else { return [] }
        return CaptureSource.maskRects(windows: ScreenCapturer.windowBounds(pid: a.processIdentifier), mapping: m)
    }
}

extension String {
    var nilIfEmpty: String? { isEmpty ? nil : self }
}

/// Lock-safe, allocation-free-on-render Float32 jitter ring buffer for Live TTS playback.
/// Stores owned Float32 samples resampled once on enqueue from `inputRate` (24 kHz) to
/// `outputRate` (live hardware rate, e.g. 48 kHz).
public final class PCMJitterRingBuffer: @unchecked Sendable {
    public struct Stats: Equatable, Sendable {
        public let chunks: Int
        public let bytes: Int
        public let underruns: Int
        public let flushes: Int
        public let prebufMs: Int
        public let bufferedMs: Int
        public let rateIn: Int
        public let rateOut: Int
        public let droppedStale: Int
        public let playing: Bool
    }

    public static let basePrebufferMs = 240.0
    public static let maxPrebufferMs = 450.0
    public static let rebufferHysteresisMs = 180.0
    public static let fadeMs = 6.0

    private var lock = os_unfair_lock()
    private var storage: [Float]
    private var readIdx = 0
    private var writeIdx = 0
    private var count = 0

    private let inputRate: Double
    private var outputRate: Double
    private let capacitySeconds: Double
    private var targetPrebufferMs: Double = PCMJitterRingBuffer.basePrebufferMs
    private var playing = false
    private var turnEnded = false
    private var lastSample: Float = 0
    private var fadeOutRemaining = 0
    private var fadeOutTotal = 0
    private var fadeInRemaining = 0
    private var fadeInTotal = 0

    private var lastEnqueueTime: Double?
    private var interArrivalMs: [Double] = []
    private var generation: UInt64 = 0

    private var chunks = 0
    private var bytes = 0
    private var underruns = 0
    private var flushes = 0
    private var droppedStale = 0

    public init(inputRate: Double = 24_000, outputRate: Double = 48_000, capacitySeconds: Double = 12.0) {
        self.inputRate = max(8_000, inputRate)
        self.outputRate = max(8_000, outputRate)
        self.capacitySeconds = max(2.0, capacitySeconds)
        let cap = max(4_096, Int(self.outputRate * self.capacitySeconds))
        self.storage = [Float](repeating: 0, count: cap)
        self.fadeOutTotal = max(1, Int(self.outputRate * Self.fadeMs / 1000.0))
        self.fadeInTotal = max(1, Int(self.outputRate * Self.fadeMs / 1000.0))
    }

    public func currentGeneration() -> UInt64 {
        os_unfair_lock_lock(&lock)
        let g = generation
        os_unfair_lock_unlock(&lock)
        return g
    }

    public func updateOutputRate(_ newRate: Double) {
        let rate = max(8_000, newRate)
        os_unfair_lock_lock(&lock)
        guard abs(rate - outputRate) > 1.0 else {
            os_unfair_lock_unlock(&lock)
            return
        }
        outputRate = rate
        let hadBufferedAudio = count > 0 || playing
        let cap = max(4_096, Int(outputRate * capacitySeconds))
        storage = [Float](repeating: 0, count: cap)
        readIdx = 0
        writeIdx = 0
        count = 0
        playing = false
        turnEnded = false
        lastSample = 0
        fadeOutRemaining = 0
        fadeInRemaining = 0
        fadeOutTotal = max(1, Int(outputRate * Self.fadeMs / 1000.0))
        fadeInTotal = max(1, Int(outputRate * Self.fadeMs / 1000.0))
        if hadBufferedAudio {
            generation &+= 1
        }
        os_unfair_lock_unlock(&lock)
    }

    /// Converts Int16LE mono PCM (`inputRate`) to owned Float32 samples at `outputRate`
    /// and returns the RMS level in `0...1`. Never throws or touches @MainActor.
    @discardableResult
    public func enqueuePCM16(
        _ pcm: Data,
        expectedGeneration: UInt64? = nil,
        now: Double = CACurrentMediaTime()
    ) -> Double {
        let nIn = pcm.count / 2
        guard nIn > 0 else { return 0 }

        os_unfair_lock_lock(&lock)
        if let exp = expectedGeneration, exp != generation {
            droppedStale += 1
            os_unfair_lock_unlock(&lock)
            return 0
        }
        let outRate = outputRate
        os_unfair_lock_unlock(&lock)

        let ratio = outRate / inputRate
        let nOut = max(1, Int((Double(nIn) * ratio).rounded()))
        var decoded = [Float](repeating: 0, count: nIn)
        var sumSq = 0.0
        pcm.withUnsafeBytes { raw in
            guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return }
            for i in 0..<nIn {
                let lo = UInt16(base[i * 2])
                let hi = UInt16(base[i * 2 + 1]) << 8
                let sample = Float(Int16(bitPattern: lo | hi)) / 32768.0
                decoded[i] = sample
                sumSq += Double(sample) * Double(sample)
            }
        }
        let rms = (sumSq / Double(nIn)).squareRoot()
        let level = rms > 0 ? min(1, max(0, (20 * log10(rms) + 50) / 50)) : 0

        // Linear-interpolated resample from inputRate -> outRate once per chunk off the render thread.
        var resampled: [Float]
        if abs(ratio - 1.0) < 0.001 {
            resampled = decoded
        } else {
            resampled = [Float](repeating: 0, count: nOut)
            let invRatio = inputRate / outRate
            let maxIdx = nIn - 1
            for i in 0..<nOut {
                let pos = Double(i) * invRatio
                let i0 = min(maxIdx, Int(pos))
                let i1 = min(maxIdx, i0 + 1)
                let frac = Float(pos - Double(i0))
                resampled[i] = decoded[i0] + (decoded[i1] - decoded[i0]) * frac
            }
        }

        os_unfair_lock_lock(&lock)
        if let exp = expectedGeneration, exp != generation {
            droppedStale += 1
            os_unfair_lock_unlock(&lock)
            return 0
        }
        // Adapt jitter pre-buffer gently using recent packet inter-arrival p95.
        if let prevT = lastEnqueueTime {
            let dtMs = max(0, (now - prevT) * 1000.0)
            if dtMs > 1 && dtMs < 1_500 {
                interArrivalMs.append(dtMs)
                if interArrivalMs.count > 32 { interArrivalMs.removeFirst(interArrivalMs.count - 32) }
                if interArrivalMs.count >= 6 {
                    let sorted = interArrivalMs.sorted()
                    let p95 = sorted[min(sorted.count - 1, Int(Double(sorted.count - 1) * 0.95))]
                    if p95 > 140 {
                        let want = min(Self.maxPrebufferMs, p95 + 100.0)
                        targetPrebufferMs = min(Self.maxPrebufferMs, max(targetPrebufferMs, targetPrebufferMs * 0.6 + want * 0.4))
                    } else if p95 < 80 {
                        targetPrebufferMs = max(Self.basePrebufferMs, targetPrebufferMs * 0.9 + Self.basePrebufferMs * 0.1)
                    }
                }
            }
        }
        lastEnqueueTime = now
        turnEnded = false

        let cap = storage.count
        if resampled.count >= cap {
            // Keep the newest tail if an absurdly huge chunk arrives.
            let start = resampled.count - cap
            for i in 0..<cap { storage[i] = resampled[start + i] }
            readIdx = 0
            writeIdx = 0
            count = cap
        } else {
            let overflow = (count + resampled.count) - cap
            if overflow > 0 {
                readIdx = (readIdx + overflow) % cap
                count -= overflow
            }
            for s in resampled {
                storage[writeIdx] = s
                writeIdx = (writeIdx + 1) % cap
            }
            count += resampled.count
        }
        chunks += 1
        bytes += pcm.count
        os_unfair_lock_unlock(&lock)
        return level
    }

    /// Marks the end of the current spoken turn so any short tail (< prebuffer) drains smoothly.
    public func endTurn() {
        os_unfair_lock_lock(&lock)
        turnEnded = true
        lastEnqueueTime = nil
        os_unfair_lock_unlock(&lock)
    }

    /// Immediate barge-in / stop / mute reset; invalidates stale in-flight chunks.
    public func flush() {
        os_unfair_lock_lock(&lock)
        generation &+= 1
        readIdx = 0
        writeIdx = 0
        count = 0
        playing = false
        turnEnded = false
        lastEnqueueTime = nil
        if abs(lastSample) > 0.0001 {
            fadeOutRemaining = fadeOutTotal
        } else {
            fadeOutRemaining = 0
        }
        fadeInRemaining = 0
        flushes += 1
        os_unfair_lock_unlock(&lock)
    }

    /// Called by the real-time audio render callback. Zero heap allocations.
    public func read(into dst: UnsafeMutablePointer<Float>, frameCount: Int) {
        os_unfair_lock_lock(&lock)
        let cap = storage.count
        let prebufSamples = max(1, Int(outputRate * targetPrebufferMs / 1000.0))
        let rebufSamples = min(prebufSamples, max(1, Int(outputRate * Self.rebufferHysteresisMs / 1000.0)))

        for i in 0..<frameCount {
            if fadeOutRemaining > 0 {
                let gain = Float(fadeOutRemaining) / Float(max(1, fadeOutTotal))
                dst[i] = lastSample * gain
                fadeOutRemaining -= 1
                if fadeOutRemaining == 0 { lastSample = 0 }
                continue
            }

            if !playing {
                let needed = underruns > 0 ? rebufSamples : prebufSamples
                if count >= needed || (turnEnded && count > 0) {
                    playing = true
                    fadeInRemaining = fadeInTotal
                } else {
                    if turnEnded && count == 0 {
                        turnEnded = false
                    }
                    dst[i] = 0
                    continue
                }
            }

            if count > 0 {
                var s = storage[readIdx]
                readIdx = (readIdx + 1) % cap
                count -= 1
                if fadeInRemaining > 0 {
                    let done = fadeInTotal - fadeInRemaining + 1
                    let gain = Float(done) / Float(max(1, fadeInTotal))
                    s *= gain
                    fadeInRemaining -= 1
                }
                lastSample = s
                dst[i] = s
            } else {
                if turnEnded {
                    playing = false
                    turnEnded = false
                    if abs(lastSample) > 0.0001 {
                        fadeOutRemaining = fadeOutTotal
                        let gain = Float(fadeOutRemaining) / Float(max(1, fadeOutTotal))
                        dst[i] = lastSample * gain
                        fadeOutRemaining -= 1
                        if fadeOutRemaining == 0 { lastSample = 0 }
                    } else {
                        dst[i] = 0
                    }
                } else {
                    // Genuine mid-stream underrun: linear fade-out + hysteresis re-buffer.
                    underruns += 1
                    playing = false
                    if abs(lastSample) > 0.0001 {
                        fadeOutRemaining = fadeOutTotal
                        let gain = Float(fadeOutRemaining) / Float(max(1, fadeOutTotal))
                        dst[i] = lastSample * gain
                        fadeOutRemaining -= 1
                        if fadeOutRemaining == 0 { lastSample = 0 }
                    } else {
                        dst[i] = 0
                    }
                }
            }
        }
        os_unfair_lock_unlock(&lock)
    }

    public var isPlaying: Bool {
        os_unfair_lock_lock(&lock)
        let active = playing || count > 0
        os_unfair_lock_unlock(&lock)
        return active
    }

    public func snapshot() -> Stats {
        os_unfair_lock_lock(&lock)
        let st = Stats(
            chunks: chunks,
            bytes: bytes,
            underruns: underruns,
            flushes: flushes,
            prebufMs: Int(targetPrebufferMs.rounded()),
            bufferedMs: Int((Double(count) / outputRate * 1000.0).rounded()),
            rateIn: Int(inputRate.rounded()),
            rateOut: Int(outputRate.rounded()),
            droppedStale: droppedStale,
            playing: playing
        )
        os_unfair_lock_unlock(&lock)
        return st
    }
}

/// Plays the live agent's voice (PCM16 24 kHz mono chunks) through a continuous
/// jitter-buffered `AVAudioSourceNode` off `@MainActor`.
public final class VoicePlayer {
    public static let inputSampleRate: Double = 24_000
    private let decodeQueue = DispatchQueue(label: "ai.freefall.voice.decode", qos: .userInteractive)
    private let stateLock = NSLock()
    let engine = AVAudioEngine()
    var sourceNode: AVAudioSourceNode?
    let ring: PCMJitterRingBuffer
    var started = false
    var configObserver: NSObjectProtocol?
    public var onLevel: ((Double) -> Void)?

    public init() {
        let initialOut = engine.outputNode.outputFormat(forBus: 0).sampleRate
        self.ring = PCMJitterRingBuffer(
            inputRate: Self.inputSampleRate,
            outputRate: initialOut > 8_000 ? initialOut : 48_000
        )
        self.configObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange,
            object: engine,
            queue: nil
        ) { [weak self] _ in
            self?.handleConfigurationChange()
        }
    }

    deinit {
        if let obs = configObserver { NotificationCenter.default.removeObserver(obs) }
    }

    public var isPlaying: Bool { ring.isPlaying }

    public func snapshot() -> PCMJitterRingBuffer.Stats { ring.snapshot() }

    public func play(_ pcm: Data) {
        guard pcm.count >= 2 else { return }
        let gen = ring.currentGeneration()
        decodeQueue.async { [weak self] in
            guard let self else { return }
            self.ensureStarted()
            let level = self.ring.enqueuePCM16(pcm, expectedGeneration: gen)
            if let cb = self.onLevel { cb(level) }
        }
    }

    /// Signals end of the current spoken turn so a short tail drains smoothly.
    public func endTurn() {
        decodeQueue.async { [weak self] in
            self?.ring.endTurn()
        }
    }

    /// Barge-in / stop / mute: drop pre-buffer and queued audio immediately.
    public func flush() {
        ring.flush()
    }

    public func stop() {
        ring.flush()
        stateLock.lock()
        defer { stateLock.unlock() }
        guard started else { return }
        engine.stop()
        if let node = sourceNode {
            engine.detach(node)
            sourceNode = nil
        }
        started = false
    }

    private func ensureStarted() {
        stateLock.lock()
        defer { stateLock.unlock() }
        guard !started else {
            if !engine.isRunning {
                try? engine.start()
            }
            return
        }
        let outFmt = engine.outputNode.outputFormat(forBus: 0)
        let rate = outFmt.sampleRate > 8_000 ? outFmt.sampleRate : 48_000
        let channels = max(1, outFmt.channelCount)
        ring.updateOutputRate(rate)
        guard let renderFmt = AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: rate,
            channels: channels,
            interleaved: false
        ) else { return }
        let ringRef = ring
        let node = AVAudioSourceNode(format: renderFmt) { _, _, frameCount, audioBufferList -> OSStatus in
            let abl = UnsafeMutableAudioBufferListPointer(audioBufferList)
            let frames = Int(frameCount)
            guard let first = abl.first, let ch0 = first.mData?.assumingMemoryBound(to: Float.self) else {
                return noErr
            }
            ringRef.read(into: ch0, frameCount: frames)
            if abl.count > 1 {
                for idx in 1..<abl.count {
                    if let other = abl[idx].mData?.assumingMemoryBound(to: Float.self) {
                        other.update(from: ch0, count: frames)
                    }
                }
            }
            return noErr
        }
        engine.attach(node)
        engine.connect(node, to: engine.mainMixerNode, format: renderFmt)
        do {
            try engine.start()
            sourceNode = node
            started = true
        } catch {
            engine.detach(node)
        }
    }

    private func handleConfigurationChange() {
        decodeQueue.async { [weak self] in
            guard let self else { return }
            self.stateLock.lock()
            let wasStarted = self.started
            if wasStarted {
                self.engine.stop()
                if let node = self.sourceNode {
                    self.engine.detach(node)
                    self.sourceNode = nil
                }
                self.started = false
            }
            self.stateLock.unlock()
            if wasStarted {
                self.ensureStarted()
            }
        }
    }
}
