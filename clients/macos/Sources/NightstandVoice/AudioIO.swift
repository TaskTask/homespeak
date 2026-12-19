// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import AVFoundation
import NightstandCore

/// The Mac's mic and speakers through one AVAudioEngine. With voice processing on, Apple's voice-processing I/O
/// does echo cancellation and noise suppression, so the mic can stay open while a reply or a ring plays on the
/// built-in speakers. Mic audio comes out as 16 kHz mono s16le (the protocol's format) on the main queue; the
/// output is the Mixer, rendered on the audio thread.
final class AudioIO {
    let mixer: Mixer
    var onMic: (Data) -> Void = { _ in }
    private(set) var running = false
    private(set) var voiceProcessing = false

    private var engine = AVAudioEngine()
    private var source: AVAudioSourceNode?
    private var converter: AVAudioConverter?
    private var monoFormat: AVAudioFormat?
    private let outFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: Double(Wire.sampleRate),
                                          channels: 1, interleaved: true)!
    private var observer: NSObjectProtocol?

    init(mixer: Mixer) {
        self.mixer = mixer
    }

    static func requestMic(_ done: @escaping (Bool) -> Void) {
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: done(true)
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .audio) { ok in DispatchQueue.main.async { done(ok) } }
        default: done(false)
        }
    }

    func start(voiceProcessing vp: Bool) throws {
        stop()
        engine = AVAudioEngine()
        let input = engine.inputNode
        if vp {
            try input.setVoiceProcessingEnabled(true)
            // don't let voice processing turn down other apps' audio while it runs
            input.voiceProcessingOtherAudioDuckingConfiguration =
                AVAudioVoiceProcessingOtherAudioDuckingConfiguration(enableAdvancedDucking: false, duckingLevel: .min)
        }
        voiceProcessing = vp

        // output: the mixer, mono at its own rate; the engine converts to the device
        let fmt = AVAudioFormat(standardFormatWithSampleRate: Double(mixer.rate), channels: 1)!
        let mixer = self.mixer
        let src = AVAudioSourceNode(format: fmt) { _, _, frameCount, abl in
            let bufs = UnsafeMutableAudioBufferListPointer(abl)
            let n = Int(frameCount)
            guard let first = bufs.first?.mData?.assumingMemoryBound(to: Float.self) else { return noErr }
            mixer.render(into: first, count: n)
            for b in bufs.dropFirst() {
                b.mData?.assumingMemoryBound(to: Float.self).update(from: first, count: n)
            }
            return noErr
        }
        engine.attach(src)
        engine.connect(src, to: engine.mainMixerNode, format: fmt)
        source = src

        // input: first channel (voice processing can report several), converted to 16 kHz s16le
        let inFmt = input.outputFormat(forBus: 0)
        guard inFmt.sampleRate > 0, inFmt.channelCount > 0 else { throw AudioError.noInput }
        let mono = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: inFmt.sampleRate, channels: 1,
                                 interleaved: false)!
        monoFormat = mono
        converter = AVAudioConverter(from: mono, to: outFormat)
        input.installTap(onBus: 0, bufferSize: 1024, format: inFmt) { [weak self] buf, _ in self?.convert(buf) }

        observer = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine,
                                                          queue: .main) { [weak self] _ in
            // a device changed (headphones, a display's speakers): rebuild on the new route
            guard let self, self.running else { return }
            log.info("audio configuration changed; restarting")
            try? self.start(voiceProcessing: self.voiceProcessing)
        }
        engine.prepare()
        try engine.start()
        running = true
        log.info("audio: input \(inFmt.sampleRate) Hz x\(inFmt.channelCount), voice processing \(vp)")
    }

    func stop() {
        if let observer { NotificationCenter.default.removeObserver(observer) }
        observer = nil
        guard running || source != nil else { return }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        if let source { engine.detach(source) }
        source = nil
        running = false
    }

    private func convert(_ buf: AVAudioPCMBuffer) {
        guard let converter, let mono = monoFormat, let ch = buf.floatChannelData, buf.frameLength > 0,
              let one = AVAudioPCMBuffer(pcmFormat: mono, frameCapacity: buf.frameLength) else { return }
        one.frameLength = buf.frameLength
        one.floatChannelData![0].update(from: ch[0], count: Int(buf.frameLength))
        let cap = AVAudioFrameCount(Double(buf.frameLength) * outFormat.sampleRate / mono.sampleRate) + 32
        guard let out = AVAudioPCMBuffer(pcmFormat: outFormat, frameCapacity: cap) else { return }
        var fed = false
        var err: NSError?
        _ = converter.convert(to: out, error: &err) { _, status in
            if fed {
                status.pointee = .noDataNow
                return nil
            }
            fed = true
            status.pointee = .haveData
            return one
        }
        guard err == nil, out.frameLength > 0, let p = out.int16ChannelData else { return }
        let data = Data(bytes: p[0], count: Int(out.frameLength) * 2)
        DispatchQueue.main.async { [weak self] in self?.onMic(data) }
    }

    enum AudioError: Error { case noInput }
}
