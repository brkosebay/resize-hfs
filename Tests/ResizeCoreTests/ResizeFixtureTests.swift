// SPDX-License-Identifier: MIT
import Foundation
import XCTest
@testable import ResizeCore

final class ResizeFixtureTests: XCTestCase {
    private let gib: UInt64 = 1 << 30

    private func bundle(_ name: String) -> URL {
        URL(fileURLWithPath: #filePath).deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("Fixtures").appendingPathComponent(name)
    }

    private func temporaryCopy(_ name: String = "p105-40gib") throws -> URL {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.copyItem(at: bundle(name), to: directory)
        addTeardownBlock { try FileManager.default.removeItem(at: directory) }
        return directory
    }

    func testMeasuredMismatchAndSimulatedRelease() throws {
        let measured = try ResizeFixture(directory: bundle("p105-40gib"))
        XCTAssertEqual(measured.inspection.bytesInsideDataBeyondFilesystem, 17_752_043_520)
        XCTAssertEqual(measured.inspection.newlyReleasedBytes, 0)
        XCTAssertEqual(measured.inspection.orchard.largestInstallableRunBytes, 0)
        XCTAssertNotNil(measured.inspection.orchard.rootUnavailableReason)
        let plan = try measured.plan(requestedBytes: 40 * gib)
        XCTAssertEqual(plan.steps, ["verify_filesystem", "release_data_tail", "verify_orchard_space"])
        XCTAssertFalse(plan.applyAvailable)
        let released = try ResizeFixture(directory: bundle("p105-released"))
        XCTAssertEqual(plan.proposedChunkReleaseBytes, 17_783_848_960)
        XCTAssertEqual(plan.proposedChunkReleaseBytes, released.inspection.newlyReleasedBytes)
        XCTAssertEqual(plan.projectedDataPartitionBytes, released.inspection.dataPartitionBytes)
        XCTAssertNotEqual(released.inspection.layoutRevision, measured.inspection.layoutRevision)
        let bootAndRoot = try XCTUnwrap(released.inspection.orchard.bootAndRoot)
        XCTAssertEqual(bootAndRoot.createsBoot, true)
        XCTAssertEqual(bootAndRoot.bootFirstChunk, 682)
        XCTAssertEqual(bootAndRoot.bootBytes, 512 << 20)
        XCTAssertEqual(bootAndRoot.rootFirstChunk, 690)
        // 264 chunks of virtual room before iOS's limit, less the 8-chunk XBOOTLDR.
        XCTAssertEqual(bootAndRoot.rootBytes, 256 * (64 << 20))
        XCTAssertEqual(released.inspection.virtualRoomBytes, 17_752_064_000)
        XCTAssertEqual(plan.projectedVirtualRoomBytes, released.inspection.virtualRoomBytes)
        XCTAssertEqual(measured.inspection.virtualRoomBytes, 0x5000)
        XCTAssertEqual(plan.projectedOrchard?.bootAndRoot?.rootBytes, bootAndRoot.rootBytes)
        let unchanged = try released.plan(requestedBytes: 40 * gib + 1)
        XCTAssertEqual(unchanged.alignedFilesystemBytes, 40 * gib)
        XCTAssertEqual(unchanged.proposedChunkReleaseBytes, 0)
        XCTAssertTrue(unchanged.steps.isEmpty)
    }

    func testGrowthWithinProviderPreservesItsCapacity() throws {
        let measured = try ResizeFixture(directory: bundle("p105-40gib"))
        let plan = try measured.plan(requestedBytes: 41 * gib)
        XCTAssertEqual(plan.steps, ["grow_filesystem", "verify_filesystem"])
        XCTAssertEqual(plan.proposedChunkReleaseBytes, 0)
        XCTAssertEqual(plan.projectedDataPartitionBytes, measured.inspection.dataPartitionBytes)
        let released = try ResizeFixture(directory: bundle("p105-released"))
        let growBack = try released.plan(requestedBytes: 41 * gib)
        XCTAssertTrue(growBack.steps.isEmpty)
        XCTAssertNil(growBack.projectedDataPartitionBytes)
        XCTAssertTrue(growBack.limitation.contains("provider before growing HFS"))
        XCTAssertNil(try measured.plan(requestedBytes: UInt64.max).projectedOrchard)
    }

    func testNoOpWithPaddingInFinalRetainedChunk() throws {
        let directory = try temporaryCopy("p105-released")
        for file in ["hfs-primary.bin", "hfs-alternate.bin"] {
            let url = directory.appendingPathComponent(file)
            var bytes = try Data(contentsOf: url)
            let blocks = UInt32((40 * gib) / 4096) - 1
            for i in 0..<4 { bytes[47 - i] = UInt8(truncatingIfNeeded: blocks >> (i * 8)) }
            try bytes.write(to: url)
        }
        let plan = try ResizeFixture(directory: directory).plan(requestedBytes: 40 * gib - 4096)
        XCTAssertEqual(plan.observed.bytesInsideDataBeyondFilesystem, 4096)
        XCTAssertEqual(plan.proposedChunkReleaseBytes, 0)
        XCTAssertTrue(plan.steps.isEmpty)
        XCTAssertTrue(plan.limitation.contains("no whole trailing chunks"))
    }

    func testExistingLinuxPartitionLimitsGrowthAndOwnsTheFormerTail() throws {
        let fixture = try ResizeFixture(directory: bundle("p105-allocated"))
        XCTAssertEqual(fixture.inspection.newlyReleasedBytes, 0)
        XCTAssertEqual(fixture.inspection.orchard.largestInstallableRunBytes, 0)
        let plan = try fixture.plan(requestedBytes: 41 * gib)
        XCTAssertNil(plan.projectedOrchard)
        XCTAssertTrue(plan.limitation.contains("overlap partition 3 (Linux)"))
    }

    func testNewShrinkShowsGeometryWithoutAuthorizingRelocation() throws {
        let measured = try ResizeFixture(directory: bundle("p105-40gib"))
        // One allocation block below a chunk boundary retains the full chunk.
        let plan = try measured.plan(requestedBytes: 39 * gib - 4096)
        XCTAssertEqual(plan.alignedFilesystemBytes, 39 * gib - 4096)
        XCTAssertEqual(plan.projectedDataPartitionBytes, 39 * gib)
        XCTAssertEqual(plan.steps.first, "shrink_filesystem")
        XCTAssertFalse(plan.applyAvailable)
        XCTAssertTrue(plan.limitation.contains("minimum is unknown"))
        XCTAssertNil(try measured.plan(requestedBytes: gib).proposedChunkReleaseBytes)
        XCTAssertThrowsError(try measured.plan(requestedBytes: 511))
    }

    func testFreeCounterCanChangeWithoutChangingLayoutRevision() throws {
        let directory = try temporaryCopy()
        let original = try ResizeFixture(directory: directory).inspection
        let primary = directory.appendingPathComponent("hfs-primary.bin")
        var bytes = try Data(contentsOf: primary)
        bytes[51] += 1
        try bytes.write(to: primary)
        let observed = try ResizeFixture(directory: directory).inspection
        XCTAssertEqual(observed.layoutRevision, original.layoutRevision)
        XCTAssertEqual(observed.filesystemReportedFreeBytes, original.filesystemReportedFreeBytes + 4096)
        bytes[111] ^= 1
        try bytes.write(to: primary)
        XCTAssertThrowsError(try ResizeFixture(directory: directory))
    }

    func testMissingBaselineIsUnknownAndHalfBaselineIsAnError() throws {
        let directory = try temporaryCopy()
        try FileManager.default.removeItem(at: directory.appendingPathComponent("lwvm-before-primary.bin"))
        XCTAssertThrowsError(try ResizeFixture(directory: directory))
        try FileManager.default.removeItem(at: directory.appendingPathComponent("lwvm-before-backup.bin"))
        XCTAssertNil(try ResizeFixture(directory: directory).inspection.newlyReleasedBytes)
        try FileManager.default.removeItem(at: directory.appendingPathComponent("lwvm-backup.bin"))
        XCTAssertThrowsError(try ResizeFixture(directory: directory)) {
            XCTAssertTrue(String(describing: $0).contains("lwvm-backup.bin"))
        }
    }

    func testBaselineWithReassignedRetainedLogicalChunksIsRejected() throws {
        let directory = try temporaryCopy()
        let primary = directory.appendingPathComponent("lwvm-before-primary.bin")
        var bytes = try Data(contentsOf: primary)
        bytes.swapAt(0x800 + 2 * 42, 0x800 + 2 * 43)
        bytes[0x2c..<0x30] = Data(repeating: 0, count: 4)
        let crc = GPTLikeHeaderDiagnostic.crc32(Array(bytes))
        for i in 0..<4 { bytes[0x2c + i] = UInt8(truncatingIfNeeded: crc >> (i * 8)) }
        try bytes.write(to: primary)
        try bytes.write(to: directory.appendingPathComponent("lwvm-before-backup.bin"))
        XCTAssertThrowsError(try ResizeFixture(directory: directory)) {
            XCTAssertEqual($0 as? ResizeFixtureError, .baselineMismatch)
        }
    }
}
