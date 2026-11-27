// SPDX-License-Identifier: MIT
import Foundation
import XCTest
@testable import ResizeCore

final class WholeMediumTests: XCTestCase {
    private var whole: [String: Any] {
        ["Whole": true, "BSD Name": "disk0", "BSD Unit": 0, "Base": 0,
         "Size": UInt64(64_000_000_000), "Preferred Block Size": 4096]
    }

    private func inspect(_ whole: [String: Any]?, secondSize: UInt64? = nil) throws -> DeviceMediaInventory {
        var wholeReads = 0
        func plist(_ dict: [String: Any]) throws -> Data {
            try PropertyListSerialization.data(fromPropertyList: dict, format: .xml, options: 0)
        }
        return try DeviceMediaInventory.inspect(udid: "test") { tool, arguments in
            if tool == "resize-hfs-iomedia" {
                XCTAssertEqual(arguments, ["--udid", "test"])
                guard var whole else { throw DeviceMediaInventoryError.unavailable }
                wholeReads += 1
                if wholeReads == 2, let secondSize { whole["Size"] = secondSize }
                return try plist(whole)
            }
            XCTAssertEqual(tool, "idevicediagnostics")
            let name = try XCTUnwrap(arguments.last)
            guard name == "System" || name == "Data" else { throw DeviceMediaInventoryError.unavailable }
            let id = name == "System" ? 1 : 2
            let dict: [String: Any] = [
                "Whole": false, "Leaf": true, "BSD Name": "disk0s1s\(id)", "BSD Unit": 0,
                "UUID": "00000000-0000-4000-8000-00000000000\(id)", "Content": "Apple_HFS",
                "Content Hint": "48465300-0000-11AA-AA11-00306543ECAC", "Partition ID": id,
                "Base": 4096 * (id - 1), "Size": 4096, "Preferred Block Size": 4096,
            ]
            return try plist(["IORegistry": dict])
        }
    }

    func testJoinsMatchingWholeMediumAndPreservesContentHint() throws {
        let report = try inspect(whole)
        XCTAssertEqual(report.wholeMedium?.bytes, 64_000_000_000)
        XCTAssertEqual(report.wholeMedium?.bsdName, "disk0")
        XCTAssertEqual(report.media.last?.contentType, "Apple_HFS")
        XCTAssertEqual(report.media.last?.contentHint, "48465300-0000-11aa-aa11-00306543ecac")
    }

    func testUnrelatedNonWholeOrUnavailableCompanionLeavesNamedProviders() throws {
        for fields in [["BSD Name": "disk7"], ["Whole": false]] as [[String: Any]] {
            let report = try inspect(whole.merging(fields) { _, new in new })
            XCTAssertNil(report.wholeMedium)
            XCTAssertEqual(report.media.count, 2)
        }
        XCTAssertNil(try inspect(nil).wholeMedium)
    }

    func testInvalidOrChangingWholeGeometryRejectsInconsistentObservation() {
        let inconsistent: [[String: Any]] = [["BSD Unit": 7], ["Base": 4096], ["Size": 4096], ["Size": true],
                                              ["Preferred Block Size": 500], ["Size": UInt64(64_000_000_001)]]
        for changes in inconsistent {
            XCTAssertThrowsError(try inspect(whole.merging(changes) { _, new in new }))
        }
        XCTAssertThrowsError(try inspect(whole, secondSize: 63_999_995_904))
    }
}
