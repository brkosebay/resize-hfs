// SPDX-License-Identifier: MIT
import Foundation
import ResizeCore

private let usage = """
Usage:
  resize-hfs inspect --fixture DIR [--json]
  resize-hfs inspect --device [--udid ID] [--json]
  resize-hfs plan --fixture DIR --data-size SIZE [--json]
  resize-hfs plan --device [--udid ID] --data-size SIZE [--json]

DIR contains saved HFS and LwVM header copies. SIZE is the desired Data
filesystem size in whole bytes (B), KiB, MiB or GiB, for example 40GiB.
Both commands are read-only.
--device queries a previously paired USB device through libimobiledevice.
"""

private struct ArgumentError: Error, CustomStringConvertible {
    let description: String
    init(_ message: String) { description = message }
}

private func parseSize(_ input: String) throws -> UInt64 {
    let digits = input.prefix { $0 >= "0" && $0 <= "9" }
    let units: [String: UInt64] = ["": 1, "B": 1, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30]
    guard let value = UInt64(digits), value > 0,
          let multiplier = units[String(input.dropFirst(digits.count))],
          value <= UInt64.max / multiplier else {
        throw ArgumentError("Invalid Data size '\(input)'. Use a positive whole byte count or a size such as 40GiB.")
    }
    return value * multiplier
}

private enum Command: String { case inspect, plan }

private struct Options {
    enum Source { case fixture(URL), device(String?) }
    let source: Source
    let requestedBytes: UInt64?
    let json: Bool

    init(_ arguments: [String]) throws {
        guard let name = arguments.first, let command = Command(rawValue: name) else {
            throw ArgumentError("Expected inspect or plan.")
        }
        var fixture: String?
        var device = false
        var udid: String?
        var size: UInt64?
        var json = false
        var args = arguments.dropFirst().makeIterator()
        while let option = args.next() {
            switch option {
            case "--fixture" where fixture == nil:
                guard let path = args.next(), !path.isEmpty, !path.hasPrefix("--") else {
                    throw ArgumentError("--fixture requires a directory.")
                }
                fixture = path
            case "--device" where !device:
                device = true
            case "--udid" where udid == nil:
                guard let id = args.next(), !id.isEmpty, !id.hasPrefix("--") else {
                    throw ArgumentError("--udid requires the USB device identifier from idevice_id -l.")
                }
                udid = id
            case "--data-size" where command == .plan && size == nil:
                guard let value = args.next() else { throw ArgumentError("--data-size requires a size.") }
                size = try parseSize(value)
            case "--json" where !json:
                json = true
            default:
                throw ArgumentError("Unexpected or repeated argument '\(option)' for \(command.rawValue).")
            }
        }
        guard command != .plan || size != nil else { throw ArgumentError("plan requires --data-size SIZE.") }
        if device && fixture == nil {
            source = .device(udid)
        } else if let fixture, !device && udid == nil {
            source = .fixture(URL(fileURLWithPath: fixture, isDirectory: true))
        } else {
            throw ArgumentError("Choose --fixture DIR or --device [--udid ID].")
        }
        requestedBytes = size
        self.json = json
    }
}

private func printJSON<T: Encodable>(_ report: T) throws {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    let data = try encoder.encode(report)
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data("\n".utf8))
}

private func showFreeSpace(_ space: OrchardFreeSpace) {
    print("  Largest addressable free run: \(space.largestAddressableRunBytes) B")
    print("  Largest free run eligible for Orchard root: \(space.largestInstallableRunBytes) B")
    if let run = space.installableRun {
        print("  Physical run: \(run.chunkCount) chunks starting at chunk \(run.firstChunk)")
    }
    if let split = space.bootAndRoot {
        let boot = split.createsBoot ? "create" : "reuse"
        print("  Boot and root preview for this free run: \(boot) XBOOTLDR at chunk \(split.bootFirstChunk) (\(split.bootBytes) B), " +
              "create root at chunk \(split.rootFirstChunk) (\(split.rootBytes) B)")
    } else if let reason = space.bootAndRootUnavailableReason {
        print("  Boot and root preview unavailable for free space. \(reason)")
    }
}

private func show(_ report: FixtureInspection) {
    print("Observed layout \(report.layoutRevision) (saved headers)")
    print("  LwVM medium: \(report.mediaBytes) B")
    for partition in report.partitions {
        print("    Partition \(partition.number) \(partition.name.debugDescription): \(partition.bytes) B starting at virtual byte \(partition.begin)")
    }
    print("  Data filesystem (\(report.format)): \(report.filesystemBytes) B")
    print("  HFS allocation block: \(report.filesystemAllocationBlockBytes) B")
    print("  Filesystem-reported free space: \(report.filesystemReportedFreeBytes) B")
    print("  Data LwVM partition: \(report.dataPartitionBytes) B")
    print("  Inside Data beyond the filesystem: \(report.bytesInsideDataBeyondFilesystem) B")
    print("  LwVM chunk size: \(report.chunkBytes) B")
    print("  Physically free whole chunks: \(report.physicallyFreeBytes) B")
    print("  Virtual room iOS allows for a new entry: \(report.virtualRoomBytes) B (partitions end by byte \(report.virtualEndBytes))")
    let release = report.newlyReleasedBytes.map { "\($0) B" } ?? "unknown (no earlier header pair)"
    print("  Newly released from Data since baseline: \(release)")
    showFreeSpace(report.orchard)
    for root in report.orchard.existingRootCandidates {
        print("  Existing Linux root candidate in partition \(root.partitionNumber) " +
              "(\(root.bytes) B starting at physical byte \(root.physicalStartBytes))")
    }
    if !report.orchard.existingRootCandidates.isEmpty {
        print("  Choosing an existing root replaces its contents in place. Before installation, " +
              "Orchard must confirm the partition number, physical start and length with the Linux kernel.")
    }
}

private func show(_ plan: FixturePlan) {
    show(plan.observed)
    print("\nRead-only plan")
    print("  Requested Data filesystem: \(plan.requestedBytes) B")
    print("  Block-aligned Data filesystem: \(plan.alignedFilesystemBytes) B")
    if let retained = plan.projectedDataPartitionBytes, let release = plan.proposedChunkReleaseBytes {
        print("  Proposed Data partition: \(retained) B")
        print("  Data partition size reduction: \(plan.observed.dataPartitionBytes - retained) B")
        print("  Whole chunks proposed for release: \(release) B")
    }
    if !plan.steps.isEmpty {
        print("  Review sequence: " + plan.steps.map { $0.replacingOccurrences(of: "_", with: " ") }.joined(separator: " → "))
    }
    print("  Apply unavailable. \(plan.limitation)")
    if let orchard = plan.projectedOrchard, let retained = plan.projectedDataPartitionBytes,
       retained != plan.observed.dataPartitionBytes {
        print("\nProjected Orchard space")
        if let room = plan.projectedVirtualRoomBytes {
            print("  Virtual room iOS allows for a new entry: \(room) B")
        }
        showFreeSpace(orchard)
    }
}

private func show(_ report: PairedDeviceInspection) {
    print("USB device \(report.productType) (\(report.hardwareModel)), iOS \(report.productVersion) build \(report.buildVersion)")
    func reported(_ label: String, _ size: UInt64?) {
        let amount = size.map { "\($0) B" } ?? "unavailable"
        print("  \(label): \(amount)")
    }
    print("iOS disk usage")
    reported("Reported disk capacity", report.diskUsage.totalDiskCapacityBytes)
    reported("Reported System capacity", report.diskUsage.totalSystemCapacityBytes)
    reported("Reported Data capacity", report.diskUsage.totalDataCapacityBytes)
    reported("Reported Data available", report.diskUsage.totalDataAvailableBytes)
    if let fs = report.afcMediaFilesystem {
        print("Filesystem containing \(fs.path) (\(fs.source))")
        reported("Filesystem capacity", fs.totalBytes)
        reported("Filesystem free", fs.freeBytes)
        reported("Filesystem block size", fs.blockBytes)
    } else if let reason = report.afcMediaFilesystemUnavailableReason {
        print("Media filesystem statistics unavailable. \(reason)")
    }
    if let media = report.mediaInventory {
        for line in media.summaryLines { print(line) }
    } else if let reason = report.mediaInventoryUnavailableReason {
        print("Media inventory unavailable. \(reason)")
    }
    print("Orchard space unknown. \(report.orchardSpaceUnavailableReason)")
}

private func run(_ arguments: [String]) throws {
    if arguments == ["--help"] ||
       (arguments.count == 2 && Command(rawValue: arguments[0]) != nil && arguments[1] == "--help") {
        print(usage)
        return
    }
    let options = try Options(arguments)
    switch options.source {
    case .device(let udid):
        let report = try PairedDeviceInspection.inspect(udid: udid)
        if let target = options.requestedBytes {
            let plan = try PairedDevicePlan(observed: report, requestedBytes: target)
            if options.json { try printJSON(plan) } else { show(plan) }
        } else {
            if options.json { try printJSON(report) } else { show(report) }
        }
    case .fixture(let directory):
        let fixture = try ResizeFixture(directory: directory)
        if let target = options.requestedBytes {
            let plan = try fixture.plan(requestedBytes: target)
            if options.json { try printJSON(plan) } else { show(plan) }
        } else {
            if options.json { try printJSON(fixture.inspection) } else { show(fixture.inspection) }
        }
    }
}

private func show(_ plan: PairedDevicePlan) {
    show(plan.observed)
    print("\nRead-only device plan")
    print("  Requested Data filesystem: \(plan.requestedBytes) B")
    print("  Aligned target unknown. \(plan.alignmentUnavailableReason)")
    if plan.reportedDataCapacityMatchesRequest == true {
        print("  The iOS disk usage report gives the requested Data capacity.")
    }
    if let provider = plan.dataProviderBytes { print("  Data provider with Apple HFS Content Hint: \(provider) B") }
    for linux in plan.observedLinuxProviders {
        print("  Linux partition candidate from Content Hint: \(linux.bytes) B (\(linux.bsdName)). Orchard replacement eligibility requires a checked ownership map and attributes.")
    }
    if let bound = plan.newRootCapacityBound {
        let names = bound.countedProviders.joined(separator: ", ")
        print("  Keeping \(names) at their current sizes leaves at most \(bound.upperBoundBytes) B for a new root.")
        if bound.belowMinimumRoot {
            print("  Orchard requires at least \(bound.minimumRootBytes) B for a new root.")
        }
        print("  \(bound.condition)")
    }
    print("  Apply unavailable. \(plan.limitation)")
}

do {
    try run(Array(CommandLine.arguments.dropFirst()))
} catch let error as ArgumentError {
    fputs("resize-hfs: \(error)\n\(usage)\n", stderr)
    exit(2)
} catch {
    fputs("resize-hfs: \(error)\n", stderr)
    exit(1)
}
