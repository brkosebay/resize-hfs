// SPDX-License-Identifier: MIT
import Foundation
import XCTest
@testable import ResizeCore

/// iOS 8.4.1's LwVM refuses a header with a partition ending past
/// `CheckedLwVM.virtualEnd`, so new entries get only the room before it.
final class LwVMVirtualLimitTests: XCTestCase {
    typealias Run = CheckedLwVM.Run

    // iPhone5,2 (N42) stock geometry: System from 0x6000, Data ending exactly at the limit.
    private let media: UInt64 = 16_000_000_000
    private let chunk: UInt64 = 16 << 20
    private let systemBegin: UInt64 = 0x6000
    private let systemBytes: UInt64 = 2_384_248_832
    private let dataBytes: UInt64 = 13_470_220_288
    private var dataBegin: UInt64 { systemBegin + systemBytes }
    private let limit: UInt64 = 0x3_b100_6000

    private func put(_ value: UInt64, at offset: Int, width: Int, in bytes: inout [UInt8]) {
        for i in 0..<width { bytes[offset + i] = UInt8(truncatingIfNeeded: value >> (8 * i)) }
    }

    private func sealed(_ bytes: [UInt8]) -> [UInt8] {
        var copy = bytes
        copy[0x2c..<0x30] = [0, 0, 0, 0]
        put(UInt64(GPTLikeHeaderDiagnostic.crc32(copy)), at: 0x2c, width: 4, in: &copy)
        return copy
    }

    /// A made-up N42-shaped header: System on chunks 1..143, Data's first
    /// `dataChunks` on the chunks after it, the rest free.
    private func n42Header(dataEnd: UInt64? = nil) -> [UInt8] {
        let end = dataEnd ?? dataBegin + dataBytes
        var bytes = [UInt8](repeating: 0, count: 4096)
        bytes[0..<16] = [0x6a, 0x90, 0x88, 0xcf, 0x8a, 0xfd, 0x63, 0x0a,
                         0xe3, 0x51, 0xe2, 0x48, 0x87, 0xe0, 0xb9, 0x8b]
        bytes[16..<32] = ArraySlice((1...16).map { UInt8($0) })
        put(media, at: 0x20, width: 8, in: &bytes)
        put(2, at: 0x28, width: 4, in: &bytes)
        let hfs: [UInt8] = [0x48, 0x46, 0x53, 0x00, 0x00, 0x00, 0x11, 0xaa,
                            0xaa, 0x11, 0x00, 0x30, 0x65, 0x43, 0xec, 0xac]
        let entries: [(String, UInt64, UInt64, UInt64)] = [
            ("System", systemBegin, systemBegin + systemBytes, 0),
            ("Data", dataBegin, end, 0x3000000000000),
        ]
        var slot = 1
        var words = [UInt64](repeating: 0xf111, count: 1024)
        words[0] = 0xf000
        for i in Int(media / chunk)..<1024 { words[i] = 0xf3ff }
        for (index, (name, begin, finish, attributes)) in entries.enumerated() {
            let offset = 0x200 + 0x80 * index
            bytes[offset..<offset + 16] = ArraySlice(hfs)
            bytes[offset + 16..<offset + 32] = ArraySlice((1...16).map { UInt8($0 + 16 * (index + 2)) })
            put(begin, at: offset + 32, width: 8, in: &bytes)
            put(finish, at: offset + 40, width: 8, in: &bytes)
            put(attributes, at: offset + 48, width: 8, in: &bytes)
            for (i, unit) in name.utf16.enumerated() { put(UInt64(unit), at: offset + 56 + 2 * i, width: 2, in: &bytes) }
            for logical in 0..<Int((finish - begin + chunk - 1) / chunk) {
                words[slot] = UInt64(index << 12 | logical)
                slot += 1
            }
        }
        for (i, word) in words.enumerated() { put(word, at: 0x800 + 2 * i, width: 2, in: &bytes) }
        return sealed(bytes)
    }

    func testLimitFollowsTheN42Geometry() {
        XCTAssertEqual(CheckedLwVM.chunkBytes(mediaBytes: media), chunk)
        XCTAssertEqual(CheckedLwVM.virtualEnd(mediaBytes: media, chunkBytes: chunk), limit)
        XCTAssertEqual(dataBegin + dataBytes, limit)
        XCTAssertEqual(CheckedLwVM.virtualEnd(mediaBytes: 8 * chunk, chunkBytes: chunk), 0)
    }

    func testStockLayoutEndingAtTheLimitHasNoVirtualRoom() throws {
        let header = n42Header()
        let disk = try CheckedLwVM(primary: header, backup: header)
        XCTAssertEqual(disk.chunkBytes, chunk)
        XCTAssertEqual(disk.virtualEnd, limit)
        XCTAssertEqual(disk.virtualRoomBytes, 0)
        XCTAssertEqual(disk.freeRuns, [Run(firstChunk: 947, chunkCount: 6)])
        XCTAssertEqual(disk.usableRuns, [])
        XCTAssertNil(OrchardFreeSpace(runs: disk.usableRuns, disk: disk).installableRun)
    }

    func testPartitionEndingPastTheLimitIsRefused() throws {
        // One block past the limit, with Data's chunk count unchanged.
        let header = n42Header(dataEnd: limit + 4096)
        XCTAssertThrowsError(try CheckedLwVM(primary: header, backup: header)) { error in
            XCTAssertEqual(error as? CheckedLwVMError, .virtualLimit)
        }
        // A whole chunk past the limit, as an allocator using the medium's end would write.
        let overrun = n42Header(dataEnd: limit + chunk)
        XCTAssertThrowsError(try CheckedLwVM(primary: overrun, backup: overrun)) { error in
            XCTAssertEqual(error as? CheckedLwVMError, .virtualLimit)
        }
    }

    func testReleasedRoomEndsAtTheLimitNotTheMedium() throws {
        let retained: UInt64 = 4 << 30
        let stock = n42Header()
        let before = try CheckedLwVM(primary: stock, backup: stock)
        let released = n42Header(dataEnd: dataBegin + retained)
        let after = try CheckedLwVM(primary: released, backup: released)

        let room = limit - (dataBegin + retained)
        XCTAssertEqual(after.virtualRoomBytes, room)
        XCTAssertEqual(try before.projectedVirtualRoomBytes(for: 2, retainedBytes: retained), room)
        // Physically free: chunks 400..952. iOS allows only the whole chunks of room.
        XCTAssertEqual(after.freeRuns, [Run(firstChunk: 400, chunkCount: 553)])
        XCTAssertEqual(after.usableRuns, [Run(firstChunk: 400, chunkCount: Int(room / chunk))])
        XCTAssertEqual(Int(room / chunk), 546)
        XCTAssertEqual(try before.projectedUsableRuns(for: 2, retainedBytes: retained), after.usableRuns)

        let space = OrchardFreeSpace(runs: after.usableRuns, disk: after)
        XCTAssertEqual(space.largestAddressableRunBytes, room / chunk * chunk)
        XCTAssertEqual(space.largestInstallableRunBytes, space.largestAddressableRunBytes)
        XCTAssertLessThanOrEqual(dataBegin + retained + space.largestInstallableRunBytes, limit)
    }
}
