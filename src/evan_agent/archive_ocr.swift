// macOS 本机识别扫描页。仅向调用进程输出文字，不使用网络。
import AppKit
import PDFKit
import Vision

let path = CommandLine.arguments[1]
guard let pdf = PDFDocument(url: URL(fileURLWithPath: path)) else { exit(1) }
if CommandLine.arguments.dropFirst(2).first == "--text" {
    guard !pdf.isLocked || pdf.unlock(withPassword: ""), pdf.pageCount <= 300 else { exit(1) }
    let pages = (0..<pdf.pageCount).map { pdf.page(at:$0)?.string ?? "" }
    FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject:pages))
    exit(0)
}
var result: [String:String] = [:]
for number in CommandLine.arguments.dropFirst(2) {
    try autoreleasepool {
        guard let n = Int(number), let page = pdf.page(at:n-1) else { return }
        let bounds = page.bounds(for:.cropBox)
        let scale = 2200 / max(bounds.width, bounds.height)
        let thumb = page.thumbnail(of:NSSize(width:bounds.width*scale, height:bounds.height*scale), for:.cropBox)
        guard let image = thumb.cgImage(forProposedRect:nil,context:nil,hints:nil) else { return }
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["zh-Hans","en-US"]
        try VNImageRequestHandler(cgImage:image).perform([request])
        result[number] = (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }.joined(separator:"\n")
    }
}
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject:result))
