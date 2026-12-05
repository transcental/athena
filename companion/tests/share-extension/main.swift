import Foundation

// Tests for targets/share/UploadPacer.swift, run on macOS with `npm run test:share` (no XCTest needed).

var failures = 0
var count = 0

func check(_ condition: @autoclosure () -> Bool, _ message: String, line: Int = #line) {
  count += 1
  if !condition() {
    failures += 1
    print("FAIL line \(line): \(message)")
  }
}

func job(_ name: String, counted: Bool = true) -> UploadJob {
  UploadJob(file: URL(fileURLWithPath: "/outbox/\(name).heic"), counted: counted)
}

func names(_ jobs: [UploadJob]) -> [String] { jobs.map { $0.file.deletingPathExtension().lastPathComponent } }

// A share of 20 photos starts two, never more, and the next one starts only when one finishes
do {
  var pacer = UploadPacer(limit: 2)
  let all = (1...20).map { job("p\($0)") }
  let first = pacer.add(all)
  check(names(first) == ["p1", "p2"], "starts only two: \(names(first))")
  check(pacer.inFlight.count == 2, "two in flight")
  check(pacer.pending.count == 18, "eighteen waiting")
  var started = first.count
  var maxInFlight = pacer.inFlight.count
  var order = names(first)
  var queue = names(first)
  while let done = queue.first {
    queue.removeFirst()
    let next = pacer.finished("\(done).heic")
    check(next.count <= 1, "one finished, at most one started")
    started += next.count
    order += names(next)
    queue += names(next)
    maxInFlight = max(maxInFlight, pacer.inFlight.count)
  }
  check(started == 20, "all twenty started: \(started)")
  check(maxInFlight == 2, "never more than two in flight: \(maxInFlight)")
  check(order == (1...20).map { "p\($0)" }, "in the order shared")
  check(pacer.busy.isEmpty, "nothing left")
}

// Leftovers from earlier shares queue behind this share's photos; a file is never queued twice
do {
  var pacer = UploadPacer(limit: 2)
  _ = pacer.add([job("a"), job("b"), job("c")])
  let again = pacer.add([job("c", counted: false), job("a", counted: false), job("old", counted: false)])
  check(again.isEmpty, "nothing more starts while two are in flight")
  check(names(pacer.pending) == ["c", "old"], "duplicates skipped: \(names(pacer.pending))")
  check(pacer.pending.first?.counted == true, "the original job is kept")
}

// Uploads already running in the background session (an earlier share) count against the cap
do {
  var pacer = UploadPacer(limit: 2)
  pacer.adopt(["x.heic", "y.heic"])
  check(pacer.add([job("new")]).isEmpty, "waits for the earlier uploads")
  check(pacer.busy == ["x.heic", "y.heic", "new.heic"], "busy covers both")
  check(names(pacer.finished("x.heic")) == ["new"], "starts when an earlier one ends")
  // A finish for something we never knew about only frees capacity
  check(pacer.finished("stranger.heic").isEmpty, "unknown names are harmless")
}

// Adopting a file that was waiting here moves it to in flight instead of starting it twice
do {
  var pacer = UploadPacer(limit: 1)
  _ = pacer.add([job("a"), job("b")])
  pacer.adopt(["b.heic"])
  check(pacer.pending.isEmpty, "b no longer waiting")
  check(pacer.finished("a.heic").isEmpty, "b is not started again")
}

// Done: everything waiting is handed over at once and counted as in flight
do {
  var pacer = UploadPacer(limit: 2)
  _ = pacer.add((1...5).map { job("p\($0)") })
  let rest = pacer.takeAll()
  check(names(rest) == ["p3", "p4", "p5"], "hands over the waiting ones: \(names(rest))")
  check(pacer.pending.isEmpty, "nothing waiting")
  check(pacer.finished("p1.heic").isEmpty, "nothing started twice after hand-off")
  check(pacer.busy.count == 4, "the rest still count as busy")
}

// Outbox tidying: age decides, but a busy file is never deleted or sent twice
do {
  let day = OutboxPolicy.maxAge
  check(OutboxPolicy.action(age: 5, busy: false) == .keep, "fresh file kept")
  check(OutboxPolicy.action(age: OutboxPolicy.leftoverAge + 1, busy: false) == .resend, "leftover re-sent")
  check(OutboxPolicy.action(age: day + 1, busy: false) == .delete, "old file deleted")
  check(OutboxPolicy.action(age: day + 1, busy: true) == .keep, "busy old file kept")
  check(OutboxPolicy.action(age: OutboxPolicy.leftoverAge + 1, busy: true) == .keep, "busy leftover not doubled")
}

// Staging dates the copy now, so an old photo isn't mistaken for an old leftover (mirrors stage())
do {
  let dir = FileManager.default.temporaryDirectory.appendingPathComponent("athena-share-test-\(UUID().uuidString)")
  try! FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
  defer { try? FileManager.default.removeItem(at: dir) }
  let source = dir.appendingPathComponent("IMG_0001.HEIC")
  try! Data([1, 2, 3]).write(to: source)
  let lastWeek = Date().addingTimeInterval(-7 * 24 * 3600)
  try! FileManager.default.setAttributes([.modificationDate: lastWeek], ofItemAtPath: source.path)
  let dest = dir.appendingPathComponent("key.heic")
  try! FileManager.default.copyItem(at: source, to: dest)
  func age(_ url: URL) -> TimeInterval {
    let date = (try? FileManager.default.attributesOfItem(atPath: url.path)[.modificationDate] as? Date) ?? Date()
    return Date().timeIntervalSince(date)
  }
  check(OutboxPolicy.action(age: age(dest), busy: false) == .delete, "copyItem alone keeps the old date (the bug)")
  try! FileManager.default.setAttributes([.modificationDate: Date()], ofItemAtPath: dest.path)
  check(OutboxPolicy.action(age: age(dest), busy: false) == .keep, "dated now, it is kept")
}

print("\(count - failures)/\(count) checks passed")
exit(failures == 0 ? 0 : 1)
