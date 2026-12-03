import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


VISION = Path(__file__).with_name("vision.swift")
SWIFT = "/usr/bin/swift"
FIXTURE = r"""
import AppKit
import CoreImage

func render(name: String, width: Int, height: Int, rows: Int, dense: Bool) throws {
    let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: width, pixelsHigh: height,
                                  bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true,
                                  isPlanar: false, colorSpaceName: .deviceRGB,
                                  bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: bitmap)
    NSColor.white.setFill()
    NSBezierPath(rect: NSRect(x: 0, y: 0, width: CGFloat(width), height: CGFloat(height))).fill()
    let font = dense ? NSFont.systemFont(ofSize: 18)
                     : NSFont.systemFont(ofSize: 27)
    let style: [NSAttributedString.Key: Any] = [.font: font, .foregroundColor: NSColor.black]
    for index in 0..<rows {
        let marker = String(format: "A1 ROW %03d", index)
        let y = height - 80 - index * (dense ? 23 : 37)
        for column in 0..<(dense ? 2 : 1) {
            let suffix = dense ? " COL \(column) WORKBENCH REPORT ALPHA BRAVO CHARLIE DELTA ECHO FOXTROT" : " DOCUMENT CHECK"
            let x = dense ? 32 + column * 960 : 80
            ((marker + suffix) as NSString).draw(at: NSPoint(x: CGFloat(x), y: CGFloat(y)),
                                                 withAttributes: style)
        }
    }
    NSGraphicsContext.restoreGraphicsState()
    let directory = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
    try bitmap.representation(using: .jpeg, properties: [.compressionFactor: 0.95])!
        .write(to: directory.appendingPathComponent(name))
}

try render(name: "document.jpg", width: 1952, height: 2592, rows: 64, dense: false)
try render(name: "dense.jpg", width: 1952, height: 2592, rows: 104, dense: true)
try render(name: "small.jpg", width: 640, height: 480, rows: 1, dense: false)

let generator = CIFilter(name: "CIQRCodeGenerator")!
generator.setValue(Data("https://example.invalid/wb-scan?q=offline".utf8), forKey: "inputMessage")
let qr = generator.outputImage!.transformed(by: CGAffineTransform(scaleX: 12, y: 12))
    .transformed(by: CGAffineTransform(translationX: 60, y: 60))
let frame = CGRect(x: 0, y: 0, width: qr.extent.maxX + 60, height: qr.extent.maxY + 60)
let composed = qr.composited(over: CIImage(color: .white).cropped(to: frame))
let image = CIContext().createCGImage(composed, from: frame)!
let jpg = NSBitmapImageRep(cgImage: image).representation(using: .jpeg, properties: [.compressionFactor: 0.97])!
try jpg.write(to: URL(fileURLWithPath: CommandLine.arguments[1]).appendingPathComponent("qr.jpg"))
"""


class VisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix="wb-ocr-test-")
        cls.addClassCleanup(temporary.cleanup)
        cls.directory = Path(temporary.name)
        renderer = cls.directory / "render.swift"
        renderer.write_text(FIXTURE, encoding="utf-8")
        cls.run_swift(renderer, cls.directory)

    @staticmethod
    def run_swift(*args):
        result = subprocess.run([SWIFT, *map(str, args)], capture_output=True, text=True, timeout=90)
        if result.returncode:
            raise AssertionError(result.stderr)
        return result.stdout

    def analyze(self, name, *, ocr=True):
        args = ("--ocr",) if ocr else ()
        return json.loads(self.run_swift(VISION, *args, self.directory / name))

    def test_preserves_readable_lines_beyond_old_limit(self):
        result = self.analyze("document.jpg")
        self.assertEqual(result["ocr"], {"total_lines": 64, "truncated": False, "processed_max_edge": 2592})
        # Vision can omit spaces while still recognizing every numbered line.
        text = "\n".join(line.replace(" ", "") for line in result["text"])
        for index in range(64):
            self.assertIn(f"A1ROW{index:03d}", text)

    def test_reports_output_truncation_at_character_budget(self):
        result = self.analyze("dense.jpg")
        self.assertGreater(result["ocr"]["total_lines"], 64)
        self.assertIs(result["ocr"]["truncated"], True)
        self.assertIn(len("\n".join(result["text"])), (11_999, 12_000))

    def test_small_image_is_not_upscaled_and_plain_output_is_compatible(self):
        result = self.analyze("small.jpg")
        self.assertEqual(result["ocr"]["processed_max_edge"], 640)
        plain = self.analyze("small.jpg", ocr=False)
        self.assertEqual(set(plain), {"labels", "text"})
        self.assertIsInstance(plain["labels"], list)
        self.assertEqual(plain["text"], [])

    def test_real_qr_decodes_exact_payload_without_affecting_ocr_result(self):
        result = self.analyze("qr.jpg")
        self.assertEqual(result["qr_codes"], ["https://example.invalid/wb-scan?q=offline"])
        self.assertIn("ocr", result)
        self.assertNotIn("qr_codes", self.analyze("qr.jpg", ocr=False))

    def test_closed_stderr_still_outputs_single_valid_json(self):
        result = subprocess.run(
            [SWIFT, str(VISION), "--ocr", str(self.directory / "small.jpg")],
            stdout=subprocess.PIPE,
            text=True,
            timeout=90,
            preexec_fn=lambda: os.close(2),
        )
        self.assertEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["ocr"]["processed_max_edge"], 640)

    def test_closed_stderr_invalid_jpeg_exits_nonzero_with_empty_stdout(self):
        bad_jpeg = self.directory / "invalid.jpg"
        bad_jpeg.write_bytes(b"not-a-valid-jpeg")
        result = subprocess.run(
            [SWIFT, str(VISION), "--ocr", str(bad_jpeg)],
            stdout=subprocess.PIPE,
            text=True,
            timeout=90,
            preexec_fn=lambda: os.close(2),
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
