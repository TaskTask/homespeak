// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import CryptoKit
import Foundation
import NightstandCore
import Security

/// Server trust for wss:// and https:// (#19): the server's certificate is self-signed, so no CA vouches for it;
/// with a pin, exactly the certificate whose SHA-256 is the pin is accepted, and nothing else. Without one, the
/// system's usual checks apply (which a self-signed certificate fails).
func pinnedTrust(_ challenge: URLAuthenticationChallenge, pin: String?)
    -> (URLSession.AuthChallengeDisposition, URLCredential?)
{
    guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust,
          let trust = challenge.protectionSpace.serverTrust, let pin else {
        return (.performDefaultHandling, nil)
    }
    guard let chain = SecTrustCopyCertificateChain(trust) as? [SecCertificate], let leaf = chain.first else {
        return (.cancelAuthenticationChallenge, nil)
    }
    let der = SecCertificateCopyData(leaf) as Data
    let got = SHA256.hash(data: der).map { String(format: "%02x", $0) }.joined()
    if CertPin.matches(sha256Hex: got, pin: pin) {
        return (.useCredential, URLCredential(trust: trust))
    }
    log.error("the server's certificate (sha256 \(got, privacy: .public)) doesn't match the pin; not connecting")
    return (.cancelAuthenticationChallenge, nil)
}

/// The WebSocket to /v1/device, with the bearer token, reconnecting with backoff (1 s doubling to 30 s) as the
/// laptop client. Everything it calls back runs on the main queue.
final class Connection: NSObject, URLSessionWebSocketDelegate {
    var onText: (String) -> Void = { _ in }
    var onData: (Data) -> Void = { _ in }
    var onState: (LinkState) -> Void = { _ in }
    /// The device name the link is for, for messages.
    var name = legacyDeviceName

    private var session: URLSession!
    private var task: URLSessionWebSocketTask?
    private var url: URL?
    private var token = ""
    private var pin: String?
    private var open = false
    private var generation = 0
    private var backoff = 1.0
    private var lastHeard = Date()
    private var retry: DispatchWorkItem?

    override init() {
        super.init()
        session = URLSession(configuration: .default, delegate: self, delegateQueue: .main)
    }

    var isOpen: Bool { open }

    func start(url: URL, token: String, pin: String?) {
        stop()
        self.url = url
        self.token = token
        self.pin = pin
        backoff = 1
        connect()
    }

    func stop() {
        retry?.cancel()
        retry = nil
        generation += 1
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        url = nil
        if open {
            open = false
        }
        onState(.disconnected(nil))
    }

    private func connect() {
        guard let url else { return }
        generation += 1
        var req = URLRequest(url: url)
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        req.timeoutInterval = 10
        let t = session.webSocketTask(with: req)
        t.maximumMessageSize = 1 << 20
        task = t
        onState(.connecting)
        t.resume()
        receive(t, generation)
    }

    /// Called once a second: the server pings every 10 s, so 30 s of nothing means the link is dead.
    func watchdog() {
        if open && Date().timeIntervalSince(lastHeard) > 30 {
            log.info("no word from the server for 30 s; reconnecting")
            dropped("no answer from the server")
        }
    }

    @discardableResult
    func send(_ text: String) -> Bool {
        guard open, let task else { return false }
        task.send(.string(text)) { _ in }
        return true
    }

    @discardableResult
    func send(_ data: Data) -> Bool {
        guard open, let task else { return false }
        task.send(.data(data)) { _ in }
        return true
    }

    private func receive(_ t: URLSessionWebSocketTask, _ gen: Int) {
        t.receive { [weak self] result in
            DispatchQueue.main.async {
                guard let self, gen == self.generation else { return }
                switch result {
                case let .success(m):
                    self.lastHeard = Date()
                    switch m {
                    case let .string(s): self.onText(s)
                    case let .data(d): self.onData(d)
                    @unknown default: break
                    }
                    self.receive(t, gen)
                case let .failure(e):
                    self.dropped(self.describe(t, e))
                }
            }
        }
    }

    private func describe(_ t: URLSessionWebSocketTask, _ e: Error) -> String {
        if let why = closeDescription(code: t.closeCode.rawValue,
                                      reason: t.closeReason.map { String(decoding: $0, as: UTF8.self) } ?? "") {
            return why
        }
        if let r = t.response as? HTTPURLResponse {
            switch r.statusCode {
            case 401: return "the server refused the token (401)"
            case 404: return "the server doesn't know \(name) (404): pair again, or add it to voice.yaml"
            case 403: return "the server refused plain ws:// (403): use its wss:// address and certificate pin"
            case 101: break
            default: return "HTTP \(r.statusCode)"
            }
        }
        return (e as NSError).localizedDescription
    }

    private func dropped(_ why: String) {
        guard url != nil else { return }
        generation += 1
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        open = false
        log.info("link down: \(why, privacy: .public); retrying in \(Int(self.backoff)) s")
        onState(.disconnected(why))
        let item = DispatchWorkItem { [weak self] in self?.connect() }
        retry = item
        DispatchQueue.main.asyncAfter(deadline: .now() + backoff, execute: item)
        backoff = min(backoff * 2, 30)
    }

    // MARK: URLSessionWebSocketDelegate (delegate queue: main)
    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        let (d, c) = pinnedTrust(challenge, pin: pin)
        completionHandler(d, c)
    }

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask, didOpenWithProtocol protocol: String?) {
        guard webSocketTask === task else { return }
        open = true
        backoff = 1
        lastHeard = Date()
        log.info("connected as \(self.name, privacy: .public)")
        onState(.connected)
    }

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                    didCloseWith closeCode: URLSessionWebSocketTask.CloseCode, reason: Data?) {
        guard webSocketTask === task else { return }
        dropped(closeDescription(code: closeCode.rawValue,
                                 reason: reason.map { String(decoding: $0, as: UTF8.self) } ?? "")
                ?? "closed by the server (\(closeCode.rawValue))")
    }
}

/// GETs for .nsnd files: no redirects (the URL was checked to be the voice server), capped at 4 MB.
final class SoundFetcher: NSObject, URLSessionTaskDelegate {
    private var session: URLSession!
    /// The link's pin: a server on wss:// sends https:// sound URLs on the same origin and certificate.
    var pin: String?

    override init() {
        super.init()
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 30
        session = URLSession(configuration: cfg, delegate: self, delegateQueue: nil)
    }

    func get(_ url: URL, done: @escaping (Result<Data, Error>) -> Void) {
        session.dataTask(with: url) { data, resp, err in
            let result: Result<Data, Error>
            if let err {
                result = .failure(err)
            } else if let r = resp as? HTTPURLResponse, r.statusCode != 200 {
                result = .failure(URLError(.badServerResponse))
            } else if let data, data.count <= Nsnd.maxBytes {
                result = .success(data)
            } else {
                result = .failure(URLError(.dataLengthExceedsMaximum))
            }
            DispatchQueue.main.async { done(result) }
        }.resume()
    }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        let (d, c) = pinnedTrust(challenge, pin: pin)
        completionHandler(d, c)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}
