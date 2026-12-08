// SPDX-License-Identifier: MIT
import Foundation

public enum CheckedLwVMError: String, Error, CustomStringConvertible {
    case differentCopies = "LwVM header copies differ"
    case checksum = "LwVM headers require a valid checksum"
    case geometry = "Unsupported LwVM medium or chunk geometry"
    case identity = "Missing or repeated LwVM identity"
    case descriptor = "Invalid LwVM partition descriptor"
    case overlap = "LwVM virtual partition ranges overlap"
    case sentinel = "Invalid LwVM allocation sentinel"
    case mapping = "Invalid or duplicate LwVM chunk mapping"
    case coverage = "LwVM partition chunk coverage is incomplete"
    case retention = "Invalid retained LwVM partition size"
    case virtualLimit = "An LwVM partition ends past the virtual space iOS allows"

    public var description: String { rawValue }
}

/// A checked pair of saved headers. Descriptor offsets are virtual bytes.
/// A kernel-visible partition needs a physically contiguous run of chunks.
public struct CheckedLwVM {
    public struct Partition: Equatable {
        public let number: Int
        public let typeUUID: String
        public let uuid: String
        public let name: String
        public let begin: UInt64
        public let end: UInt64
        public let attributes: UInt64
        public var bytes: UInt64 { end - begin }
        /// Physical chunk number for each logical chunk in this partition.
        public fileprivate(set) var physicalChunks: [Int]
        var isPhysicallyContiguous: Bool {
            zip(physicalChunks, physicalChunks.dropFirst()).allSatisfy { $0.1 == $0.0 + 1 }
        }
    }

    public struct Run: Equatable, Codable {
        public let firstChunk: Int
        public let chunkCount: Int
    }

    public let mediaBytes: UInt64
    public let mediaUUID: String
    public let chunkBytes: UInt64
    public let partitions: [Partition]
    /// Consecutive blank descriptor slots after the last used descriptor.
    public let emptyDescriptorSlots: Int
    private let freeSlots: Set<Int>

    public init(primary: [UInt8], backup: [UInt8]) throws {
        guard primary == backup else { throw CheckedLwVMError.differentCopies }
        let header = try LwVMHeaderDiagnostic.inspect(primary)
        guard header.checksumMatches == true else { throw CheckedLwVMError.checksum }
        let mediaUUID = try Self.uuid(primary, at: 0x10)

        let size = header.mediaBytes
        guard let chunk = Self.chunkBytes(mediaBytes: size), size / chunk >= 2 else {
            throw CheckedLwVMError.geometry
        }
        let limit = Self.virtualEnd(mediaBytes: size, chunkBytes: chunk)
        let count = Int(header.partitionCount)
        var entries: [Partition] = []
        for index in 0..<count {
            let offset = 0x200 + index * 128
            let type = try Self.uuid(primary, at: offset)
            let identity = try Self.uuid(primary, at: offset + 16)
            guard !entries.contains(where: { $0.uuid == identity }) else { throw CheckedLwVMError.identity }
            let begin = Self.uint64(primary, at: offset + 32)
            let end = Self.uint64(primary, at: offset + 40)
            guard begin >= 4096 && end > begin && end <= size && begin % 4096 == 0 && end % 4096 == 0 else {
                throw CheckedLwVMError.descriptor
            }
            guard end <= limit else { throw CheckedLwVMError.virtualLimit }
            guard !entries.contains(where: { $0.begin < end && begin < $0.end }) else {
                throw CheckedLwVMError.overlap
            }
            let name = try Self.name(primary, at: offset + 56)
            let needed = Int((end - begin + chunk - 1) / chunk)
            entries.append(Partition(number: index + 1, typeUUID: type, uuid: identity, name: name,
                                     begin: begin, end: end, attributes: Self.uint64(primary, at: offset + 48),
                                     physicalChunks: Array(repeating: -1, count: needed)))
        }

        let wholeChunks = Int(size / chunk)
        var free: Set<Int> = []
        for physical in 0..<1024 {
            let word = Self.uint16(primary, at: 0x800 + 2 * physical)
            if physical == 0 {
                guard word == 0xf000 else { throw CheckedLwVMError.sentinel }
            } else if physical >= wholeChunks {
                guard word == 0xf3ff else { throw CheckedLwVMError.sentinel }
            } else if word == 0xf111 {
                free.insert(physical)
            } else {
                let owner = Int(word >> 12), logical = Int(word & 0x0fff)
                guard entries.indices.contains(owner),
                      entries[owner].physicalChunks.indices.contains(logical),
                      entries[owner].physicalChunks[logical] == -1 else { throw CheckedLwVMError.mapping }
                entries[owner].physicalChunks[logical] = physical
            }
        }
        guard !entries.contains(where: { $0.physicalChunks.contains(-1) }) else { throw CheckedLwVMError.coverage }

        self.emptyDescriptorSlots = (count..<8).prefix { index in
            let offset = 0x200 + index * 128
            return primary[offset..<offset + 128].allSatisfy { $0 == 0 }
        }.count
        self.mediaBytes = size
        self.mediaUUID = mediaUUID
        self.chunkBytes = chunk
        self.partitions = entries
        self.freeSlots = free
    }

    /// LwVM's chunk size for a medium: the smallest power of two that maps
    /// the medium in 1024 chunks, at least 8 KiB.
    public static func chunkBytes(mediaBytes: UInt64) -> UInt64? {
        guard mediaBytes > 0 else { return nil }
        let shifted = (mediaBytes - 1) >> 10
        guard shifted > 0 && shifted <= UInt32.max else { return nil }
        let chunk = UInt64(1) << (UInt64.bitWidth - shifted.leadingZeroBitCount)
        return chunk >= 8192 ? chunk : nil
    }

    /// Where iOS lets a partition end in LwVM's virtual space: the medium's
    /// whole chunks less eight, after the header reserve of two blocks and
    /// 16 KiB. Read from iOS 8.4.1 (12H321) on the iPhone 5 (N42 kernelcache:
    /// the geometry at 0x80a71afc, the header check at 0x80a71f30):
    ///
    ///     limit = ((media >> chunkShift) - 8) << chunkShift + 2 * block + 0x4000
    ///
    /// A header with any partition ending past it fails the check
    /// ("LwVM::probe - header fails sanity checks") and iOS then waits for its
    /// root device. Stock N42 Data ends exactly here (0x3b1006000). Virtual
    /// ranges follow each other, so a new entry gets only the room between
    /// the last partition's end and this limit, whatever is physically free.
    /// LwVM blocks are 4096 bytes on every supported device.
    public static func virtualEnd(mediaBytes: UInt64, chunkBytes: UInt64, blockBytes: UInt64 = 4096) -> UInt64 {
        let chunks = mediaBytes / chunkBytes
        guard chunks > 8 else { return 0 }
        return (chunks - 8) * chunkBytes + 2 * blockBytes + 0x4000
    }

    /// `virtualEnd(mediaBytes:chunkBytes:)` for this medium.
    public var virtualEnd: UInt64 { Self.virtualEnd(mediaBytes: mediaBytes, chunkBytes: chunkBytes) }

    /// Virtual bytes iOS leaves for a new entry after the last partition.
    public var virtualRoomBytes: UInt64 {
        Self.room(before: virtualEnd, after: partitions.map(\.end).max()!)
    }

    /// All physical free runs, longest first, then lowest physical address.
    public var freeRuns: [Run] { Self.runs(in: freeSlots) }

    /// Runs an appended entry could address, capped by the virtual room iOS allows.
    public var usableRuns: [Run] {
        usableRuns(free: freeSlots, lastEnd: partitions.map(\.end).max()!)
    }

    /// Models releasing the logical suffix of one descriptor, preserving its start.
    /// The resulting runs are proposed space. The observed header stays intact.
    public func projectedUsableRuns(for number: Int, retainedBytes: UInt64) throws -> [Run] {
        let (free, end) = try projectedRelease(for: number, retainedBytes: retainedBytes)
        return usableRuns(free: free, lastEnd: end)
    }

    /// Virtual bytes iOS would leave for a new entry after that release.
    public func projectedVirtualRoomBytes(for number: Int, retainedBytes: UInt64) throws -> UInt64 {
        Self.room(before: virtualEnd, after: try projectedRelease(for: number, retainedBytes: retainedBytes).end)
    }

    private func projectedRelease(for number: Int, retainedBytes: UInt64) throws -> (free: Set<Int>, end: UInt64) {
        guard let entry = partitions.first(where: { $0.number == number }),
              retainedBytes > 0 && retainedBytes <= entry.bytes && retainedBytes % 4096 == 0 else {
            throw CheckedLwVMError.retention
        }
        let kept = Int((retainedBytes + chunkBytes - 1) / chunkBytes)
        let free = freeSlots.union(entry.physicalChunks.dropFirst(kept))
        let end = partitions.map { $0.number == number ? entry.begin + retainedBytes : $0.end }.max()!
        return (free, end)
    }

    private static func room(before limit: UInt64, after end: UInt64) -> UInt64 {
        limit > end ? limit - end : 0
    }

    /// Physical runs capped at the whole chunks of virtual room after `lastEnd`.
    private func usableRuns(free: Set<Int>, lastEnd: UInt64) -> [Run] {
        let room = Int(Self.room(before: virtualEnd, after: lastEnd) / chunkBytes)
        guard emptyDescriptorSlots > 0 && room > 0 else { return [] }
        return Self.runs(in: free).map { Run(firstChunk: $0.firstChunk, chunkCount: min(room, $0.chunkCount)) }
    }

    private static func runs(in slots: Set<Int>) -> [Run] {
        var result: [Run] = []
        for slot in slots.sorted() {
            if let last = result.last, last.firstChunk + last.chunkCount == slot {
                result[result.count - 1] = Run(firstChunk: last.firstChunk, chunkCount: last.chunkCount + 1)
            } else {
                result.append(Run(firstChunk: slot, chunkCount: 1))
            }
        }
        return result.sorted {
            $0.chunkCount == $1.chunkCount ? $0.firstChunk < $1.firstChunk : $0.chunkCount > $1.chunkCount
        }
    }

    private static func uint16(_ bytes: [UInt8], at offset: Int) -> UInt16 {
        UInt16(bytes[offset]) | (UInt16(bytes[offset + 1]) << 8)
    }

    private static func uint64(_ bytes: [UInt8], at offset: Int) -> UInt64 {
        var result: UInt64 = 0
        for i in 0..<8 { result |= UInt64(bytes[offset + i]) << (8 * i) }
        return result
    }

    private static func uuid(_ bytes: [UInt8], at offset: Int) throws -> String {
        guard bytes[offset..<offset + 16].contains(where: { $0 != 0 }) else { throw CheckedLwVMError.identity }
        return bytes.withUnsafeBufferPointer { buffer in
            NSUUID(uuidBytes: buffer.baseAddress! + offset).uuidString.lowercased()
        }
    }

    private static func name(_ bytes: [UInt8], at offset: Int) throws -> String {
        var units = (0..<36).map { uint16(bytes, at: offset + $0 * 2) }
        while units.last == 0 { units.removeLast() }
        let name = String(decoding: units, as: UTF16.self)
        guard name.utf16.elementsEqual(units) else { throw CheckedLwVMError.descriptor }
        return name
    }
}
