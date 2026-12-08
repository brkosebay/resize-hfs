// SPDX-License-Identifier: MIT
import Foundation
import XCTest
@testable import ResizeCore

final class CheckedLwVMTests: XCTestCase {
    typealias Run = CheckedLwVM.Run

    private func header(_ bundle: String = "p105-40gib", copy: String = "primary") throws -> [UInt8] {
        let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        return Array(try Data(contentsOf: root.appendingPathComponent("Fixtures/\(bundle)/lwvm-\(copy).bin")))
    }

    private func put(_ value: UInt64, at offset: Int, width: Int, in bytes: inout [UInt8]) {
        for i in 0..<width { bytes[offset + i] = UInt8(truncatingIfNeeded: value >> (8 * i)) }
    }

    private func edit(_ bytes: [UInt8], _ change: (inout [UInt8]) -> Void) -> [UInt8] {
        var edited = bytes
        change(&edited)
        edited[0x2c..<0x30] = [0, 0, 0, 0]
        let crc = GPTLikeHeaderDiagnostic.crc32(edited)
        put(UInt64(crc), at: 0x2c, width: 4, in: &edited)
        return edited
    }

    func testObservedAndProjectedRunsAgreeWithOrchardFixtures() throws {
        let before = try CheckedLwVM(primary: header(), backup: header(copy: "backup"))
        let after = try CheckedLwVM(primary: header("p105-released"), backup: header("p105-released", copy: "backup"))
        XCTAssertEqual(before.chunkBytes, 64 << 20)
        XCTAssertEqual(before.partitions[1].bytes, 60_701_716_480)
        XCTAssertEqual(after.partitions[1].bytes, 40 << 30)
        // System + Data fill 945 chunks, as on N42. The synthetic fixture starts System at
        // 0x1000, not 0x6000, so Data ends 0x5000 before the limit: the six free chunks are
        // physically free but no new entry can address them.
        XCTAssertEqual(before.virtualEnd, 945 * (64 << 20) + 0x6000)
        XCTAssertEqual(before.virtualRoomBytes, 0x5000)
        XCTAssertEqual(before.freeRuns, [Run(firstChunk: 947, chunkCount: 6)])
        XCTAssertEqual(before.usableRuns, [])
        // 271 chunks are physically free, but only 264 whole chunks fit before the limit.
        XCTAssertEqual(after.virtualRoomBytes, before.virtualEnd - after.partitions[1].end)
        XCTAssertEqual(after.freeRuns, [Run(firstChunk: 682, chunkCount: 271)])
        XCTAssertEqual(after.usableRuns, [Run(firstChunk: 682, chunkCount: 264)])
        XCTAssertEqual(try before.projectedUsableRuns(for: 2, retainedBytes: 40 << 30), after.usableRuns)
        XCTAssertEqual(before.emptyDescriptorSlots, 6)
    }

    func testProjectionFollowsPhysicalSlotsAndKeepsPartialLastChunk() throws {
        let shuffled = edit(try header()) { bytes in
            let first = 0x800 + 2 * 42, later = 0x800 + 2 * 700
            bytes.swapAt(first, later)
            bytes.swapAt(first + 1, later + 1)
        }
        let snapshot = try CheckedLwVM(primary: shuffled, backup: shuffled)
        XCTAssertEqual(snapshot.partitions[1].physicalChunks[0], 700)
        let expected = [Run(firstChunk: 701, chunkCount: 252), Run(firstChunk: 682, chunkCount: 18),
                        Run(firstChunk: 42, chunkCount: 1)]
        XCTAssertEqual(try snapshot.projectedUsableRuns(for: 2, retainedBytes: 40 << 30), expected)
        let partial = (UInt64(40) << 30) - snapshot.chunkBytes + 4096
        XCTAssertEqual(try snapshot.projectedUsableRuns(for: 2, retainedBytes: partial), expected)
        XCTAssertEqual(snapshot.freeRuns, [Run(firstChunk: 947, chunkCount: 6)])
    }

    func testVirtualRoomAndOccupiedNextDescriptorLimitPhysicalFreeSpace() throws {
        let original = try header("p105-released")
        let limit = try CheckedLwVM(primary: original, backup: original).virtualEnd
        let reducedRoom = edit(original) { bytes in
            let end = limit - (64 << 20)
            put(end - (40 << 30), at: 0x280 + 32, width: 8, in: &bytes)
            put(end, at: 0x280 + 40, width: 8, in: &bytes)
        }
        let layout = try CheckedLwVM(primary: reducedRoom, backup: reducedRoom)
        XCTAssertEqual(layout.freeRuns, [Run(firstChunk: 682, chunkCount: 271)])
        XCTAssertEqual(layout.usableRuns, [Run(firstChunk: 682, chunkCount: 1)])
        let occupied = edit(reducedRoom) { $0[0x300] = 1 }
        let blocked = try CheckedLwVM(primary: occupied, backup: occupied)
        XCTAssertEqual(blocked.emptyDescriptorSlots, 0)
        XCTAssertEqual(blocked.usableRuns, [])
    }

    func testBootAndRootNeedTwoDescriptorsAndEnoughContiguousRoom() throws {
        let original = try header("p105-released")
        let oneSlot = edit(original) { $0[0x380] = 1 }
        let snapshot = try CheckedLwVM(primary: oneSlot, backup: oneSlot)
        let oneEntry = OrchardFreeSpace(runs: snapshot.usableRuns, disk: snapshot)
        XCTAssertNotNil(oneEntry.installableRun)
        XCTAssertNil(oneEntry.bootAndRoot)
        XCTAssertTrue(oneEntry.bootAndRootUnavailableReason!.contains("two consecutive empty descriptors"))

        let limit = try CheckedLwVM(primary: original, backup: original).virtualEnd
        let onlyRootFits = edit(original) { bytes in
            let end = limit - (8 << 30)
            put(end - (40 << 30), at: 0x280 + 32, width: 8, in: &bytes)
            put(end, at: 0x280 + 40, width: 8, in: &bytes)
        }
        let small = try CheckedLwVM(primary: onlyRootFits, backup: onlyRootFits)
        let capped = OrchardFreeSpace(runs: small.usableRuns, disk: small)
        XCTAssertEqual(capped.largestInstallableRunBytes, 8 << 30)
        XCTAssertNil(capped.bootAndRoot)
    }

    func testUnencryptedContiguousExistingBootLeavesWholeRunForRoot() throws {
        // Model a contiguous XBOOTLDR in the first descriptor.
        let existing = edit(try header("p105-released")) { bytes in
            bytes[0x200..<0x210] = [0xbc, 0x13, 0xc2, 0xff, 0x59, 0xe6, 0x42, 0x62,
                                    0xa3, 0x52, 0xb2, 0x75, 0xfd, 0x6f, 0x71, 0x72]
        }
        let disk = try CheckedLwVM(primary: existing, backup: existing)
        let space = OrchardFreeSpace(runs: disk.usableRuns, disk: disk)
        XCTAssertEqual(space.bootAndRoot?.createsBoot, false)
        XCTAssertEqual(space.bootAndRoot?.bootFirstChunk, 1)
        XCTAssertEqual(space.bootAndRoot?.rootFirstChunk, 682)
        XCTAssertEqual(space.bootAndRoot?.rootBytes, space.largestAddressableRunBytes)
        let encrypted = edit(existing) { $0[0x230] = 1 }
        let protectedDisk = try CheckedLwVM(primary: encrypted, backup: encrypted)
        let newBoot = OrchardFreeSpace(runs: protectedDisk.usableRuns, disk: protectedDisk)
        XCTAssertEqual(newBoot.bootAndRoot?.createsBoot, true)
    }

    func testExistingLinuxCandidatesRequireCompatibleTypeAttributesGeometryAndSize() throws {
        let original = try header("p105-allocated")
        func candidates(_ bytes: [UInt8]) throws -> [OrchardRootCandidate] {
            let disk = try CheckedLwVM(primary: bytes, backup: bytes)
            return OrchardFreeSpace(runs: disk.usableRuns, disk: disk).existingRootCandidates
        }
        let candidate = try XCTUnwrap(candidates(original).first)
        XCTAssertEqual(candidate.partitionNumber, 3)
        XCTAssertEqual(candidate.physicalStartBytes, 45_768_245_248)
        XCTAssertEqual(candidate.bytes, 17_752_043_520)
        XCTAssertTrue(candidate.replacesContents)
        XCTAssertTrue(candidate.requiresKernelGeometryConfirmation)

        let encrypted = edit(original) { $0[0x330] = 1 }
        let foreign = edit(original) { $0[0x300] ^= 1 }
        let discontiguous = edit(original) { bytes in
            // Interchange two owned chunks while preserving the coverage map.
            bytes.swapAt(0x800 + 2 * 682, 0x800 + 2 * 683)
        }
        for bytes in [encrypted, foreign, discontiguous] {
            XCTAssertTrue(try candidates(bytes).isEmpty)
        }

        let disk = try CheckedLwVM(primary: original, backup: original)
        let linux = disk.partitions[2], minimum: UInt64 = 8 << 30
        let atMinimum = edit(original) { bytes in
            put(linux.begin + minimum, at: 0x328, width: 8, in: &bytes)
            for chunk in linux.physicalChunks.dropFirst(Int(minimum / disk.chunkBytes)) {
                put(0xf111, at: 0x800 + 2 * chunk, width: 2, in: &bytes)
            }
        }
        XCTAssertEqual(try candidates(atMinimum).first?.bytes, minimum)
        let justBelow = edit(atMinimum) { bytes in
            put(linux.begin + minimum - 4096, at: 0x328, width: 8, in: &bytes)
        }
        XCTAssertTrue(try candidates(justBelow).isEmpty)
    }

    func testInvalidOrDivergentHeadersAreRefused() throws {
        let primary = try header()
        let differentValidCopy = edit(primary) { $0[16] ^= 1 }
        XCTAssertThrowsError(try CheckedLwVM(primary: primary, backup: differentValidCopy))
        var corrupt = primary
        corrupt[1024] ^= 1
        XCTAssertThrowsError(try CheckedLwVM(primary: corrupt, backup: corrupt))
        let duplicateUUID = edit(primary) { bytes in
            bytes[0x290..<0x2a0] = bytes[0x210..<0x220]
        }
        XCTAssertThrowsError(try CheckedLwVM(primary: duplicateUUID, backup: duplicateUUID))
        let overlaps = edit(primary) { bytes in
            put(4096, at: 0x280 + 32, width: 8, in: &bytes)
        }
        XCTAssertThrowsError(try CheckedLwVM(primary: overlaps, backup: overlaps))
    }

    func testBadMapWordsAndIncompleteCoverageAreRefused() throws {
        let original = try header()
        let changes: [(slot: Int, word: UInt64)] = [
            (0, 0xf111), (947, 0xf000), (953, 0xf111),
            (43, 0x1000), (42, 0x2000), (42, 0xf111),
        ]
        for (slot, word) in changes {
            let invalid = edit(original) { bytes in
                put(word, at: 0x800 + slot * 2, width: 2, in: &bytes)
            }
            XCTAssertThrowsError(try CheckedLwVM(primary: invalid, backup: invalid), "slot \(slot) word \(word)")
        }
    }
}
