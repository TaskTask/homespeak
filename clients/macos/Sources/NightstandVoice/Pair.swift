// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import CryptoKit
import Foundation
import Network
import NightstandCore
import Security

/// Browses Bonjour for `_homespeak._tcp` (#38) and resolves each advert to an IPv4 address and port. Main queue.
/// Needs NSBonjourServices and the local network permission (Info.plist); macOS asks once.
final class ServerBrowser {
    var onChange: ([ServerChoice]) -> Void = { _ in }
    var onProblem: (String?) -> Void = { _ in }

    private var browser: NWBrowser?
    private var resolving: [String: NWConnection] = [:]
    private var found: [String: ServerChoice] = [:]          // by instance name

    func start() {
        guard browser == nil else { return }
        let params = NWParameters()
        params.includePeerToPeer = false
        let b = NWBrowser(for: .bonjourWithTXTRecord(type: Pairing.serviceType, domain: nil), using: params)
        b.browseResultsChangedHandler = { [weak self] results, _ in self?.update(results) }
        b.stateUpdateHandler = { [weak self] state in
            switch state {
            case let .failed(e):
                log.error("bonjour: \(e.localizedDescription, privacy: .public)")
                self?.onProblem("Looking for servers failed (\(e.localizedDescription)). Type the address instead.")
            case let .waiting(e):
                // typically the local network permission is off
                self?.onProblem("Can't look on the network (\(e.localizedDescription)): allow Nightstand Voice in "
                                + "System Settings › Privacy & Security › Local Network, or type the address.")
            case .ready:
                self?.onProblem(nil)
            default: break
            }
        }
        b.start(queue: .main)
        browser = b
    }

    func stop() {
        browser?.cancel()
        browser = nil
        resolving.values.forEach { $0.cancel() }
        resolving = [:]
        found = [:]
        onChange([])
    }

    private func update(_ results: Set<NWBrowser.Result>) {
        var live = Set<String>()
        for r in results {
            guard case let .service(name, _, _, _) = r.endpoint else { continue }
            var txt: [String: String] = [:]
            if case let .bonjour(record) = r.metadata { txt = record.dictionary }
            live.insert(name)
            if found[name] == nil && resolving[name] == nil { resolve(name, r.endpoint, txt) }
        }
        for k in Array(found.keys) where !live.contains(k) { found[k] = nil }
        for (k, c) in resolving where !live.contains(k) {
            c.cancel()
            resolving[k] = nil
        }
        publish()
    }

    /// A TCP connection to the service, only to learn its address: closed as soon as it is up.
    private func resolve(_ name: String, _ endpoint: NWEndpoint, _ txt: [String: String]) {
        let params = NWParameters.tcp
        if let ip = params.defaultProtocolStack.internetProtocol as? NWProtocolIP.Options { ip.version = .v4 }
        let c = NWConnection(to: endpoint, using: params)
        resolving[name] = c
        c.stateUpdateHandler = { [weak self, weak c] state in
            guard let self, let c else { return }
            switch state {
            case .ready:
                if case let .hostPort(host, port) = c.currentPath?.remoteEndpoint, case let .ipv4(a) = host {
                    let ip = a.rawValue.map { String($0) }.joined(separator: ".")
                    if let s = ServerChoice.advert(instance: name, txt: txt, host: ip, port: Int(port.rawValue)) {
                        self.found[name] = s
                    }
                }
                c.cancel()
                self.resolving[name] = nil
                self.publish()
            case .failed, .waiting:
                c.cancel()
                self.resolving[name] = nil
            default: break
            }
        }
        c.start(queue: .main)
    }

    private func publish() {
        onChange(found.values.sorted { ($0.name.lowercased(), $0.host) < ($1.name.lowercased(), $1.host) })
    }
}

/// The pair link (`/v1/pair` over wss://). The certificate is pinned on first use: whatever the server shows must
/// match the advert's short pin (or a typed-in pin); with neither, any certificate is taken, and the person checks
/// the short pin shown beside the code against the Devices page. Main queue.
final class PairLink: NSObject, URLSessionWebSocketDelegate {
    var onState: (PairSession.State) -> Void = { _ in }

    private var session: URLSession!
    private var task: URLSessionWebSocketTask?
    private let choice: ServerChoice
    private let hw: String
    private let label: String
    private var certPin: String?
    private var problem: String?
    private var pair: PairSession?
    private var done = false

    init(choice: ServerChoice, hw: String, label: String) {
        self.choice = choice
        self.hw = hw
        self.label = label
        super.init()
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 15
        session = URLSession(configuration: cfg, delegate: self, delegateQueue: .main)
    }

    func start() {
        guard let url = URL(string: choice.server + "/v1/pair") else {
            return finish(.failed("\(choice.server) isn't a server address."))
        }
        let t = session.webSocketTask(with: url)
        t.maximumMessageSize = 1 << 16
        task = t
        onState(.connecting)
        t.resume()
    }

    /// The person's answer once a token came (`PairSession.confirm`).
    func confirm(_ yes: Bool) {
        guard var p = pair else { return }
        p.confirm(yes)
        pair = p
        onState(p.state)
    }

    func cancel() {
        done = true
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        session.invalidateAndCancel()
    }

    private func finish(_ state: PairSession.State) {
        guard !done else { return }
        done = true
        onState(state)
        task?.cancel(with: .normalClosure, reason: nil)
        task = nil
        session.finishTasksAndInvalidate()
    }

    private func receive(_ t: URLSessionWebSocketTask) {
        t.receive { [weak self] result in
            DispatchQueue.main.async {
                guard let self, !self.done, t === self.task, var p = self.pair else { return }
                switch result {
                case let .success(.string(text)):
                    if let reply = p.handle(text) { t.send(.string(reply)) { _ in } }
                    self.pair = p
                    if p.finished { return self.finish(p.state) }
                    self.onState(p.state)
                    self.receive(t)
                case .success:
                    self.receive(t)
                case let .failure(e):
                    p.closed(code: t.closeCode.rawValue, error: self.problem ?? self.describe(t, e))
                    self.finish(p.state)
                }
            }
        }
    }

    private func describe(_ t: URLSessionWebSocketTask, _ e: Error) -> String {
        if let r = t.response as? HTTPURLResponse {
            switch r.statusCode {
            case 403: return "The server only pairs over wss://."
            case 404: return "Pairing is off on this server."
            case 429: return "Too many pairing attempts from this Mac; wait a few minutes."
            case 101: break
            default: return "The server refused the pair link (HTTP \(r.statusCode))."
            }
        }
        return "Can't reach \(choice.server): \((e as NSError).localizedDescription)"
    }

    // MARK: URLSessionWebSocketDelegate (delegate queue: main)
    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              let trust = challenge.protectionSpace.serverTrust else {
            return completionHandler(.performDefaultHandling, nil)
        }
        guard let chain = SecTrustCopyCertificateChain(trust) as? [SecCertificate], let leaf = chain.first else {
            return completionHandler(.cancelAuthenticationChallenge, nil)
        }
        let got = SHA256.hash(data: SecCertificateCopyData(leaf) as Data).map { String(format: "%02x", $0) }.joined()
        guard Pairing.pinMatches(sha256Hex: got, expected: choice.pin) else {
            log.error("pairing: \(self.choice.server, privacy: .public) shows certificate \(got, privacy: .public), not the expected pin")
            problem = "\(choice.server) shows a certificate with pin \(Pairing.prettyShort(got)), not the "
                + "\(choice.advertised ? "advertised" : "given") \(Pairing.prettyShort(choice.pin)). Not pairing."
            return completionHandler(.cancelAuthenticationChallenge, nil)
        }
        if let seen = certPin, seen != got {
            problem = "The server's certificate changed during pairing. Not pairing."
            return completionHandler(.cancelAuthenticationChallenge, nil)
        }
        certPin = got
        completionHandler(.useCredential, URLCredential(trust: trust))
    }

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask, didOpenWithProtocol protocol: String?) {
        guard webSocketTask === task, let pin = certPin else {
            if webSocketTask === task { finish(.failed("The server showed no certificate.")) }
            return
        }
        // a full pin typed in by the person already names this certificate: nothing to confirm afterwards
        pair = PairSession(hw: hw, certPin: pin, vouched: !choice.advertised && choice.pin.count == 64)
        webSocketTask.send(.string(Pairing.hello(hw: hw, name: label, fw: Satellite.fw))) { _ in }
        receive(webSocketTask)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard let error, task === self.task, pair == nil else { return }
        // failed before the link opened (unreachable, the pin, an HTTP refusal)
        let t = task as? URLSessionWebSocketTask
        finish(.failed(problem ?? (t.map { describe($0, error) } ?? error.localizedDescription)))
    }
}
