// A targeted window screenshot, no foreground input or file output. A short-lived
// worker can reuse only a recent filter for the exact verified PID/window/frame.
import CoreGraphics
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

struct Target: Equatable {
    let pid: Int32; let id: UInt32; let frame: CGRect; let edge: Int; let limit: Int
    init?(_ args: [String]) {
        guard args.count == 8, let p = Int32(args[0]), let i = UInt32(args[1]),
              let x = Double(args[2]), let y = Double(args[3]), let w = Double(args[4]), let h = Double(args[5]),
              let e = Int(args[6]), let l = Int(args[7]), p > 0, i > 0,
              [x,y,w,h].allSatisfy({$0.isFinite}), w > 0, h > 0,
              (64...1600).contains(e), (4096...600000).contains(l) else { return nil }
        pid=p; id=i; frame=CGRect(x:x,y:y,width:w,height:h); edge=e; limit=l
    }
    func matches(_ r: CGRect) -> Bool {
        abs(r.minX-frame.minX)<=4 && abs(r.minY-frame.minY)<=4 && abs(r.width-frame.width)<=4 && abs(r.height-frame.height)<=4
    }
    func stillTarget() -> Bool {
        let rows=CGWindowListCopyWindowInfo([.optionIncludingWindow],id) as? [[String:Any]] ?? []
        return rows.contains {
            ($0[kCGWindowNumber as String] as? NSNumber)?.uint32Value == id &&
            ($0[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value == pid &&
            ($0[kCGWindowLayer as String] as? NSNumber)?.intValue == 0 &&
            (($0[kCGWindowBounds as String] as? NSDictionary).flatMap {
                CGRect(dictionaryRepresentation:$0 as CFDictionary)
            }.map(matches) ?? false)
        }
    }
}
struct Reply {
    var fields: [String: Any]
    var image: Data = Data()
    static func fail(_ code: String) -> Reply { Reply(fields:["error":code,"bytes":0]) }
}

@available(macOS 14.0, *)
final class Capturer {
    var cached: (Target, SCContentFilter, Date)?
    func capture(_ t: Target) async -> Reply {
        guard CGPreflightScreenCaptureAccess() else { cached=nil; return .fail("SCK_PERMISSION_UNAVAILABLE") }
        guard t.stillTarget() else { cached=nil; return .fail("SCK_TARGET_CHANGED") }
        do {
            let filter: SCContentFilter
            if let c=cached, c.0==t, Date().timeIntervalSince(c.2)<1 {
                filter=c.1
            } else {
                let content=try await SCShareableContent.excludingDesktopWindows(false,onScreenWindowsOnly:false)
                guard t.stillTarget() else { cached=nil; return .fail("SCK_TARGET_CHANGED") }
                guard let window=content.windows.first(where:{
                    $0.windowID==t.id && $0.owningApplication?.processID==t.pid && $0.windowLayer==0 && t.matches($0.frame)
                }) else { cached=nil; return .fail("SCK_WINDOW_NOT_SHAREABLE") }
                filter=SCContentFilter(desktopIndependentWindow:window); cached=(t,filter,Date())
            }
            let scale=min(CGFloat(filter.pointPixelScale),CGFloat(t.edge)/max(t.frame.width,t.frame.height))
            let config=SCStreamConfiguration()
            config.width=max(1,Int(t.frame.width*scale)); config.height=max(1,Int(t.frame.height*scale))
            config.showsCursor=false; config.ignoreShadowsSingleWindow=true
            let image=try await SCScreenshotManager.captureImage(contentFilter:filter,configuration:config)
            guard t.stillTarget() else { cached=nil; return .fail("SCK_TARGET_CHANGED") }
            guard image.width<=t.edge,image.height<=t.edge else { return .fail("SCK_INVALID_GEOMETRY") }
            for quality in [0.86,0.74,0.62] {
                let data=NSMutableData()
                guard let dest=CGImageDestinationCreateWithData(data as CFMutableData,UTType.jpeg.identifier as CFString,1,nil) else {return .fail("SCK_ENCODE_FAILED")}
                CGImageDestinationAddImage(dest,image,[kCGImageDestinationLossyCompressionQuality:quality] as CFDictionary)
                guard CGImageDestinationFinalize(dest) else {return .fail("SCK_ENCODE_FAILED")}
                if data.length<=t.limit && data.length>0 {
                    guard t.stillTarget() else {cached=nil;return .fail("SCK_TARGET_CHANGED")}
                    return Reply(fields:["width":image.width,"height":image.height,"bytes":data.length],image:data as Data)
                }
            }
            return .fail("SCK_TOO_LARGE")
        } catch {cached=nil;return .fail("SCK_CAPTURE_FAILED")}
    }
}
func emit(_ reply: Reply) {
    let header=(try? JSONSerialization.data(withJSONObject:reply.fields)) ?? Data("{\"error\":\"SCK_INVALID_RESPONSE\",\"bytes\":0}".utf8)
    let out=FileHandle.standardOutput;out.write(header);out.write(Data([10]));out.write(reply.image)
}
guard #available(macOS 14.0, *) else {emit(.fail("SCK_OS_UNSUPPORTED"));exit(0)}
let capturer=Capturer()
func run(_ args:[String]) {
    guard let t=Target(args) else {emit(.fail("SCK_INVALID_TARGET"));return}
    let semaphore=DispatchSemaphore(value:0)
    Task { emit(await capturer.capture(t));semaphore.signal() }
    if semaphore.wait(timeout:.now()+10) == .timedOut {exit(2)}
}
if CommandLine.arguments.dropFirst().first=="--serve" {
    while let line=readLine() {
        guard line.utf8.count<1024,let args=(try? JSONSerialization.jsonObject(with:Data(line.utf8))) as? [String] else {emit(.fail("SCK_INVALID_TARGET"));continue}
        run(args)
    }
} else {run(Array(CommandLine.arguments.dropFirst()))}
