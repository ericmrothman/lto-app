// Draws the LTO App icon, an LTO cartridge on cream, into an .iconset folder for iconutil.
// Usage: make_icon <output.iconset>
// Same palette as the web UI: paper #FFF9EB, ink #111111, mint #9EE6C4, sky #98CCEE.

import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

func rgb(_ hex: UInt32, _ alpha: CGFloat = 1) -> CGColor {
    CGColor(srgbRed: CGFloat((hex >> 16) & 0xFF) / 255, green: CGFloat((hex >> 8) & 0xFF) / 255,
            blue: CGFloat(hex & 0xFF) / 255, alpha: alpha)
}

let paper = rgb(0xFFF9EB), ink = rgb(0x111111), mint = rgb(0x9EE6C4), sky = rgb(0x98CCEE)

/// One drawing on a 1024 grid, scaled to `size` pixels. y grows upward (Core Graphics).
func draw(size: Int) -> CGImage {
    let ctx = CGContext(data: nil, width: size, height: size, bitsPerComponent: 8, bytesPerRow: 0,
                        space: CGColorSpace(name: CGColorSpace.sRGB)!,
                        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    ctx.scaleBy(x: CGFloat(size) / 1024, y: CGFloat(size) / 1024)

    // Tile: the standard macOS icon footprint (824 of 1024), cream with a hairline edge.
    let tile = CGPath(roundedRect: CGRect(x: 100, y: 100, width: 824, height: 824),
                      cornerWidth: 184, cornerHeight: 184, transform: nil)
    ctx.addPath(tile)
    ctx.setFillColor(paper)
    ctx.fillPath()
    ctx.addPath(tile)
    ctx.setStrokeColor(rgb(0x111111, 0.18))
    ctx.setLineWidth(6)
    ctx.strokePath()

    // Cartridge shell: nearly square, with the clipped corner of an LTO cartridge at top right.
    let x0: CGFloat = 232, y0: CGFloat = 222, w: CGFloat = 560, h: CGFloat = 580, r: CGFloat = 34, cut: CGFloat = 96
    let shell = CGMutablePath()
    shell.move(to: CGPoint(x: x0 + r, y: y0))
    shell.addLine(to: CGPoint(x: x0 + w - r, y: y0))
    shell.addArc(tangent1End: CGPoint(x: x0 + w, y: y0), tangent2End: CGPoint(x: x0 + w, y: y0 + r), radius: r)
    shell.addLine(to: CGPoint(x: x0 + w, y: y0 + h - cut))
    shell.addLine(to: CGPoint(x: x0 + w - cut, y: y0 + h))
    shell.addLine(to: CGPoint(x: x0 + r, y: y0 + h))
    shell.addArc(tangent1End: CGPoint(x: x0, y: y0 + h), tangent2End: CGPoint(x: x0, y: y0 + h - r), radius: r)
    shell.addLine(to: CGPoint(x: x0, y: y0 + r))
    shell.addArc(tangent1End: CGPoint(x: x0, y: y0), tangent2End: CGPoint(x: x0 + r, y: y0), radius: r)
    shell.closeSubpath()
    ctx.addPath(shell)
    ctx.setFillColor(ink)
    ctx.fillPath()

    // Grip ridges on the left edge.
    ctx.setFillColor(rgb(0xFFF9EB, 0.28))
    for i in 0..<4 {
        ctx.fill(CGRect(x: x0 + 40, y: y0 + h - 150 - CGFloat(i) * 34, width: 56, height: 12))
    }

    // Barcode label along the front edge, as on a real LTO cartridge: a row of coloured
    // character blocks over the bars.
    let label = CGRect(x: x0 + 48, y: y0 + 56, width: w - 96, height: 232)
    ctx.addPath(CGPath(roundedRect: label, cornerWidth: 12, cornerHeight: 12, transform: nil))
    ctx.setFillColor(paper)
    ctx.fillPath()
    let blocks = [mint, sky, mint, sky, mint, sky]
    let gap: CGFloat = 10, inset: CGFloat = 26
    let bw = (label.width - 2 * inset - gap * CGFloat(blocks.count - 1)) / CGFloat(blocks.count)
    for (i, color) in blocks.enumerated() {
        ctx.setFillColor(color)
        ctx.fill(CGRect(x: label.minX + inset + CGFloat(i) * (bw + gap), y: label.maxY - inset - 74, width: bw, height: 74))
    }
    let bars: [CGFloat] = [12, 6, 6, 14, 6, 6, 12, 18, 6, 12, 6, 6, 14, 6, 12, 6, 18, 6, 6, 12, 6, 14, 6, 6, 12]
    var bx = label.minX + inset
    ctx.setFillColor(ink)
    var i = 0
    while bx + bars[i % bars.count] <= label.maxX - inset {      // repeat the pattern across the label
        let width = bars[i % bars.count]
        if i % 2 == 0 { ctx.fill(CGRect(x: bx, y: label.minY + inset, width: width, height: 92)) }
        bx += width + 4
        i += 1
    }

    // Write-protect tab: sky, top left.
    ctx.addPath(CGPath(roundedRect: CGRect(x: x0 + 40, y: y0 + h - 76, width: 84, height: 40),
                       cornerWidth: 8, cornerHeight: 8, transform: nil))
    ctx.setFillColor(sky)
    ctx.fillPath()

    return ctx.makeImage()!
}

let args = CommandLine.arguments
guard args.count == 2 else {
    FileHandle.standardError.write(Data("usage: make_icon <output.iconset>\n".utf8))
    exit(2)
}
let out = URL(fileURLWithPath: args[1])
try FileManager.default.createDirectory(at: out, withIntermediateDirectories: true)
for base in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let name = "icon_\(base)x\(base)\(scale == 2 ? "@2x" : "").png"
        let dest = CGImageDestinationCreateWithURL(out.appendingPathComponent(name) as CFURL,
                                                   UTType.png.identifier as CFString, 1, nil)!
        CGImageDestinationAddImage(dest, draw(size: base * scale), nil)
        guard CGImageDestinationFinalize(dest) else { fatalError("could not write \(name)") }
    }
}
