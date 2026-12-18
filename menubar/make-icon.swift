// Makes Shuriken's icons from the light-on-dark logo (assets/logo-source.png):
//   OUT/logo.png, logo@2x.png  menu bar template images (alpha = brightness, cropped to the shape)
//   OUT/Shuriken.iconset/      app icon sizes on a rounded dark tile, for iconutil
// Usage: swift make-icon.swift assets/logo-source.png OUTDIR
import AppKit

let args = CommandLine.arguments
guard args.count == 3, let src = NSImage(contentsOfFile: args[1]),
      let cg = src.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
    print("usage: swift make-icon.swift logo.png outdir/"); exit(1)
}
let outDir = args[2]
let w = cg.width, h = cg.height
var px = [UInt8](repeating: 0, count: w * h * 4)
let ctx = CGContext(data: &px, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w * 4,
                    space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
ctx.draw(cg, in: CGRect(x: 0, y: 0, width: w, height: h))

// the dark background is ~#202124; ink = how far a pixel is above it, stretched to 0...255
func ink(_ i: Int) -> UInt8 {
    let lum = (Int(px[i * 4]) + Int(px[i * 4 + 1]) + Int(px[i * 4 + 2])) / 3
    return UInt8(max(0, min(255, (lum - 40) * 255 / 215)))
}
var minX = w, minY = h, maxX = 0, maxY = 0
for y in 0..<h { for x in 0..<w where ink(y * w + x) > 60 {
    minX = min(minX, x); maxX = max(maxX, x); minY = min(minY, y); maxY = max(maxY, y)
} }
// a square crop around the shape's centre, so the icon can spin in place
let side = max(maxX - minX, maxY - minY) + 1
let cx = (minX + maxX) / 2, cy = (minY + maxY) / 2
var mask = [UInt8](repeating: 0, count: side * side * 4)
for y in 0..<side { for x in 0..<side {
    let sx = cx - side / 2 + x, sy = cy - side / 2 + y
    guard sx >= 0, sx < w, sy >= 0, sy < h else { continue }
    mask[(y * side + x) * 4 + 3] = ink(sy * w + sx)  // black, alpha = ink (premultiplied, so rgb stays 0)
} }
let shape = CGContext(data: &mask, width: side, height: side, bitsPerComponent: 8, bytesPerRow: side * 4,
                      space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!.makeImage()!

// the same shape in white (premultiplied: rgb = alpha), for the app icon
var white = mask
for i in stride(from: 0, to: white.count, by: 4) { white[i] = white[i + 3]; white[i + 1] = white[i + 3]; white[i + 2] = white[i + 3] }
let whiteShape = CGContext(data: &white, width: side, height: side, bitsPerComponent: 8, bytesPerRow: side * 4,
                           space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!.makeImage()!

func save(_ img: CGImage, _ path: String) {
    let rep = NSBitmapImageRep(cgImage: img)
    try! rep.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: path))
}

func canvas(_ n: Int) -> CGContext {
    let c = CGContext(data: nil, width: n, height: n, bitsPerComponent: 8, bytesPerRow: 0,
                      space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    c.interpolationQuality = .high
    return c
}

// menu bar: 18 pt like the system's own icons
for (scale, suffix) in [(1, ""), (2, "@2x")] {
    let n = 18 * scale
    let c = canvas(n)
    c.draw(shape, in: CGRect(x: 0, y: 0, width: n, height: n))
    save(c.makeImage()!, (outDir as NSString).appendingPathComponent("logo\(suffix).png"))
}

// app icon: Apple's grid puts the tile at 824/1024 of the canvas with ~185/824 corner radius
let iconset = (outDir as NSString).appendingPathComponent("Shuriken.iconset")
try? FileManager.default.createDirectory(atPath: iconset, withIntermediateDirectories: true)
for base in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let n = base * scale
        let c = canvas(n)
        let s = CGFloat(n)
        let tile = CGRect(x: s * 100 / 1024, y: s * 100 / 1024, width: s * 824 / 1024, height: s * 824 / 1024)
        let r = tile.width * 185 / 824
        c.addPath(CGPath(roundedRect: tile, cornerWidth: r, cornerHeight: r, transform: nil))
        c.setFillColor(CGColor(red: 0x20 / 255, green: 0x21 / 255, blue: 0x24 / 255, alpha: 1))
        c.fillPath()
        c.draw(whiteShape, in: tile.insetBy(dx: tile.width * 0.17, dy: tile.height * 0.17))
        save(c.makeImage()!, (iconset as NSString).appendingPathComponent("icon_\(base)x\(base)\(scale == 2 ? "@2x" : "").png"))
    }
}
print("icons written to \(outDir)")
