// SPDX-License-Identifier: MIT
import Foundation
import XCTest
@testable import ResizeCore

final class PairedDeviceTests: XCTestCase {
    private let device = String(repeating: "a", count: 40)
    private let hostID = "beef0000-4242-4242-aaaa-000000000123"

    private func inspect(selected: String? = nil, attached: [String]? = nil,
                         hostRecord: String? = nil, overrides: [String: String] = [:], afc: Data? = nil) throws -> PairedDeviceInspection {
        let observed = ["ProductType": "iPad2,5", "HardwareModel": "P105AP", "ProductVersion": "9.3.5",
                        "BuildVersion": "13G36", "TotalDiskCapacity": "63417880576", "TotalDataCapacity": "42949672960",
                        "TotalSystemCapacity": "2716160000", "TotalDataAvailable": "0"].merging(overrides) { _, new in new }
        return try PairedDeviceInspection.inspect(udid: selected) { tool, arguments in
            if tool == "idevice_id" {
                XCTAssertEqual(arguments, ["-l"])
                return Data((attached ?? [self.device]).joined(separator: "\n").utf8)
            }
            if tool == "idevicepair" {
                XCTAssertEqual(arguments, ["-u", selected ?? self.device, "hostid"])
                return Data((hostRecord ?? self.hostID).utf8)
            }
            if tool == "idevicediagnostics" { throw DeviceMediaInventoryError.unavailable }
            if tool == "resize-hfs-iomedia" {
                XCTAssertEqual(arguments, ["--afc-storage", selected ?? self.device])
                guard let afc else { throw DeviceMediaInventoryError.unavailable }
                return afc
            }
            XCTAssertEqual(tool, "ideviceinfo")
            let key = try XCTUnwrap(arguments.last)
            var expected = ["-u", selected ?? self.device]
            if key.hasPrefix("Total") { expected += ["-q", "com.apple.disk_usage"] }
            XCTAssertEqual(arguments, expected + ["-k", key])
            return Data(try XCTUnwrap(observed[key]).utf8)
        }
    }

    func testReadDeviceReportedValuesAndWithholdUnobservedLayout() throws {
        let result = try inspect()
        XCTAssertEqual(result.productType, "iPad2,5")
        XCTAssertEqual(result.hardwareModel, "P105AP")
        XCTAssertEqual(result.productVersion, "9.3.5")
        XCTAssertEqual(result.buildVersion, "13G36")
        XCTAssertEqual(result.diskUsage.totalDataCapacityBytes, 40 << 30)
        XCTAssertEqual(result.diskUsage.totalDiskCapacityBytes, 63_417_880_576)
        XCTAssertEqual(result.diskUsage.totalDataAvailableBytes, 0)
        XCTAssertNil(result.mediaInventory)
        XCTAssertNotNil(result.mediaInventoryUnavailableReason)
        XCTAssertNil(result.afcMediaFilesystem)
        XCTAssertNotNil(result.afcMediaFilesystemUnavailableReason)
        XCTAssertNil(try PairedDevicePlan(observed: result, requestedBytes: 40 << 30).afcMediaTotalMatchesRequest)
        let json = String(decoding: try JSONEncoder().encode(result), as: UTF8.self)
        for privateOrUnobserved in [device, hostID, "newlyReleasedBytes", "layoutRevision", "dataPartitionBytes"] {
            XCTAssertFalse(json.contains(privateOrUnobserved))
        }
    }

    func testAFCReportsFilesystemCountersIndependentlyOfLayoutAndLockdown() throws {
        let fields: [String: Any] = ["FSTotalBytes": "42949672960", "FSFreeBytes": 0, "FSBlockSize": 4096]
        for format in [PropertyListSerialization.PropertyListFormat.xml, .binary] {
            let data = try PropertyListSerialization.data(fromPropertyList: fields, format: format, options: 0)
            let result = try inspect(overrides: ["TotalDataCapacity": "40000000000"], afc: data)
            let afc = try XCTUnwrap(result.afcMediaFilesystem)
            XCTAssertEqual(afc.source, "com.apple.afc")
            XCTAssertEqual(afc.path, "/var/mobile/Media")
            XCTAssertEqual(afc.totalBytes, 40 << 30)
            XCTAssertEqual(afc.freeBytes, 0)
            XCTAssertEqual(afc.blockBytes, 4096)
            XCTAssertNil(result.afcMediaFilesystemUnavailableReason)
            let plan = try PairedDevicePlan(observed: result, requestedBytes: 40 << 30)
            XCTAssertEqual(plan.afcMediaTotalMatchesRequest, true)
            XCTAssertEqual(plan.reportedDataCapacityMatchesRequest, false)
            XCTAssertEqual(plan.assessment, .incompleteLayout)
            XCTAssertNil(plan.dataProviderBytes)
            let other = try PairedDevicePlan(observed: result, requestedBytes: 4_000_000_000)
            XCTAssertEqual(other.afcMediaTotalMatchesRequest, false)
        }
    }

    func testMalformedAFCRepliesPreserveTheIndependentInspection() throws {
        let valid: [String: Any] = ["FSTotalBytes": UInt64(40) << 30, "FSFreeBytes": "1", "FSBlockSize": "4096"]
        var replies = [Data(), Data("<broken>".utf8)]
        for changes in [["FSTotalBytes": -1], ["FSTotalBytes": "18446744073709551616"],
                        ["FSFreeBytes": UInt64(41) << 30], ["FSFreeBytes": true],
                        ["FSFreeBytes": "+1"], ["FSBlockSize": 0], ["FSBlockSize": 4096.0]] as [[String: Any]] {
            let fields = valid.merging(changes) { _, new in new }
            replies.append(try PropertyListSerialization.data(fromPropertyList: fields, format: .xml, options: 0))
        }
        for reply in replies {
            let result = try inspect(afc: reply)
            XCTAssertNil(result.afcMediaFilesystem)
            XCTAssertNotNil(result.afcMediaFilesystemUnavailableReason)
            XCTAssertEqual(result.diskUsage.totalDataCapacityBytes, 40 << 30)
        }
    }

    func testDeviceMustBeAttachedAndUnambiguous() throws {
        let second = String(repeating: "b", count: 40)
        XCTAssertThrowsError(try inspect(attached: []))
        XCTAssertThrowsError(try inspect(attached: [device, second]))
        XCTAssertThrowsError(try inspect(selected: second, attached: [device])) {
            XCTAssertFalse(String(describing: $0).contains(second))
        }
        XCTAssertNoThrow(try inspect(selected: second, attached: [device, second]))
        XCTAssertThrowsError(try inspect(hostRecord: "(null)"))
    }

    func testUnavailableAndMalformedDeviceReplies() throws {
        XCTAssertNil(try inspect(overrides: ["TotalDataCapacity": ""]).diskUsage.totalDataCapacityBytes)
        for invalid in ["-1", "64 GB", "18446744073709551616"] {
            XCTAssertThrowsError(try inspect(overrides: ["TotalDiskCapacity": invalid]))
        }
        XCTAssertThrowsError(try inspect(overrides: ["ProductType": ""]))
        XCTAssertThrowsError(try inspect(overrides: ["BuildVersion": "bad\nreply"]))
    }
}
