// SPDX-License-Identifier: MIT
import Foundation

/// A live review compares the requested filesystem size with the provider
/// published by iOS. Only a checked header pair supplies LwVM chunk ownership.
public struct PairedDevicePlan: Encodable {
    public enum Assessment: String, Encodable {
        case unsupportedDevice = "unsupported_device"
        case incompleteLayout = "incomplete_layout"
        case providerAtTarget = "provider_at_target"
        case targetInsideProvider = "target_inside_provider"
        case growthBlockedByPartition = "growth_blocked_by_partition"
        case providerExpansionRequired = "provider_expansion_required"
    }

    /// A new descriptor must fit alongside all retained, disjoint virtual
    /// ranges in a valid LwVM layout, all ending by `CheckedLwVM.virtualEnd`.
    /// Unknown entries can only reduce the room.
    public struct NewRootCapacityBound: Encodable {
        public let upperBoundBytes: UInt64
        public let countedProviders: [String]
        public let minimumRootBytes = OrchardFreeSpace.requiredRootBytes
        public let belowMinimumRoot: Bool
        public let condition = "This ceiling assumes a valid LwVM header pair matching the observed medium and provider sizes, with the counted partitions retained at their current sizes. The physical chunk map and free runs require both headers."

        fileprivate init?(wholeBytes: UInt64, providers: [DeviceMediaInventory.Media]) {
            guard Set(providers.map(\.partitionNumber)).count == providers.count,
                  Set(providers.map(\.bsdName)).count == providers.count else { return nil }
            // Partitions end by the virtual limit iOS allows, not the medium's end.
            guard let chunk = CheckedLwVM.chunkBytes(mediaBytes: wholeBytes) else { return nil }
            var remaining = CheckedLwVM.virtualEnd(mediaBytes: wholeBytes, chunkBytes: chunk)
            for provider in providers {
                guard provider.bytes <= remaining else { return nil }
                remaining -= provider.bytes
            }
            upperBoundBytes = remaining
            countedProviders = providers.map(\.name)
            belowMinimumRoot = remaining < minimumRootBytes
        }
    }

    public let observed: PairedDeviceInspection
    public let requestedBytes: UInt64
    public let assessment: Assessment
    public let dataProviderBytes: UInt64?
    public let observedLinuxProviders: [DeviceMediaInventory.Media]
    public let reportedDataCapacityMatchesRequest: Bool?
    public let afcMediaTotalMatchesRequest: Bool?
    public let newRootCapacityBound: NewRootCapacityBound?
    public let applyAvailable = false
    public let alignmentUnavailableReason = "HFS allocation block size requires verified filesystem headers."
    public let limitation: String

    public init(observed: PairedDeviceInspection, requestedBytes: UInt64) throws {
        guard requestedBytes >= 2560 else { throw ResizeFixtureError.targetTooSmall }
        self.observed = observed
        self.requestedBytes = requestedBytes
        self.reportedDataCapacityMatchesRequest = observed.diskUsage.totalDataCapacityBytes.map { $0 == requestedBytes }
        self.afcMediaTotalMatchesRequest = observed.afcMediaFilesystem.map { $0.totalBytes == requestedBytes }

        let media = observed.mediaInventory?.media ?? []
        let namedData = media.filter { $0.name == "Data" }
        observedLinuxProviders = media.filter { $0.contentHint == "0fc63daf-8483-4772-8e79-3d69d8477de4" }
        let data = namedData.count == 1 && namedData.first?.contentHint == "48465300-0000-11aa-aa11-00306543ecac"
            ? namedData.first : nil
        dataProviderBytes = data?.bytes
        guard observed.productType == "iPad2,5", observed.hardwareModel.uppercased() == "P105AP",
              observed.productVersion == "9.3.5", observed.buildVersion == "13G36" else {
            newRootCapacityBound = nil
            assessment = .unsupportedDevice
            limitation = "This live resize review supports iPad2,5/P105AP running iOS 9.3.5 build 13G36."
            return
        }
        guard let data else {
            newRootCapacityBound = nil
            assessment = .incompleteLayout
            limitation = "Identifying Data requires a unique named Data entry with the Apple HFS Content Hint."
            return
        }
        if let whole = observed.mediaInventory?.wholeMedium,
           let linux = observedLinuxProviders.first(where: { $0.name == "Linux" }) {
            var counted = [data, linux]
            if let system = media.first(where: { $0.name == "System" && $0.contentHint == data.contentHint }) {
                counted.append(system)
            }
            newRootCapacityBound = NewRootCapacityBound(wholeBytes: whole.bytes, providers: counted)
        } else {
            newRootCapacityBound = nil
        }
        if requestedBytes == data.bytes {
            assessment = .providerAtTarget
            limitation = "The Data provider already has the requested size. Verify the mounted HFS geometry and both physical LwVM headers to review the Orchard handoff."
        } else if requestedBytes < data.bytes {
            assessment = .targetInsideProvider
            if observed.diskUsage.totalDataCapacityBytes == requestedBytes {
                limitation = "iOS reports the requested Data capacity inside a larger provider. Verify the HFS headers and filesystem health, then review the logical tail in both LwVM headers."
            } else {
                limitation = "Verify the mounted HFS size and filesystem headers before choosing a filesystem resize or partition release."
            }
        } else if let following = media.filter({ $0.baseBytes > data.baseBytes }).min(by: { $0.baseBytes < $1.baseBytes }),
                  requestedBytes > following.baseBytes - data.baseBytes {
            assessment = .growthBlockedByPartition
            limitation = "At its current start, a Data provider of exactly \(requestedBytes) B would overlap the \(following.name) provider (\(following.bsdName))."
        } else {
            assessment = .providerExpansionRequired
            limitation = "The exact request extends beyond Data. Verify HFS alignment and the LwVM map before reviewing provider expansion. A larger provider must be verified before growing HFS beyond its current capacity."
        }
    }
}
