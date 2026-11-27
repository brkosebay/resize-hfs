// SPDX-License-Identifier: MIT
import CoreFoundation
import Foundation

public enum DeviceMediaInventoryError: Error { case unavailable, invalid }

/// Foundation also represents plist booleans and floating-point values as NSNumbers.
func plistUnsignedInteger(_ raw: Any?) -> UInt64? {
    guard let n = raw as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID(),
          ["i","I","s","S","l","L","q","Q","c","C"].contains(String(cString: n.objCType))
    else { return nil }
    return UInt64(n.stringValue)
}

/// Named logical providers returned by iOS diagnostics. This is a partial
/// inventory. Their virtual byte ranges do not describe physical LwVM runs.
public struct DeviceMediaInventory: Encodable {
    public struct Media: Encodable, Equatable {
        public let name: String
        public let bsdName: String
        public let contentType: String
        /// Original registry content hint. A filesystem driver may replace Content.
        public let contentHint: String?
        public let baseBytes: UInt64
        public let bytes: UInt64
        public let preferredBlockBytes: UInt64
        public let partitionNumber: UInt64
    }
    public struct WholeMedium: Encodable, Equatable {
        public let bsdName: String
        public let bytes: UInt64
        public let preferredBlockBytes: UInt64
    }
    public let media: [Media]
    public let wholeMedium: WholeMedium?

    init(media: [Media], wholeMedium: WholeMedium? = nil) {
        self.media = media
        self.wholeMedium = wholeMedium
    }

    public var summaryLines: [String] {
        var lines = media.map { part -> String in
            var line = "  \(part.name) provider (\(part.bsdName)): \(part.bytes) B"
            if let hint = part.contentHint, hint != part.contentType {
                line += " (original Content Hint \(hint), current Content \(part.contentType))"
            }
            return line
        }
        if let wholeMedium {
            lines.insert("  Whole medium (\(wholeMedium.bsdName)): \(wholeMedium.bytes) B", at: 0)
        } else {
            lines.insert("  Whole-medium capacity unavailable from the registry.", at: 0)
        }
        return lines
    }

    private struct Entry: Equatable {
        let identity: UUID
        let bsdUnit: UInt64
        let parent: String
        let media: Media
    }

    static func inspect(udid: String, run: (String, [String]) throws -> Data) throws -> Self {
        // On 13G36 the relay gives an empty IOService plane, but resolves
        // individual registry entry names. BSD minor numbers change on reboot.
        func sample(_ name: String) throws -> Entry {
            let data: Data
            do { data = try run("idevicediagnostics", ["-u", udid, "ioregentry", name]) }
            catch { throw DeviceMediaInventoryError.unavailable }
            guard !data.isEmpty else { throw DeviceMediaInventoryError.unavailable }
            return try entry(named: name, data: data)
        }
        var entries = try [sample("System"), sample("Data")]
        for name in ["Linux", "Boot"] {
            do { entries.append(try sample(name)) }
            catch DeviceMediaInventoryError.unavailable { continue }
        }
        var previousEnd: UInt64 = 0
        for entry in entries.sorted(by: { $0.media.baseBytes < $1.media.baseBytes }) {
            guard entry.parent == entries[0].parent, entry.bsdUnit == entries[0].bsdUnit,
                  entry.media.baseBytes >= previousEnd else { throw DeviceMediaInventoryError.invalid }
            previousEnd = entry.media.baseBytes + entry.media.bytes
        }
        guard Set(entries.map(\.identity)).count == entries.count,
              Set(entries.map { $0.media.bsdName }).count == entries.count,
              Set(entries.map { $0.media.partitionNumber }).count == entries.count
        else { throw DeviceMediaInventoryError.invalid }
        func sampleWhole() throws -> WholeMedium? {
            guard let data = try? run("resize-hfs-iomedia", ["--udid", udid]), !data.isEmpty else { return nil }
            return try Self.whole(data: data, entries: entries, lastEnd: previousEnd)
        }
        let whole = try sampleWhole()
        for observed in entries {
            guard try sample(observed.media.name) == observed else { throw DeviceMediaInventoryError.invalid }
        }
        if whole != nil, try sampleWhole() != whole { throw DeviceMediaInventoryError.invalid }
        return Self(media: entries.map(\.media), wholeMedium: whole)
    }

    private static func flag(_ raw: Any?) -> Bool? {
        guard let n = raw as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID() else { return nil }
        return n.boolValue
    }

    private static func whole(data: Data, entries: [Entry], lastEnd: UInt64) throws -> WholeMedium? {
        guard data.count <= 64 * 1024,
              let dict = try? PropertyListSerialization.propertyList(from: data, options: [], format: nil) as? [String: Any]
        else { throw DeviceMediaInventoryError.invalid }
        // A class lookup can select a different medium. Only join a whole disk
        // to its own children, which already agree on unit and parent.
        guard flag(dict["Whole"]) == true, let bsd = dict["BSD Name"] as? String,
              bsd == "disk\(entries[0].bsdUnit)", entries.allSatisfy({ $0.media.bsdName.hasPrefix(bsd + "s") })
        else { return nil }
        guard (dict["BSD Unit"] == nil || plistUnsignedInteger(dict["BSD Unit"]) == entries[0].bsdUnit),
              (dict["Base"] == nil || plistUnsignedInteger(dict["Base"]) == 0),
              let size = plistUnsignedInteger(dict["Size"]), size >= lastEnd,
              let block = plistUnsignedInteger(dict["Preferred Block Size"]), block >= 512, block.nonzeroBitCount == 1,
              size % block == 0 else { throw DeviceMediaInventoryError.invalid }
        return WholeMedium(bsdName: bsd, bytes: size, preferredBlockBytes: block)
    }

    private static func entry(named name: String, data: Data) throws -> Entry {
        guard data.count <= 64 * 1024,
              let response = try? PropertyListSerialization.propertyList(from: data, options: [], format: nil) as? [String: Any],
              let dict = response["IORegistry"] as? [String: Any]
        else { throw DeviceMediaInventoryError.invalid }
        guard !dict.isEmpty else { throw DeviceMediaInventoryError.unavailable }

        func integer(_ key: String) -> UInt64? { plistUnsignedInteger(dict[key]) }
        func content(_ key: String) throws -> String? {
            guard let raw = dict[key] else { return nil }
            guard let label = raw as? String, label.utf8.count <= 128,
                  label.utf8.allSatisfy({ (32...126).contains($0) }) else { throw DeviceMediaInventoryError.invalid }
            return UUID(uuidString: label)?.uuidString.lowercased() ?? label
        }
        guard flag(dict["Whole"]) == false, flag(dict["Leaf"]) == true,
              let bsd = dict["BSD Name"] as? String,
              bsd.range(of: #"\Adisk[0-9]{1,3}(s[0-9]{1,3}){1,4}\z"#, options: .regularExpression) != nil,
              let suffix = bsd.lastIndex(of: "s"), let unit = integer("BSD Unit"), bsd.hasPrefix("disk\(unit)s"),
              let rawID = dict["UUID"] as? String, let id = UUID(uuidString: rawID),
              let kind = try content("Content"),
              let part = integer("Partition ID"), part > 0,
              let base = integer("Base"), let size = integer("Size"), size > 0,
              let block = integer("Preferred Block Size"), block >= 512, block.nonzeroBitCount == 1,
              base % block == 0, size % block == 0, size <= UInt64.max - base
        else { throw DeviceMediaInventoryError.invalid }
        let media = try Media(name: name, bsdName: bsd, contentType: kind, contentHint: content("Content Hint"),
                          baseBytes: base, bytes: size, preferredBlockBytes: block, partitionNumber: part)
        return Entry(identity: id, bsdUnit: unit, parent: String(bsd[..<suffix]), media: media)
    }
}
