import Foundation

// Foundation only (no UIKit), so it also builds and runs on macOS for tests:
// `npm run test:share` compiles this file with tests/share-extension/main.swift.

/// One outbox file to POST. The file name is `<Idempotency-Key>.<ext>`.
struct UploadJob: Equatable {
  let file: URL
  /// Counted in this share's progress and result (leftovers from earlier shares aren't).
  let counted: Bool

  var name: String { file.lastPathComponent }
}

/// Keeps at most `limit` uploads in flight and starts the next one when one finishes.
///
/// `httpMaximumConnectionsPerHost = 1` limits connections, not requests: over HTTP/2 every queued task is
/// multiplexed on that one connection, so queueing all of a share at once sends them all at once, and the
/// hub takes one upload per device at a time. Not thread-safe: the owner holds a lock.
struct UploadPacer {
  let limit: Int
  private(set) var pending: [UploadJob] = []
  private(set) var inFlight = Set<String>()

  init(limit: Int) {
    precondition(limit > 0)
    self.limit = limit
  }

  /// Every file that is waiting or being sent.
  var busy: Set<String> { inFlight.union(pending.map(\.name)) }

  /// Queues jobs (skipping files that are already busy) and returns the ones to start now.
  mutating func add(_ jobs: [UploadJob]) -> [UploadJob] {
    var seen = busy
    for job in jobs where !seen.contains(job.name) {
      seen.insert(job.name)
      pending.append(job)
    }
    return startable()
  }

  /// Counts uploads that are already running in the background session (from an earlier share) against
  /// the limit, so they aren't doubled up on.
  mutating func adopt(_ names: Set<String>) {
    inFlight.formUnion(names)
    pending.removeAll { names.contains($0.name) }
  }

  /// An upload ended (sent or not). Returns the jobs to start in its place.
  mutating func finished(_ name: String) -> [UploadJob] {
    inFlight.remove(name)
    return startable()
  }

  /// Hands every waiting job over at once, for when the extension is about to go away: the background
  /// session finishes them without us, and the hub queues a device's concurrent uploads for a while. Any
  /// that it still turns away (429) stay in the outbox and go again with the next share.
  mutating func takeAll() -> [UploadJob] {
    let jobs = pending
    pending.removeAll()
    inFlight.formUnion(jobs.map(\.name))
    return jobs
  }

  private mutating func startable() -> [UploadJob] {
    var out: [UploadJob] = []
    while inFlight.count < limit, !pending.isEmpty {
      let job = pending.removeFirst()
      inFlight.insert(job.name)
      out.append(job)
    }
    return out
  }
}

/// What to do with a file found in the outbox when a share starts.
enum OutboxPolicy {
  enum Action: Equatable {
    /// Leave it: it's being sent, or so new it may still be in flight from a share in another process.
    case keep
    /// An earlier share didn't get it through: send it again (same key).
    case resend
    /// Too old to be welcome on the frame now.
    case delete
  }

  static let maxAge: TimeInterval = 24 * 3600
  /// Leftovers younger than this may still be in flight from an earlier share.
  static let leftoverAge: TimeInterval = 120

  /// `age` is from the file's modification date, which `stage` sets to the staging time.
  static func action(age: TimeInterval, busy: Bool) -> Action {
    if busy { return .keep }
    if age > maxAge { return .delete }
    if age > leftoverAge { return .resend }
    return .keep
  }
}
