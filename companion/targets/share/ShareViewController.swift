import Security
import SwiftUI
import UIKit
import UniformTypeIdentifiers

// Share extension: copies the shared photos into the App Group outbox untouched (HEIC stays HEIC), then
// uploads them to POST /v1/photos with a background URLSession, at most two at a time (UploadPacer.swift).
// "Done" can be tapped at any time: whatever hasn't started yet is handed to the system then, and it
// finishes the transfers. The app is never opened.

/// Reads what the app stored with expo-secure-store 58.0.3 (`keychainService: "athena"`): service
/// "athena:no-auth", account = the key's UTF-8 bytes. No access group in the query, so every group this
/// extension belongs to is searched, which includes the shared one.
enum SharedKeychain {
  static func read(_ key: String) -> String? {
    let query: [String: Any] = [
      kSecClass as String: kSecClassGenericPassword,
      kSecAttrService as String: "athena:no-auth",
      kSecAttrAccount as String: Data(key.utf8),
      kSecMatchLimit as String: kSecMatchLimitOne,
      kSecReturnData as String: true,
    ]
    var out: CFTypeRef?
    guard SecItemCopyMatching(query as CFDictionary, &out) == errSecSuccess, let data = out as? Data else { return nil }
    return String(data: data, encoding: .utf8)
  }
}

enum Shared {
  /// `<app bundle id>.ShareExtension` → `<app bundle id>`
  static var appBundleId: String {
    let id = Bundle.main.bundleIdentifier ?? ""
    return id.hasSuffix(".ShareExtension") ? String(id.dropLast(".ShareExtension".count)) : id
  }

  /// `group.<app bundle id>`, as in app.config.ts. Set `AthenaAppGroup` in Info.plist to override.
  static var appGroup: String {
    (Bundle.main.object(forInfoDictionaryKey: "AthenaAppGroup") as? String) ?? "group.\(appBundleId)"
  }

  static var outbox: URL? {
    guard let root = FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: appGroup) else { return nil }
    let dir = root.appendingPathComponent("outbox", isDirectory: true)
    try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    return dir
  }
}

@MainActor
final class ShareModel: ObservableObject {
  enum Phase: Equatable {
    case preparing
    case sending
    case done
    case notPaired
    case nothing
    case failed(String)
  }

  @Published var phase: Phase = .preparing
  @Published var total = 0
  @Published var finished = 0
  @Published var progress: Double = 0
}

/// Owns the background session. One per process: creating two sessions with the same identifier fails,
/// and the system may reuse an extension process for the next share.
final class Uploader: NSObject, URLSessionDataDelegate {
  static let shared = Uploader()
  /// Two in flight keeps the line busy while one is being stored, without leaning on the hub's queue.
  static let maxInFlight = 2

  private let lock = NSLock()
  // Progress of this share's files, by file name
  private var sent: [String: Int64] = [:]
  private var expected: [String: Int64] = [:]
  private var mine = Set<String>()
  private var pacer = UploadPacer(limit: Uploader.maxInFlight)
  private var api: URL?
  private var token: String?
  weak var model: ShareModel?

  lazy var session: URLSession = {
    let config = URLSessionConfiguration.background(withIdentifier: "\(Shared.appBundleId).share-uploads")
    config.sharedContainerIdentifier = Shared.appGroup
    // Not enough on its own (HTTP/2 multiplexes requests on one connection): UploadPacer caps the tasks
    config.httpMaximumConnectionsPerHost = 1
    config.isDiscretionary = false
    config.sessionSendsLaunchEvents = true
    return URLSession(configuration: config, delegate: self, delegateQueue: nil)
  }()

  /// Queues files and starts as many as the cap allows; the rest start as earlier ones finish.
  func send(_ files: [URL], api: URL, token: String, counted: Bool) {
    lock.lock()
    self.api = api
    self.token = token
    if counted {
      // A reused process: forget the finished files of an earlier share so they don't skew the progress
      sent = sent.filter { mine.contains($0.key) }
      expected = expected.filter { mine.contains($0.key) }
      for file in files {
        mine.insert(file.lastPathComponent)
        sent[file.lastPathComponent] = 0
        expected[file.lastPathComponent] = (try? file.resourceValues(forKeys: [.fileSizeKey]).fileSize).map(Int64.init) ?? 0
      }
    }
    let start = pacer.add(files.map { UploadJob(file: $0, counted: counted) })
    lock.unlock()
    start.forEach(begin)
  }

  /// The extension is closing: give everything still waiting to the background session now, since this
  /// process won't be around to start it later.
  func handOff() {
    lock.lock()
    let jobs = pacer.takeAll()
    lock.unlock()
    jobs.forEach(begin)
  }

  /// The file name is `<Idempotency-Key>.<ext>`, so a retry of the same file reuses its key.
  private func begin(_ job: UploadJob) {
    lock.lock()
    let api = self.api
    let token = self.token
    lock.unlock()
    guard let api, let token else { return }
    var request = URLRequest(url: api.appendingPathComponent("v1/photos"))
    request.httpMethod = "POST"
    // Set per request: background sessions don't reliably keep Authorization from httpAdditionalHeaders
    request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
    request.setValue(mimeType(for: job.file), forHTTPHeaderField: "Content-Type")
    request.setValue(job.file.deletingPathExtension().lastPathComponent, forHTTPHeaderField: "Idempotency-Key")
    let task = session.uploadTask(with: request, fromFile: job.file)
    task.taskDescription = job.name
    task.resume()
  }

  /// Names of outbox files that are being sent or waiting to be: tasks already in the background session
  /// (perhaps from an earlier share, and then counted against the cap) plus this process's queue.
  func busy() async -> Set<String> {
    let tasks = await session.allTasks
    let running = Set(tasks.filter { $0.state == .running || $0.state == .suspended }.compactMap(\.taskDescription))
    return lock.withLock {
      pacer.adopt(running)
      return pacer.busy
    }
  }

  private func mimeType(for file: URL) -> String {
    UTType(filenameExtension: file.pathExtension)?.preferredMIMEType ?? "application/octet-stream"
  }

  func urlSession(_ session: URLSession, task: URLSessionTask, didSendBodyData bytesSent: Int64, totalBytesSent: Int64,
                  totalBytesExpectedToSend: Int64) {
    guard let name = task.taskDescription else { return }
    lock.lock()
    guard mine.contains(name) else { lock.unlock(); return }
    sent[name] = totalBytesSent
    if totalBytesExpectedToSend > 0 { expected[name] = totalBytesExpectedToSend }
    let done = sent.values.reduce(0, +)
    let all = expected.values.reduce(0, +)
    lock.unlock()
    let fraction = all > 0 ? Double(done) / Double(all) : 0
    Task { @MainActor in self.model?.progress = min(fraction, 1) }
  }

  func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
    let status = (task.response as? HTTPURLResponse)?.statusCode ?? 0
    let file = task.taskDescription.flatMap { name in Shared.outbox?.appendingPathComponent(name) }
    let retryable = error != nil || status == 0 || status == 429 || status >= 500
    if !retryable, let file {
      // Sent (2xx), or it can never succeed (400/413/415/422, or the token is gone)
      try? FileManager.default.removeItem(at: file)
    }
    let name = task.taskDescription ?? ""
    lock.lock()
    let counted = mine.remove(name) != nil
    if counted { sent[name] = expected[name] }
    let next = pacer.finished(name)
    lock.unlock()
    next.forEach(begin)
    guard counted else { return }
    let message: String? = switch status {
    case 200..<300: nil
    case 401: "This phone was unpaired. Open athena to pair again."
    case 429: "The frame is busy or you've hit today's limit. athena will try again next time you share."
    case 413, 415, 422: "One photo couldn't be used."
    default: error == nil ? "Couldn't send (\(status)). athena will try again next time you share." :
      "No connection. athena will try again next time you share."
    }
    Task { @MainActor in
      guard let model = self.model else { return }
      model.finished += 1
      if let message, model.phase != .notPaired { model.phase = .failed(message) }
      if model.finished >= model.total, model.phase == .sending { model.phase = .done }
    }
  }

  func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
    // Response bodies aren't needed; the status says enough
  }
}

class ShareViewController: UIViewController {
  private let model = ShareModel()

  override func viewDidLoad() {
    super.viewDidLoad()
    // A swipe-down would cancel the extension mid-copy; Done is the way out
    isModalInPresentation = true
    let host = UIHostingController(rootView: ShareView(model: model) { [weak self] in
      Uploader.shared.handOff()
      self?.extensionContext?.completeRequest(returningItems: nil)
    })
    addChild(host)
    host.view.translatesAutoresizingMaskIntoConstraints = false
    view.addSubview(host.view)
    NSLayoutConstraint.activate([
      host.view.topAnchor.constraint(equalTo: view.topAnchor),
      host.view.bottomAnchor.constraint(equalTo: view.bottomAnchor),
      host.view.leadingAnchor.constraint(equalTo: view.leadingAnchor),
      host.view.trailingAnchor.constraint(equalTo: view.trailingAnchor),
    ])
    host.didMove(toParent: self)
    Uploader.shared.model = model
    Task { await start() }
  }

  private func start() async {
    guard let token = SharedKeychain.read("deviceToken"), !token.isEmpty,
          let apiString = SharedKeychain.read("apiBase"), let api = URL(string: apiString), api.scheme == "https",
          let outbox = Shared.outbox
    else {
      model.phase = .notPaired
      return
    }
    let leftovers = await tidy(outbox)
    let providers = (extensionContext?.inputItems as? [NSExtensionItem] ?? [])
      .flatMap { $0.attachments ?? [] }
      .filter { $0.hasItemConformingToTypeIdentifier(UTType.image.identifier) }
    var staged: [URL] = []
    for provider in providers.prefix(20) {
      if let file = await stage(provider, into: outbox) { staged.append(file) }
    }
    if staged.isEmpty {
      model.phase = .nothing
      return
    }
    model.total = staged.count
    model.phase = .sending
    Uploader.shared.send(staged, api: api, token: token, counted: true)
    // Earlier shares that never got through follow, with their original keys
    Uploader.shared.send(leftovers, api: api, token: token, counted: false)
  }

  /// Deletes outbox files older than a day; returns older leftovers that aren't being sent. Files that are
  /// being sent (or waiting their turn) are never touched, whatever their age.
  private func tidy(_ outbox: URL) async -> [URL] {
    let fm = FileManager.default
    let busy = await Uploader.shared.busy()
    let files = (try? fm.contentsOfDirectory(at: outbox, includingPropertiesForKeys: [.contentModificationDateKey])) ?? []
    var leftovers: [URL] = []
    for file in files {
      let modified = (try? file.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? Date()
      switch OutboxPolicy.action(age: Date().timeIntervalSince(modified), busy: busy.contains(file.lastPathComponent)) {
      case .delete: try? fm.removeItem(at: file)
      case .resend: leftovers.append(file)
      case .keep: break
      }
    }
    return leftovers
  }

  /// Copies the original file (no decoding) to `outbox/<uuid>.<ext>`, dated now: copyItem keeps the
  /// source's modification date, and tidy() and the app judge an outbox file's age by it, so a photo taken
  /// last week would otherwise look a week old and could be deleted before it was sent.
  private func stage(_ provider: NSItemProvider, into outbox: URL) async -> URL? {
    // Prefer the most specific image type offered (public.heic over public.image)
    let type = provider.registeredTypeIdentifiers.first { UTType($0)?.conforms(to: .image) == true } ?? UTType.image.identifier
    let key = UUID().uuidString.lowercased()
    return await withCheckedContinuation { (done: CheckedContinuation<URL?, Never>) in
      _ = provider.loadFileRepresentation(forTypeIdentifier: type) { url, _ in
        if let url {
          let ext = url.pathExtension.isEmpty ? (UTType(type)?.preferredFilenameExtension ?? "jpg") : url.pathExtension
          let dest = outbox.appendingPathComponent("\(key).\(ext.lowercased())")
          do {
            try FileManager.default.copyItem(at: url, to: dest)
            try? FileManager.default.setAttributes([.modificationDate: Date()], ofItemAtPath: dest.path)
            done.resume(returning: dest)
          } catch {
            done.resume(returning: nil)
          }
          return
        }
        // Some apps only offer the bytes (or a UIImage), not a file
        _ = provider.loadDataRepresentation(forTypeIdentifier: type) { data, _ in
          guard let data else {
            done.resume(returning: nil)
            return
          }
          let ext = UTType(type)?.preferredFilenameExtension ?? "jpg"
          let dest = outbox.appendingPathComponent("\(key).\(ext)")
          done.resume(returning: (try? data.write(to: dest)) != nil ? dest : nil)
        }
      }
    }
  }
}

struct ShareView: View {
  @ObservedObject var model: ShareModel
  let close: () -> Void

  var body: some View {
    NavigationStack {
      VStack(spacing: 20) {
        Spacer()
        switch model.phase {
        case .preparing:
          ProgressView()
          Text("Getting your photos ready…")
        case .sending:
          ProgressView(value: model.progress)
          Text(model.total == 1 ? "Sending 1 photo…" : "Sending \(model.total) photos…").font(.headline)
          Text("You can tap Done: they'll keep sending.").font(.footnote).foregroundColor(.secondary)
        case .done:
          Text("On the frame").font(.title2.bold())
          Text(model.total == 1 ? "Your photo was sent." : "Your \(model.total) photos were sent.").foregroundColor(.secondary)
        case .notPaired:
          Text("Open athena to pair first").font(.headline)
          Text("Pair this phone with the frame in the athena app, then share again.")
            .font(.footnote).foregroundColor(.secondary).multilineTextAlignment(.center)
        case .nothing:
          Text("No photos to send").font(.headline)
        case let .failed(message):
          Text("Not everything was sent").font(.headline)
          Text(message).font(.footnote).foregroundColor(.secondary).multilineTextAlignment(.center)
        }
        Spacer()
      }
      .padding(24)
      .navigationTitle("athena")
      .navigationBarTitleDisplayMode(.inline)
      .toolbar {
        ToolbarItem(placement: .confirmationAction) {
          // Closing while photos are still being copied would lose them
          Button("Done", action: close).disabled(model.phase == .preparing)
        }
      }
    }
  }
}
