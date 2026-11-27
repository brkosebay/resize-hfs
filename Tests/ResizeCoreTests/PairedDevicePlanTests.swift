// SPDX-License-Identifier: MIT
import Foundation
import XCTest
@testable import ResizeCore

final class PairedDevicePlanTests: XCTestCase {
    private let target: UInt64 = 40 << 30
    private let dataBase: UInt64 = 2_716_164_096
    private let hfsType = "48465300-0000-11aa-aa11-00306543ecac"
    private let linuxType = "0fc63daf-8483-4772-8e79-3d69d8477de4"

    private func observed(providerBytes: UInt64?, linux: Bool = false, build: String = "13G36",
                          hasHints: Bool = true, wholeBytes: UInt64? = nil,
                          systemHint: String? = nil) -> PairedDeviceInspection {
        var inventory: DeviceMediaInventory?
        if let providerBytes {
            var media = [DeviceMediaInventory.Media(name: "Data", bsdName: "disk0s1s2",
                         contentType: hasHints ? "Apple_HFS" : hfsType, contentHint: hasHints ? hfsType : nil,
                         baseBytes: dataBase, bytes: providerBytes, preferredBlockBytes: 4096, partitionNumber: 2)]
            if linux {
                media.append(.init(name: "Linux", bsdName: "disk0s1s3",
                             contentType: hasHints ? "ext4" : linuxType, contentHint: hasHints ? linuxType : nil,
                             baseBytes: dataBase + providerBytes, bytes: 17_752_043_520, preferredBlockBytes: 4096, partitionNumber: 3))
            }
            if let systemHint {
                media.append(.init(name: "System", bsdName: "disk0s1s1", contentType: "Apple_HFS",
                                   contentHint: systemHint, baseBytes: 4096, bytes: 2_716_160_000,
                                   preferredBlockBytes: 4096, partitionNumber: 1))
            }
            let whole = wholeBytes.map { DeviceMediaInventory.WholeMedium(bsdName: "disk0", bytes: $0, preferredBlockBytes: 4096) }
            inventory = .init(media: media, wholeMedium: whole)
        }
        return PairedDeviceInspection(productType: "iPad2,5", hardwareModel: "P105AP", productVersion: "9.3.5",
            buildVersion: build, diskUsage: .init(totalDiskCapacityBytes: nil, totalSystemCapacityBytes: nil,
            totalDataCapacityBytes: target, totalDataAvailableBytes: nil), mediaInventory: inventory,
            mediaInventoryUnavailableReason: nil, afcMediaFilesystem: nil, afcMediaFilesystemUnavailableReason: nil)
    }

    func testCurrentP105AlreadyHasDataAtTargetAndSeparateLinux() throws {
        let plan = try PairedDevicePlan(observed: observed(providerBytes: target, linux: true), requestedBytes: target)
        XCTAssertEqual(plan.assessment, .providerAtTarget)
        XCTAssertEqual(plan.dataProviderBytes, target)
        XCTAssertEqual(plan.reportedDataCapacityMatchesRequest, true)
        XCTAssertEqual(plan.observedLinuxProviders.map(\.bytes), [17_752_043_520])
        XCTAssertFalse(plan.applyAvailable)
        let json = String(decoding: try JSONEncoder().encode(plan), as: UTF8.self)
        for unavailable in ["alignedFilesystemBytes", "proposedChunkReleaseBytes", "newlyReleasedBytes", "largestInstallableRunBytes"] {
            XCTAssertFalse(json.contains(unavailable))
        }
    }

    func testSeparateProviderLimitsDataGrowthInPlace() throws {
        let plan = try PairedDevicePlan(observed: observed(providerBytes: target, linux: true), requestedBytes: target + 4096)
        XCTAssertEqual(plan.assessment, .growthBlockedByPartition)
        XCTAssertTrue(plan.limitation.contains("Linux"))
        let withoutLinux = try PairedDevicePlan(observed: observed(providerBytes: target), requestedBytes: target + 4096)
        XCTAssertEqual(withoutLinux.assessment, .providerExpansionRequired)
    }

    func testNewRootCeilingCountsOnlyTypedRetainedProviders() throws {
        let medium: UInt64 = 64_000_000_000
        let reports = [(Optional(hfsType), UInt64(582_123_520)), ("Apple_HFS", 3_298_283_520), (nil, 3_298_283_520)]
        for (hint, expected) in reports {
            let report = observed(providerBytes: target, linux: true, wholeBytes: medium, systemHint: hint)
            let plan = try PairedDevicePlan(observed: report, requestedBytes: target)
            let bound = try XCTUnwrap(plan.newRootCapacityBound)
            XCTAssertEqual(bound.upperBoundBytes, expected)
            XCTAssertEqual(bound.countedProviders, hint == hfsType ? ["Data", "Linux", "System"] : ["Data", "Linux"])
            XCTAssertEqual(bound.minimumRootBytes, 8 << 30)
            XCTAssertTrue(bound.belowMinimumRoot)
            XCTAssertEqual(plan.assessment, .providerAtTarget)
        }
        let threshold = target + 17_752_043_520 + (8 << 30)
        let report = observed(providerBytes: target, linux: true, wholeBytes: threshold)
        let bound = try XCTUnwrap(PairedDevicePlan(observed: report, requestedBytes: target / 2).newRootCapacityBound)
        XCTAssertEqual(bound.upperBoundBytes, 8 << 30)
        XCTAssertFalse(bound.belowMinimumRoot)
    }

    func testNewRootCeilingRequiresCompatibleProviderEvidence() throws {
        let reports = [observed(providerBytes: target, linux: true),
                       observed(providerBytes: target, wholeBytes: 64_000_000_000),
                       observed(providerBytes: target, linux: true, build: "unknown", wholeBytes: 64_000_000_000),
                       observed(providerBytes: target, linux: true, hasHints: false, wholeBytes: 64_000_000_000),
                       observed(providerBytes: target, linux: true, wholeBytes: target)]
        for report in reports {
            XCTAssertNil(try PairedDevicePlan(observed: report, requestedBytes: target).newRootCapacityBound)
        }
    }

    func testDriverContentAloneCannotIdentifyPartitionTypes() throws {
        let report = observed(providerBytes: target, linux: true, hasHints: false)
        let plan = try PairedDevicePlan(observed: report, requestedBytes: target)
        XCTAssertEqual(plan.assessment, .incompleteLayout)
        XCTAssertNil(plan.dataProviderBytes)
        XCTAssertTrue(plan.observedLinuxProviders.isEmpty)
    }

    func testLargerProviderAndInsufficientInputStayUnverified() throws {
        let split = try PairedDevicePlan(observed: observed(providerBytes: 60_701_716_480), requestedBytes: target)
        XCTAssertEqual(split.assessment, .targetInsideProvider)
        XCTAssertEqual(split.reportedDataCapacityMatchesRequest, true)
        let missing = try PairedDevicePlan(observed: observed(providerBytes: nil), requestedBytes: target)
        XCTAssertEqual(missing.assessment, .incompleteLayout)
        XCTAssertNil(missing.dataProviderBytes)
        let unsupported = try PairedDevicePlan(observed: observed(providerBytes: target, build: "unknown"), requestedBytes: target)
        XCTAssertEqual(unsupported.assessment, .unsupportedDevice)
        XCTAssertThrowsError(try PairedDevicePlan(observed: observed(providerBytes: target), requestedBytes: 1))
    }
}
