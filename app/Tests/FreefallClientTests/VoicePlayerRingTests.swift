import Foundation
import Testing
@testable import FreefallClient

/// Deterministic tests for PCMJitterRingBuffer: continuous playback across
/// bursty Gemini Live jitter, short-turn draining, fade/hysteresis on genuine
/// underrun, generation-tagged barge-in flushes, and 24 kHz -> 48 kHz resampling.
@Suite struct VoicePlayerRingTests {
    private func makeSinePCM16(samples: Int, rate: Double = 24_000, freq: Double = 440, amp: Float = 0.5) -> Data {
        var data = Data(capacity: samples * 2)
        for i in 0..<samples {
            let s = sin(2.0 * Double.pi * freq * Double(i) / rate) * Double(amp)
            let q = Int16(max(-32767.0, min(32767.0, (s * 32767.0).rounded())))
            let u = UInt16(bitPattern: q)
            data.append(UInt8(u & 0xFF))
            data.append(UInt8((u >> 8) & 0xFF))
        }
        return data
    }

    @Test func burstyJitterPlaysContinuouslyWithZeroUnderruns() {
        let ring = PCMJitterRingBuffer(inputRate: 24_000, outputRate: 48_000)
        // Real-time stream of 40 ms packets (960 samples @ 24 kHz) arriving in bursts
        // with 150-220 ms gaps between bursts.
        let arrivalMs: [Double] = [
            0, 2, 4, 6, 8, 10, 12,
            190, 192, 194, 196, 198,
            410, 412, 414, 416, 418, 420,
            580, 582, 584, 586,
            800, 802, 804, 806, 808,
        ]
        let chunk = makeSinePCM16(samples: 960)
        let blockSize = 512  // 10.67 ms @ 48 kHz
        let blockMs = Double(blockSize) / 48_000.0 * 1000.0
        var buf = [Float](repeating: 0, count: blockSize)
        var nextIdx = 0
        var tMs = 0.0
        var startedPlaying = false
        var zeroBlocksAfterStart = 0

        while tMs <= 950.0 {
            while nextIdx < arrivalMs.count && arrivalMs[nextIdx] <= tMs {
                ring.enqueuePCM16(chunk, now: arrivalMs[nextIdx] / 1000.0)
                nextIdx += 1
            }
            ring.read(into: &buf, frameCount: blockSize)
            let peak = buf.reduce(Float(0)) { max($0, abs($1)) }
            if !startedPlaying && peak > 0.05 {
                startedPlaying = true
            } else if startedPlaying && peak < 0.0001 {
                zeroBlocksAfterStart += 1
            }
            tMs += blockMs
        }

        ring.endTurn()
        let stats = ring.snapshot()
        #expect(startedPlaying)
        #expect(stats.underruns == 0)
        #expect(zeroBlocksAfterStart == 0)
        #expect(stats.prebufMs >= 240)
        #expect(stats.rateIn == 24_000)
        #expect(stats.rateOut == 48_000)
    }

    @Test func shortSinglePacketWaitsForEndTurnThenDrains() {
        let ring = PCMJitterRingBuffer(inputRate: 24_000, outputRate: 48_000)
        // 100 ms (< 240 ms base pre-buffer).
        let chunk = makeSinePCM16(samples: 2_400)
        ring.enqueuePCM16(chunk, now: 0.0)

        var buf = [Float](repeating: 0, count: 512)
        ring.read(into: &buf, frameCount: 512)
        let silentPeak = buf.reduce(Float(0)) { max($0, abs($1)) }
        #expect(silentPeak == 0)
        #expect(ring.snapshot().playing == false)

        ring.endTurn()
        var nonZeroSamples = 0
        for _ in 0..<12 {
            ring.read(into: &buf, frameCount: 512)
            nonZeroSamples += buf.filter { abs($0) > 0.0001 }.count
        }
        // 2,400 @ 24 kHz resampled to 48 kHz = 4,800 samples.
        #expect(nonZeroSamples >= 4_790)
        #expect(ring.snapshot().underruns == 0)
        #expect(ring.isPlaying == false)
    }

    @Test func genuineUnderrunFadesOutSmoothlyAndRebuffersWithHysteresis() {
        let ring = PCMJitterRingBuffer(inputRate: 24_000, outputRate: 48_000)
        // 250 ms triggers initial playback (6,000 samples @ 24 kHz = 12,000 @ 48 kHz).
        ring.enqueuePCM16(makeSinePCM16(samples: 6_000, freq: 300, amp: 0.6), now: 0.0)

        // Drain 12,000 samples plus 512 past the end to force an underrun.
        var buf = [Float](repeating: 0, count: 512)
        var maxJump = Float(0)
        var prev: Float = 0
        for _ in 0..<26 {
            ring.read(into: &buf, frameCount: 512)
            for s in buf {
                maxJump = max(maxJump, abs(s - prev))
                prev = s
            }
        }
        let afterUnderrun = ring.snapshot()
        #expect(afterUnderrun.underruns >= 1)
        #expect(afterUnderrun.playing == false)
        // Smooth linear fade-out avoids hard step clicks.
        #expect(maxJump < 0.08)

        // Feeding 100 ms (< 180 ms hysteresis) stays paused.
        ring.enqueuePCM16(makeSinePCM16(samples: 2_400), now: 0.4)
        ring.read(into: &buf, frameCount: 512)
        #expect(ring.snapshot().playing == false)

        // Feeding another 100 ms (total 200 ms >= 180 ms) resumes smoothly.
        ring.enqueuePCM16(makeSinePCM16(samples: 2_400), now: 0.45)
        ring.read(into: &buf, frameCount: 512)
        #expect(ring.snapshot().playing == true)
    }

    @Test func flushDropsStaleGenerationChunksAndResetsState() {
        let ring = PCMJitterRingBuffer(inputRate: 24_000, outputRate: 48_000)
        let gen0 = ring.currentGeneration()
        ring.enqueuePCM16(makeSinePCM16(samples: 6_000), expectedGeneration: gen0, now: 0.0)
        #expect(ring.isPlaying == true)

        ring.flush()
        #expect(ring.isPlaying == false)

        let lvl = ring.enqueuePCM16(makeSinePCM16(samples: 2_400), expectedGeneration: gen0, now: 0.1)
        #expect(lvl == 0)
        let st = ring.snapshot()
        #expect(st.droppedStale == 1)
        #expect(st.flushes == 1)
        #expect(ring.isPlaying == false)
    }

    @Test func resampleDoublesFrameCountAndEmptyRateSwitchKeepsFirstChunk() {
        let ring = PCMJitterRingBuffer(inputRate: 24_000, outputRate: 44_100)
        let gen = ring.currentGeneration()
        // First start switching from 44.1 -> 48 kHz while empty must NOT drop chunk 1.
        ring.updateOutputRate(48_000)
        ring.enqueuePCM16(makeSinePCM16(samples: 1_200), expectedGeneration: gen, now: 0.0)
        let st = ring.snapshot()
        #expect(st.droppedStale == 0)
        #expect(st.rateOut == 48_000)
        // 1,200 samples @ 24 kHz = 2,400 samples @ 48 kHz = 50 ms.
        #expect(st.bufferedMs == 50)
    }
}
