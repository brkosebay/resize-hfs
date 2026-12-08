// SPDX-License-Identifier: MIT
import Foundation

public enum ResizeFixtureError: String, Error, CustomStringConvertible {
    case dataPartition = "Expected exactly one Apple HFS partition named Data."
    case hfsMismatch = "The saved HFS headers disagree on volume identity or geometry."
    case hfsExceedsPartition = "The HFS filesystem extends past the Data partition."
    case baselineMismatch = "The earlier LwVM pair does not match the medium, retained Data mappings, or other existing partitions."
    case partialBaseline = "An earlier LwVM snapshot needs both lwvm-before-primary.bin and lwvm-before-backup.bin."
    case targetTooSmall = "The requested size rounds below the minimum header space."
    public var description: String { rawValue }
}

private struct FixtureInputError: Error, CustomStringConvertible {
    let description: String
    init(_ input: String, _ error: Error) { description = "\(input): \(error)" }
}

/// Sizes for one contiguous free target under the Orchard USB installer's rules.
public struct OrchardBootAndRoot: Encodable {
    public let createsBoot: Bool
    public let bootFirstChunk: Int
    public let bootBytes: UInt64
    public let rootFirstChunk: Int
    public let rootBytes: UInt64
}

/// Linux root partitions Orchard could replace in place after checking the
/// Linux kernel's partition number, start and length against the header.
public struct OrchardRootCandidate: Encodable {
    public let partitionNumber: Int
    public let physicalStartBytes: UInt64
    public let bytes: UInt64
    public let replacesContents = true
    public let requiresKernelGeometryConfirmation = true
}

public struct OrchardFreeSpace: Encodable {
    static let requiredRootBytes: UInt64 = 8 << 30
    public let minimumRootBytes = OrchardFreeSpace.requiredRootBytes
    public let existingRootCandidates: [OrchardRootCandidate]
    public let largestAddressableRunBytes: UInt64
    public let largestInstallableRunBytes: UInt64
    public let installableRun: CheckedLwVM.Run?
    public let rootUnavailableReason: String?
    public let bootAndRoot: OrchardBootAndRoot?
    public let bootAndRootUnavailableReason: String?

    init(runs: [CheckedLwVM.Run], disk: CheckedLwVM) {
        let chunkBytes = disk.chunkBytes
        let minimum = minimumRootBytes
        existingRootCandidates = disk.partitions.compactMap { partition in
            guard partition.typeUUID == "0fc63daf-8483-4772-8e79-3d69d8477de4", partition.attributes == 0,
                  partition.bytes >= minimum, partition.isPhysicallyContiguous,
                  let first = partition.physicalChunks.first else { return nil }
            return OrchardRootCandidate(partitionNumber: partition.number,
                physicalStartBytes: UInt64(first) * chunkBytes, bytes: partition.bytes)
        }.sorted { $0.physicalStartBytes < $1.physicalStartBytes }
        let largest = runs.first
        largestAddressableRunBytes = UInt64(largest?.chunkCount ?? 0) * chunkBytes
        guard let run = largest, largestAddressableRunBytes >= minimumRootBytes else {
            let reason = disk.emptyDescriptorSlots == 0
                ? "No empty descriptor is available for a Linux root."
                : "No contiguous free run inside the virtual room iOS allows meets the 8 GiB root minimum."
            installableRun = nil
            largestInstallableRunBytes = 0
            rootUnavailableReason = reason
            bootAndRoot = nil
            bootAndRootUnavailableReason = reason
            return
        }
        installableRun = run
        largestInstallableRunBytes = largestAddressableRunBytes
        rootUnavailableReason = nil

        // The installer's kernel view omits partitions with scattered chunks.
        if let boot = disk.partitions.first(where: {
            $0.typeUUID == "bc13c2ff-59e6-4262-a352-b275fd6f7172" &&
                $0.attributes == 0 && $0.isPhysicallyContiguous
        }) {
            bootAndRoot = OrchardBootAndRoot(createsBoot: false, bootFirstChunk: boot.physicalChunks[0],
                bootBytes: boot.bytes, rootFirstChunk: run.firstChunk, rootBytes: largestAddressableRunBytes)
            bootAndRootUnavailableReason = nil
            return
        }
        let bootChunks = ((UInt64(512) << 20) + chunkBytes - 1) / chunkBytes
        let bootBytes = bootChunks * chunkBytes
        if disk.emptyDescriptorSlots < 2 {
            bootAndRoot = nil
            bootAndRootUnavailableReason = "Creating XBOOTLDR and root requires two consecutive empty descriptors."
        } else if largestAddressableRunBytes < bootBytes + minimumRootBytes {
            bootAndRoot = nil
            bootAndRootUnavailableReason = "The run cannot fit chunk-aligned XBOOTLDR and an 8 GiB root."
        } else {
            bootAndRoot = OrchardBootAndRoot(createsBoot: true, bootFirstChunk: run.firstChunk,
                bootBytes: bootBytes, rootFirstChunk: run.firstChunk + Int(bootChunks),
                rootBytes: largestAddressableRunBytes - bootBytes)
            bootAndRootUnavailableReason = nil
        }
    }
}

public struct InspectedPartition: Encodable {
    public let number: Int
    public let name: String
    public let typeUUID: String
    public let begin: UInt64
    public let end: UInt64
    public let bytes: UInt64
    public let attributes: UInt64

    init(_ partition: CheckedLwVM.Partition) {
        number = partition.number
        name = partition.name
        typeUUID = partition.typeUUID
        begin = partition.begin
        end = partition.end
        bytes = partition.bytes
        attributes = partition.attributes
    }
}

public struct FixtureInspection: Encodable {
    public let scope = "saved_headers"
    public let layoutRevision: String
    public let mediaBytes: UInt64
    public let partitions: [InspectedPartition]
    public let emptyDescriptorSlots: Int
    public let format: String
    public let filesystemAllocationBlockBytes: UInt32
    public let filesystemBytes: UInt64
    public let providerEndAlternateChecked: Bool
    public let filesystemReportedFreeBytes: UInt64
    public let dataPartitionBytes: UInt64
    public let bytesInsideDataBeyondFilesystem: UInt64
    public let chunkBytes: UInt64
    public let physicallyFreeBytes: UInt64
    /// Where iOS lets an LwVM partition end (`CheckedLwVM.virtualEnd`).
    public let virtualEndBytes: UInt64
    /// Virtual bytes iOS allows for a new entry after the last partition. Free
    /// runs are reported only up to this, whatever is physically free.
    public let virtualRoomBytes: UInt64
    /// Physical bytes owned by Data in the optional baseline that are currently free.
    public let newlyReleasedBytes: UInt64?
    public let orchard: OrchardFreeSpace
    public let safeShrinkMinimumKnown = false
}

public struct FixturePlan: Encodable {
    public let observed: FixtureInspection
    public let requestedBytes: UInt64
    public let alignedFilesystemBytes: UInt64
    public let steps: [String]
    public let projectedDataPartitionBytes: UInt64?
    public let proposedChunkReleaseBytes: UInt64?
    public let projectedVirtualRoomBytes: UInt64?
    public let projectedOrchard: OrchardFreeSpace?
    public let applyAvailable = false
    public let limitation: String
}

public struct ResizeFixture {
    public let inspection: FixtureInspection
    private let disk: CheckedLwVM
    private let data: CheckedLwVM.Partition
    private let hfs: HFSHeader

    public init(directory: URL) throws {
        func read(_ name: String, _ limit: Int) throws -> SavedFileSnapshot {
            do {
                return try SavedFile.snapshotFixture(at: directory.appendingPathComponent(name).path, maximumBytes: limit)
            } catch { throw FixtureInputError(name, error) }
        }
        func parseHFS(_ snapshot: SavedFileSnapshot, _ name: String) throws -> HFSHeader {
            do { return try HFSHeaderParser.parse(snapshot.bytes) }
            catch { throw FixtureInputError(name, error) }
        }
        let primary = try read("lwvm-primary.bin", 4096)
        let backup = try read("lwvm-backup.bin", 4096)
        let hfsPrimary = try read("hfs-primary.bin", 512)
        let hfsAlternate = try read("hfs-alternate.bin", 512)
        let filenames = try FileManager.default.contentsOfDirectory(atPath: directory.path)
        var alternates = [("hfs-alternate.bin", hfsAlternate)]
        let providerEndAlternateChecked = filenames.contains("hfs-provider-alternate.bin")
        if providerEndAlternateChecked {
            alternates.append(("hfs-provider-alternate.bin", try read("hfs-provider-alternate.bin", 512)))
        }
        let snapshots = [primary, backup, hfsPrimary] + alternates.map { $0.1 }
        try SavedFile.requireDistinct(snapshots)
        let disk: CheckedLwVM
        do { disk = try CheckedLwVM(primary: primary.bytes, backup: backup.bytes) }
        catch { throw FixtureInputError("lwvm-primary.bin and lwvm-backup.bin", error) }
        let data = try Self.dataPartition(in: disk)
        let hfs = try parseHFS(hfsPrimary, "hfs-primary.bin")
        let volumeID = hfsPrimary.bytes[104..<112]
        for (name, sample) in alternates {
            let alt = try parseHFS(sample, name)
            guard volumeID.contains(where: { $0 != 0 }), volumeID == sample.bytes[104..<112],
                  hfs.format == alt.format, hfs.totalBlocks == alt.totalBlocks,
                  hfs.allocationBlockBytes == alt.allocationBlockBytes else { throw ResizeFixtureError.hfsMismatch }
        }
        guard hfs.declaredBytes >= 2560 else { throw HFSImageHeaderError.overlappingHeaders }
        guard hfs.declaredBytes <= data.bytes else { throw ResizeFixtureError.hfsExceedsPartition }

        let beforePrimary = "lwvm-before-primary.bin", beforeBackup = "lwvm-before-backup.bin"
        var newlyReleased: UInt64?
        if filenames.contains(beforePrimary) || filenames.contains(beforeBackup) {
            guard filenames.contains(beforePrimary), filenames.contains(beforeBackup) else {
                throw ResizeFixtureError.partialBaseline
            }
            let a = try read(beforePrimary, 4096), b = try read(beforeBackup, 4096)
            try SavedFile.requireDistinct(snapshots + [a, b])
            let before: CheckedLwVM
            do { before = try CheckedLwVM(primary: a.bytes, backup: b.bytes) }
            catch { throw FixtureInputError("\(beforePrimary) and \(beforeBackup)", error) }
            let priorData = try Self.dataPartition(in: before)
            guard before.mediaUUID == disk.mediaUUID, before.mediaBytes == disk.mediaBytes,
                  priorData.uuid == data.uuid, priorData.begin == data.begin,
                  priorData.number == data.number, priorData.attributes == data.attributes,
                  zip(priorData.physicalChunks, data.physicalChunks).allSatisfy({ $0.0 == $0.1 }),
                  before.partitions.filter({ $0.number != data.number }).allSatisfy(disk.partitions.contains)
            else { throw ResizeFixtureError.baselineMismatch }
            let previouslyOwned = Set(priorData.physicalChunks)
            let released = disk.freeRuns.reduce(0) { count, run in
                count + (run.firstChunk..<(run.firstChunk + run.chunkCount)).filter(previouslyOwned.contains).count
            }
            newlyReleased = UInt64(released) * disk.chunkBytes
        }
        // Both LwVM copies match; both HFS samples agree on identity and geometry.
        // Exclude changing HFS usage counters from this read-only layout identifier.
        let revision = Array(primary.bytes[0x2c..<0x30]) + hfsPrimary.bytes[0..<4]
            + hfsPrimary.bytes[40..<48] + volumeID
        inspection = FixtureInspection(layoutRevision: String(format: "%08x", GPTLikeHeaderDiagnostic.crc32(revision)),
            mediaBytes: disk.mediaBytes, partitions: disk.partitions.map(InspectedPartition.init),
            emptyDescriptorSlots: disk.emptyDescriptorSlots,
            format: hfs.format, filesystemAllocationBlockBytes: hfs.allocationBlockBytes,
            filesystemBytes: hfs.declaredBytes, providerEndAlternateChecked: providerEndAlternateChecked,
            filesystemReportedFreeBytes: hfs.reportedFreeBytes,
            dataPartitionBytes: data.bytes, bytesInsideDataBeyondFilesystem: data.bytes - hfs.declaredBytes,
            chunkBytes: disk.chunkBytes, physicallyFreeBytes: UInt64(disk.freeRuns.reduce(0) { $0 + $1.chunkCount }) * disk.chunkBytes,
            virtualEndBytes: disk.virtualEnd, virtualRoomBytes: disk.virtualRoomBytes,
            newlyReleasedBytes: newlyReleased, orchard: OrchardFreeSpace(runs: disk.usableRuns, disk: disk))
        self.disk = disk
        self.data = data
        self.hfs = hfs
    }

    private static func dataPartition(in disk: CheckedLwVM) throws -> CheckedLwVM.Partition {
        let named = disk.partitions.filter { $0.name == "Data" }
        guard named.count == 1, let data = named.first,
              data.typeUUID == "48465300-0000-11aa-aa11-00306543ecac" else { throw ResizeFixtureError.dataPartition }
        return data
    }

    public func plan(requestedBytes: UInt64) throws -> FixturePlan {
        let block = UInt64(hfs.allocationBlockBytes)
        let target = requestedBytes - requestedBytes % block
        guard target >= 2560 else { throw ResizeFixtureError.targetTooSmall }
        let used = hfs.declaredBytes - hfs.reportedFreeBytes
        let unavailable: String?
        if target / block > UInt64(UInt32.max) {
            unavailable = "HFS cannot represent that many allocation blocks."
        } else if target > data.bytes {
            let next = disk.partitions.filter { $0.begin >= data.end }.min { $0.begin < $1.begin }
            if let next, target > next.begin - data.begin {
                unavailable = "The requested Data range would overlap partition \(next.number) (\(next.name))."
            } else if data.begin + target > disk.virtualEnd {
                unavailable = "The requested Data range would end past byte \(disk.virtualEnd), the virtual limit iOS allows."
            } else {
                unavailable = "Growth beyond Data requires expanding and verifying the provider before growing HFS."
            }
        } else if target < used {
            unavailable = "The aligned target is below the allocated bytes reported by HFS."
        } else {
            unavailable = nil
        }
        if let reason = unavailable {
            return FixturePlan(observed: inspection, requestedBytes: requestedBytes, alignedFilesystemBytes: target,
                steps: [], projectedDataPartitionBytes: nil, proposedChunkReleaseBytes: nil,
                projectedVirtualRoomBytes: nil, projectedOrchard: nil,
                limitation: reason)
        }

        let growing = target > hfs.declaredBytes
        let keptChunks = growing ? UInt64(data.physicalChunks.count) : (target - 1) / disk.chunkBytes + 1
        let retained = min(data.bytes, keptChunks * disk.chunkBytes)
        var steps: [String] = []
        if target != hfs.declaredBytes {
            steps.append(target < hfs.declaredBytes ? "shrink_filesystem" : "grow_filesystem")
        }
        let release = UInt64(data.physicalChunks.count) - keptChunks
        if retained < data.bytes {
            steps += ["verify_filesystem", "release_data_tail", "verify_orchard_space"]
        } else if !steps.isEmpty {
            steps.append("verify_filesystem")
        }
        let runs = try disk.projectedUsableRuns(for: data.number, retainedBytes: retained)
        let room = try disk.projectedVirtualRoomBytes(for: data.number, retainedBytes: retained)
        let limitation: String
        if steps.isEmpty {
            limitation = "The filesystem already matches the aligned request and Data has no whole trailing chunks to release."
        } else if target < hfs.declaredBytes {
            limitation = "Geometry preview only. A safe HFS shrink minimum is unknown."
        } else {
            limitation = "Read-only fixture preview. A live operation requires fresh device and filesystem verification."
        }
        return FixturePlan(observed: inspection, requestedBytes: requestedBytes, alignedFilesystemBytes: target,
            steps: steps, projectedDataPartitionBytes: retained, proposedChunkReleaseBytes: release * disk.chunkBytes,
            projectedVirtualRoomBytes: room,
            projectedOrchard: OrchardFreeSpace(runs: runs, disk: disk), limitation: limitation)
    }
}
