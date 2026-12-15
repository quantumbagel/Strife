// Run from the repository root with Swift on macOS 14 or later.
import AppKit
import ScreenCaptureKit

let usage = """
    Usage: swift scripts/capture_preview.swift list BUNDLE_ID
           swift scripts/capture_preview.swift check BUNDLE_ID WINDOW_ID 'EXACT TITLE'
           swift scripts/capture_preview.swift capture BUNDLE_ID WINDOW_ID 'EXACT TITLE' [WIDTHxHEIGHT:X,Y,W,H]

    List prints window IDs and titles for one app. Capture saves only the named
    window to .preview/discord.png or just the specified rectangle to .preview/cropped.png.
    Use pixel coordinates from the top left. All commands require Screen Recording access.
    """

struct PreviewError: LocalizedError {
    let errorDescription: String?
    init(_ message: String) { errorDescription = message }
}

struct Target {
    let app: String
    let id: CGWindowID
    let title: String

    func matches(app: String?, id: CGWindowID, title: String?) -> Bool {
        app == self.app && id == self.id && title == self.title
    }
}

func windows(for app: String) async throws -> [SCWindow] {
    let content = try await SCShareableContent.excludingDesktopWindows(
        true, onScreenWindowsOnly: true)
    return content.windows.filter {
        $0.windowLayer == 0 && $0.owningApplication?.bundleIdentifier == app
    }
}

func find(_ target: Target) async throws -> SCWindow {
    let candidates = try await windows(for: target.app)
    guard
        let window = candidates.first(where: {
            target.matches(
                app: $0.owningApplication?.bundleIdentifier, id: $0.windowID, title: $0.title)
        })
    else {
        throw PreviewError("Preview window missing or changed. Run list again. No new image saved.")
    }
    return window
}

func crop(_ image: CGImage, to spec: String) throws -> CGImage {
    let parts = spec.components(separatedBy: ":")
    let size = "\(image.width)x\(image.height)"
    guard parts.count == 2, parts[0] == size else {
        throw PreviewError("Expected a crop calibrated for \(size). No new image saved.")
    }
    let values = parts[1].components(separatedBy: ",")
    guard values.count == 4, let x = Int(values[0]), let y = Int(values[1]),
        let w = Int(values[2]), let h = Int(values[3]), x >= 0, y >= 0, w > 0, h > 0,
        x <= image.width - w, y <= image.height - h,
        let result = image.cropping(to: CGRect(x: x, y: y, width: w, height: h))
    else { throw PreviewError("Crop is invalid or outside the window. No new image saved.") }
    return result
}

@available(macOS 14.0, *)
@MainActor
func capture(_ target: Target, cropSpec: String?) async throws {
    // A CLI has no AppKit launch phase to initialize the display services SCContentFilter uses.
    _ = CGMainDisplayID()
    let window = try await find(target)
    let filter = SCContentFilter(desktopIndependentWindow: window)
    let config = SCStreamConfiguration()
    config.width = Int(filter.contentRect.width * CGFloat(filter.pointPixelScale))
    config.height = Int(filter.contentRect.height * CGFloat(filter.pointPixelScale))
    config.showsCursor = false
    config.ignoreShadowsSingleWindow = true
    let image = try await SCScreenshotManager.captureImage(
        contentFilter: filter, configuration: config)

    // Switching tabs or channels during the capture can change the window title.
    _ = try await find(target)
    let region = try cropSpec.map { try crop(image, to: $0) } ?? image
    guard let png = NSBitmapImageRep(cgImage: region).representation(using: .png, properties: [:])
    else {
        throw PreviewError("Could not encode the preview as PNG.")
    }
    let folder = URL(fileURLWithPath: ".preview", isDirectory: true)
    try FileManager.default.createDirectory(
        at: folder, withIntermediateDirectories: true,
        attributes: [.posixPermissions: 0o700])
    let output = folder.appendingPathComponent(cropSpec == nil ? "discord.png" : "cropped.png")
    try png.write(to: output, options: .atomic)
    print(output.path)
}

func run(_ args: [String]) async throws {
    guard #available(macOS 14.0, *) else { throw PreviewError("Requires macOS 14 or later.") }
    if args == ["--help"] || args.isEmpty {
        print(usage)
    } else if args.count == 2, args[0] == "list", !args[1].isEmpty {
        let candidates = try await windows(for: args[1])
        guard !candidates.isEmpty else { throw PreviewError("No on-screen windows for this app.") }
        for window in candidates { print("\(window.windowID)\t\(window.title ?? "")") }
    } else if (4...5).contains(args.count),
        args[0] == "capture" || (args[0] == "check" && args.count == 4), !args[1].isEmpty,
        let id = CGWindowID(args[2]), id != 0,
        !args[3].trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    {
        let target = Target(app: args[1], id: id, title: args[3])
        if args[0] == "check" {
            _ = try await find(target)
        } else {
            try await capture(target, cropSpec: args.count == 5 ? args[4] : nil)
        }
    } else {
        throw PreviewError(usage)
    }
}

do {
    try await run(Array(CommandLine.arguments.dropFirst()))
} catch {
    FileHandle.standardError.write(Data("\(error.localizedDescription)\n".utf8))
    exit(1)
}
