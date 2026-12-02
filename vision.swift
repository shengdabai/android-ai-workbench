import Foundation
import ImageIO
import Vision

private let maxFileSize = 16 * 1024 * 1024
private let maxImageDimension = 4096
private let classificationMaxEdge = 1600
private let ocrMaxEdge = 2592
private let maxOCRCharacters = 12_000
private let maxQRCodes = 6
private let maxQRBytes = 4096

private enum PhotoError: Error {
    case invalidJPEG
}

private struct Label: Encodable {
    let label: String
    let confidence: Float
}

private struct PhotoAnalysis: Encodable {
    let labels: [Label]
    let text: [String]
    let ocr: OCRMetadata?
    let qrCodes: [String]?

    enum CodingKeys: String, CodingKey {
        case labels, text, ocr
        case qrCodes = "qr_codes"
    }
}

private struct OCRMetadata: Encodable {
    let totalLines: Int
    let truncated: Bool
    let processedMaxEdge: Int

    enum CodingKeys: String, CodingKey {
        case totalLines = "total_lines"
        case truncated
        case processedMaxEdge = "processed_max_edge"
    }
}

private func loadJPEG(at path: String, maxEdge: Int) throws -> CGImage {
    let url = URL(fileURLWithPath: path)
    let values = try url.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
    guard values.isRegularFile == true, let size = values.fileSize,
          (1...maxFileSize).contains(size) else {
        throw PhotoError.invalidJPEG
    }

    let file = try FileHandle(forReadingFrom: url)
    defer { try? file.close() }
    guard let data = try file.read(upToCount: maxFileSize + 1),
          data.count <= maxFileSize,
          let source = CGImageSourceCreateWithData(data as CFData, nil),
          CGImageSourceGetType(source) as String? == "public.jpeg",
          CGImageSourceGetCount(source) == 1,
          let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
          let width = properties[kCGImagePropertyPixelWidth] as? Int,
          let height = properties[kCGImagePropertyPixelHeight] as? Int,
          (1...maxImageDimension).contains(width),
          (1...maxImageDimension).contains(height) else {
        throw PhotoError.invalidJPEG
    }

    let options: [CFString: Any] = [
        kCGImageSourceCreateThumbnailFromImageAlways: true,
        kCGImageSourceCreateThumbnailWithTransform: true,
        kCGImageSourceThumbnailMaxPixelSize: min(maxEdge, max(width, height)),
    ]
    guard let image = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary) else {
        throw PhotoError.invalidJPEG
    }
    return image
}

private func boundedOCRText(_ lines: [String]) -> (text: [String], truncated: Bool) {
    var text: [String] = []
    var remaining = maxOCRCharacters
    for line in lines {
        // Include the separators used when the caller joins the returned lines.
        let available = remaining - (text.isEmpty ? 0 : 1)
        guard available > 0 else { return (text, true) }
        let scalars = line.unicodeScalars
        let length = scalars.count
        if length > available {
            text.append(String(scalars.prefix(available)))
            return (text, true)
        }
        text.append(line)
        remaining = available - length
    }
    return (text, false)
}

private func analyze(_ image: CGImage, includeText: Bool) throws -> PhotoAnalysis {
    let classification = VNClassifyImageRequest()
    let recognition = VNRecognizeTextRequest()
    var requests: [VNRequest] = [classification]
    if includeText {
        recognition.recognitionLevel = .accurate
        recognition.recognitionLanguages = ["zh-Hans", "en-US"]
        requests.append(recognition)
    }
    try VNImageRequestHandler(cgImage: image).perform(requests)

    let labels = (classification.results ?? [])
        .sorted { $0.confidence > $1.confidence }
        .prefix(3)
        .map { Label(label: $0.identifier, confidence: $0.confidence) }
    guard includeText else { return PhotoAnalysis(labels: labels, text: [], ocr: nil, qrCodes: nil) }
    let lines = (recognition.results ?? []).compactMap { result -> String? in
        guard let candidate = result.topCandidates(1).first else { return nil }
        let line = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
        return line.isEmpty ? nil : line
    }
    let bounded = boundedOCRText(lines)
    let metadata = OCRMetadata(totalLines: lines.count, truncated: bounded.truncated,
                               processedMaxEdge: max(image.width, image.height))
    let qr = VNDetectBarcodesRequest()
    qr.symbologies = [.qr]
    let observations: [VNBarcodeObservation]
    do {
        try VNImageRequestHandler(cgImage: image).perform([qr])
        observations = qr.results ?? []
    } catch {
        // A barcode detector error must not discard the recognized text.
        observations = []
    }
    var seen = Set<Data>()
    var codes: [String] = []
    for observation in observations {
        guard let payload = observation.payloadStringValue, !payload.isEmpty,
              payload.utf8.count <= maxQRBytes, seen.insert(Data(payload.utf8)).inserted else { continue }
        codes.append(payload)
        if codes.count >= maxQRCodes { break }
    }
    return PhotoAnalysis(labels: labels, text: bounded.text, ocr: metadata,
                         qrCodes: codes.isEmpty ? nil : codes)
}

private func fail(_ message: String, status: Int32) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(status)
}

let arguments = Array(CommandLine.arguments.dropFirst())
let includeText = arguments.contains("--ocr")
let paths = arguments.filter { !$0.hasPrefix("-") }
guard paths.count == 1, arguments.count == (includeText ? 2 : 1) else {
    fail("用法：swift vision.swift [--ocr] 照片.jpg", status: 2)
}

do {
    let image = try loadJPEG(at: paths[0], maxEdge: includeText ? ocrMaxEdge : classificationMaxEdge)
    let result = try analyze(image, includeText: includeText)
    let encoded = try JSONEncoder().encode(result)
    FileHandle.standardOutput.write(encoded)
    FileHandle.standardOutput.write(Data([10]))
} catch PhotoError.invalidJPEG {
    fail("需要一张有效的 JPEG，文件上限为 16 MiB，每边最多 4096 像素。", status: 1)
} catch {
    fail("本机图像识别失败（\((error as NSError).domain) \((error as NSError).code)）。", status: 1)
}
