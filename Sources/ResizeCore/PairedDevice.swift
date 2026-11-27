// SPDX-License-Identifier: MIT
import Foundation
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

/// AFC device-info counters for the filesystem hosting the paired Media directory.
public struct AFCMediaFilesystem: Encodable {
    public let source = "com.apple.afc"
    public let path = "/var/mobile/Media"
    public let totalBytes: UInt64
    public let freeBytes: UInt64
    public let blockBytes: UInt64

    init?(data: Data) {
        guard data.count <= 64 * 1024,
              let fields = try? PropertyListSerialization.propertyList(from: data, options: [], format: nil) as? [String: Any]
        else { return nil }
        func counter(_ name: String) -> UInt64? {
            if let decimal = fields[name] as? String {
                guard !decimal.isEmpty, decimal.utf8.allSatisfy({ (48...57).contains($0) }) else { return nil }
                return UInt64(decimal)
            }
            return plistUnsignedInteger(fields[name])
        }
        guard let total = counter("FSTotalBytes"), let free = counter("FSFreeBytes"),
              let block = counter("FSBlockSize"), total > 0, free <= total, block > 0, block <= total
        else { return nil }
        totalBytes = total
        freeBytes = free
        blockBytes = block
    }
}

public struct PairedDeviceInspection: Encodable {
    public let scope = "paired_usb_device"
    public let productType: String
    public let hardwareModel: String
    public let productVersion: String
    public let buildVersion: String

    /// These values come from com.apple.disk_usage. A partition descriptor
    /// or the HFS allocation block count can describe a different size.
    public struct DiskUsage: Encodable {
        public let totalDiskCapacityBytes: UInt64?
        public let totalSystemCapacityBytes: UInt64?
        public let totalDataCapacityBytes: UInt64?
        public let totalDataAvailableBytes: UInt64?
    }

    public let diskUsage: DiskUsage
    public let mediaInventory: DeviceMediaInventory?
    public let mediaInventoryUnavailableReason: String?
    public let afcMediaFilesystem: AFCMediaFilesystem?
    public let afcMediaFilesystemUnavailableReason: String?
    public let orchardSpaceUnavailableReason = "Determining free chunks requires both physical LwVM headers and their ownership map."

    public static func inspect(udid: String?) throws -> Self {
        try inspect(udid: udid, run: USBTool.run)
    }

    static func inspect(udid: String?, run: (String, [String]) throws -> Data) throws -> Self {
        let listing = try run("idevice_id", ["-l"])
        let attached = String(decoding: listing, as: UTF8.self).split(whereSeparator: \.isNewline).map(String.init)
        guard !attached.isEmpty else { throw DeviceError("No iOS device is visible over USB.") }
        let selected: String
        if let udid {
            guard attached.contains(udid) else { throw DeviceError("The selected device is unavailable over USB.") }
            selected = udid
        } else {
            guard attached.count == 1 else { throw DeviceError("Multiple USB devices are connected. Select one with --udid ID.") }
            selected = attached[0]
        }

        // libimobiledevice's normal lockdown handshake can offer to pair.
        // Check that this host already has a pairing record before starting it.
        let record = try run("idevicepair", ["-u", selected, "hostid"])
        let hostID = String(decoding: record, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        guard UUID(uuidString: hostID) != nil else {
            throw DeviceError("An existing pairing record is required. Unlock the device and trust this host, then retry.")
        }
        func value(_ key: String, domain: String? = nil) throws -> String {
            var arguments = ["-u", selected]
            if let domain { arguments += ["-q", domain] }
            arguments += ["-k", key]
            let output = try run("ideviceinfo", arguments)
            return String(decoding: output, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        func identity(_ key: String) throws -> String {
            let field = try value(key)
            let allowed = CharacterSet(charactersIn: "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz,.-_")
            guard !field.isEmpty, field.utf8.count <= 64,
                  field.unicodeScalars.allSatisfy(allowed.contains) else {
                throw DeviceError("The device returned no valid \(key).")
            }
            return field
        }
        func bytes(_ key: String) throws -> UInt64? {
            let field = try value(key, domain: "com.apple.disk_usage")
            if field.isEmpty { return nil }
            guard field.utf8.allSatisfy({ (48...57).contains($0) }), let size = UInt64(field) else {
                throw DeviceError("The device returned an invalid byte count for \(key).")
            }
            return size
        }
        let product = try identity("ProductType")
        let board = try identity("HardwareModel")
        let version = try identity("ProductVersion")
        let build = try identity("BuildVersion")
        let usage = try DiskUsage(totalDiskCapacityBytes: bytes("TotalDiskCapacity"),
                                  totalSystemCapacityBytes: bytes("TotalSystemCapacity"),
                                  totalDataCapacityBytes: bytes("TotalDataCapacity"),
                                  totalDataAvailableBytes: bytes("TotalDataAvailable"))
        var inventory: DeviceMediaInventory?
        var inventoryError: String?
        do {
            inventory = try DeviceMediaInventory.inspect(udid: selected, run: run)
        } catch DeviceMediaInventoryError.unavailable {
            inventoryError = "The diagnostics relay did not provide a media inventory."
        } catch DeviceMediaInventoryError.invalid {
            inventoryError = "The diagnostics relay returned inconsistent media geometry."
        }
        let afc: AFCMediaFilesystem?
        let afcError: String?
        if let data = try? run("resize-hfs-iomedia", ["--afc-storage", selected]), !data.isEmpty {
            afc = AFCMediaFilesystem(data: data)
            afcError = afc == nil ? "AFC returned invalid Media filesystem counters." : nil
        } else {
            afc = nil
            afcError = "AFC Media filesystem counters are unavailable."
        }
        return Self(productType: product, hardwareModel: board, productVersion: version, buildVersion: build,
                    diskUsage: usage, mediaInventory: inventory, mediaInventoryUnavailableReason: inventoryError,
                    afcMediaFilesystem: afc, afcMediaFilesystemUnavailableReason: afcError)
    }
}

private struct DeviceError: Error, CustomStringConvertible {
    let description: String
    init(_ description: String) { self.description = description }
}

/// Run the installed USB utilities with argv and the current usbmuxd environment.
private enum USBTool {
    static func run(_ tool: String, _ arguments: [String]) throws -> Data {
        let output = Pipe()
        let readHandle = output.fileHandleForReading
        defer { readHandle.closeFile() }
        let reader = readHandle.fileDescriptor
        let writer = output.fileHandleForWriting.fileDescriptor
        #if canImport(Darwin)
        var actions: posix_spawn_file_actions_t?
        let environment = _NSGetEnviron().pointee
        #else
        var actions = posix_spawn_file_actions_t()
        let environment = environ
        #endif
        guard posix_spawn_file_actions_init(&actions) == 0 else { throw DeviceError("Failed to prepare USB tool.") }
        defer { posix_spawn_file_actions_destroy(&actions) }
        guard posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0) == 0,
              posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0) == 0,
              posix_spawn_file_actions_adddup2(&actions, writer, STDOUT_FILENO) == 0,
              posix_spawn_file_actions_addclose(&actions, reader) == 0,
              posix_spawn_file_actions_addclose(&actions, writer) == 0 else {
            throw DeviceError("Failed to prepare USB tool streams.")
        }
        var argv = ([tool] + arguments).map { strdup($0) }
        defer { for value in argv { free(value) } }
        guard !argv.contains(nil) else { throw DeviceError("Failed to allocate USB tool arguments.") }
        argv.append(nil)
        var child: pid_t = 0
        var executable = tool
        if tool == "resize-hfs-iomedia",
           let companion = Bundle.main.executableURL?.deletingLastPathComponent().appendingPathComponent(tool),
           FileManager.default.isExecutableFile(atPath: companion.path) {
            executable = companion.path
        }
        let result = posix_spawnp(&child, executable, &actions, nil, &argv, environment)
        guard result != ENOENT else { throw DeviceError("Install libimobiledevice so \(tool) is available on PATH.") }
        guard result == 0 else { throw DeviceError("Could not start \(tool).") }
        output.fileHandleForWriting.closeFile()
        var status: Int32 = 0
        var waited: pid_t = 0
        defer {
            if waited == 0 {
                _ = kill(child, SIGKILL)
                while waitpid(child, &status, 0) < 0 && errno == EINTR {}
            }
        }

        let deadline = ProcessInfo.processInfo.systemUptime + 15
        let limit = 64 * 1024
        var bytes = Data()
        var buffer = [UInt8](repeating: 0, count: 16 * 1024)
        var watch = pollfd(fd: reader, events: Int16(POLLIN), revents: 0)
        while true {
            let remaining = deadline - ProcessInfo.processInfo.systemUptime
            guard remaining > 0 else { throw DeviceError("\(tool) timed out.") }
            let ready = poll(&watch, 1, Int32(ceil(remaining * 1000)))
            if ready < 0 && errno == EINTR { continue }
            guard ready >= 0 else { throw DeviceError("Failed to poll \(tool).") }
            guard ready > 0 else { throw DeviceError("\(tool) timed out.") }
            let count = read(reader, &buffer, buffer.count)
            if count < 0 && errno == EINTR { continue }
            guard count >= 0 else { throw DeviceError("Failed to read \(tool).") }
            if count == 0 { break }
            guard bytes.count + count <= limit else { throw DeviceError("\(tool) returned an oversized response.") }
            bytes.append(contentsOf: buffer.prefix(count))
        }
        repeat {
            waited = waitpid(child, &status, WNOHANG)
            if waited < 0 && errno == EINTR { waited = 0 }
            if waited == 0 {
                guard ProcessInfo.processInfo.systemUptime < deadline else { throw DeviceError("\(tool) timed out.") }
                usleep(10_000)
            }
        } while waited == 0
        guard waited == child && status == 0 else {
            throw DeviceError("\(tool) failed. Check the USB connection, unlock the device and verify this host is trusted.")
        }
        return bytes
    }
}
