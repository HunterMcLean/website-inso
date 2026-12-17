// Encode every sub-folder of JPEG/PNG frames into a small H.264 MP4 with Apple's own encoder.
// There is no ffmpeg on this Mac; AVFoundation needs no install. Adapted from the Wrapped encoder.
//
//     swift scripts/encode_motion.swift FRAMES_ROOT OUT_DIR [fps=15] [mbps=0.5]
//
// FRAMES_ROOT/<id>/0000.jpg ... -> OUT_DIR/<id>.mp4 (muted, faststart, no audio track)

import AVFoundation
import CoreGraphics
import Foundation
import ImageIO

let args = CommandLine.arguments
guard args.count >= 3 else { print("usage: swift encode_motion.swift FRAMES_ROOT OUT_DIR [fps] [mbps]"); exit(2) }
let root = URL(fileURLWithPath: args[1]), outDir = URL(fileURLWithPath: args[2])
let fps = args.count > 3 ? Int32(args[3])! : 15
let mbps = args.count > 4 ? Double(args[4])! : 0.5
try FileManager.default.createDirectory(at: outDir, withIntermediateDirectories: true)

func encode(dir: URL, out: URL) -> Bool {
  guard let files = try? FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil)
    .filter({ ["jpg", "jpeg", "png"].contains($0.pathExtension.lowercased()) })
    .sorted(by: { $0.lastPathComponent < $1.lastPathComponent }), !files.isEmpty,
    let firstSrc = CGImageSourceCreateWithURL(files[0] as CFURL, nil),
    let first = CGImageSourceCreateImageAtIndex(firstSrc, 0, nil) else { print("SKIP \(dir.lastPathComponent): no frames"); return false }
  let W = first.width - first.width % 2, H = first.height - first.height % 2
  try? FileManager.default.removeItem(at: out)
  guard let writer = try? AVAssetWriter(outputURL: out, fileType: .mp4) else { return false }
  writer.shouldOptimizeForNetworkUse = true
  let input = AVAssetWriterInput(mediaType: .video, outputSettings: [
    AVVideoCodecKey: AVVideoCodecType.h264, AVVideoWidthKey: W, AVVideoHeightKey: H,
    AVVideoCompressionPropertiesKey: [
      AVVideoAverageBitRateKey: Int(mbps * 1_000_000),
      AVVideoProfileLevelKey: AVVideoProfileLevelH264HighAutoLevel,
      AVVideoMaxKeyFrameIntervalKey: Int(fps) * 2,
      AVVideoExpectedSourceFrameRateKey: Int(fps),
    ],
  ])
  input.expectsMediaDataInRealTime = false
  let adaptor = AVAssetWriterInputPixelBufferAdaptor(assetWriterInput: input, sourcePixelBufferAttributes: [
    kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
    kCVPixelBufferWidthKey as String: W, kCVPixelBufferHeightKey as String: H,
  ])
  writer.add(input)
  guard writer.startWriting() else { print("FAIL \(dir.lastPathComponent): \(String(describing: writer.error))"); return false }
  writer.startSession(atSourceTime: .zero)
  let space = CGColorSpace(name: CGColorSpace.sRGB)!
  for (i, url) in files.enumerated() {
    guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
          let img = CGImageSourceCreateImageAtIndex(src, 0, nil) else { return false }
    var pb: CVPixelBuffer?
    CVPixelBufferPoolCreatePixelBuffer(nil, adaptor.pixelBufferPool!, &pb)
    guard let buf = pb else { return false }
    CVPixelBufferLockBaseAddress(buf, [])
    let ctx = CGContext(data: CVPixelBufferGetBaseAddress(buf), width: W, height: H, bitsPerComponent: 8,
                        bytesPerRow: CVPixelBufferGetBytesPerRow(buf), space: space,
                        bitmapInfo: CGImageAlphaInfo.premultipliedFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue)!
    ctx.draw(img, in: CGRect(x: 0, y: 0, width: W, height: H))
    CVPixelBufferUnlockBaseAddress(buf, [])
    while !input.isReadyForMoreMediaData { usleep(2000) }
    if !adaptor.append(buf, withPresentationTime: CMTime(value: CMTimeValue(i), timescale: fps)) {
      print("FAIL \(dir.lastPathComponent) at \(i): \(String(describing: writer.error))"); return false
    }
  }
  input.markAsFinished()
  writer.endSession(atSourceTime: CMTime(value: CMTimeValue(files.count), timescale: fps))
  let done = DispatchSemaphore(value: 0)
  writer.finishWriting { done.signal() }
  done.wait()
  return writer.status == .completed
}

let dirs = (try FileManager.default.contentsOfDirectory(at: root, includingPropertiesForKeys: [.isDirectoryKey]))
  .filter { (try? $0.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true }
  .sorted { $0.lastPathComponent < $1.lastPathComponent }
var ok = 0
for d in dirs {
  let out = outDir.appendingPathComponent(d.lastPathComponent + ".mp4")
  if encode(dir: d, out: out) {
    let kb = ((try? FileManager.default.attributesOfItem(atPath: out.path)[.size] as? Int) ?? 0) / 1024
    print("ok \(d.lastPathComponent) \(kb)KB"); ok += 1
  }
}
// AVAssetWriter's faststart pass leaves "<name>.mp4.sb-XXXX" temp files behind; they are not clips.
for f in (try? FileManager.default.contentsOfDirectory(at: outDir, includingPropertiesForKeys: nil)) ?? [] where f.lastPathComponent.contains(".sb-") {
  try? FileManager.default.removeItem(at: f)
}
print("encoded \(ok)/\(dirs.count)")
