import Security
import SwiftUI
import UIKit
import UniformTypeIdentifiers

// Share extension: copies the shared photos into the App Group outbox untouched (HEIC stays HEIC), then
// uploads each one to POST /v1/photos with a background URLSession. "Done" can be tapped at any time and
// the system finishes the transfers. The app is never opened.

private let maxAge: TimeInterval = 24 * 3600
// Leftovers younger than this may still be in flight from an earlier share
private let leftoverAge: TimeInterval = 120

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

  private let lock = NSLock()
  private var sent: [Int: Int64] = [:]
  private var expected: [Int: Int64] = [:]
  private var mine = Set<Int>()
  weak var model: ShareModel?

  lazy var session: URLSession = {
    let config = URLSessionConfiguration.background(withIdentifier: "\(Shared.appBundleId).share-uploads")
    config.sharedContainerIdentifier = Shared.appGroup
    // The hub takes one upload per device at a time
    config.httpMaximumConnectionsPerHost = 1
    config.isDiscretionary = false
    config.sessionSendsLaunchEvents = true
    return URLSession(configuration: config, delegate: self, delegateQueue: nil)
  }()

  /// The file name is `<Idempotency-Key>.<ext>`, so a retry of the same file reuses its key.
  func upload(_ file: URL, api: URL, token: String, counted: Bool) {
    var request = URLRequest(url: api.appendingPathComponent("v1/photos"))
    request.httpMethod = "POST"
    // Set per request: background sessions don't reliably keep Authorization from httpAdditionalHeaders
    request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
    request.setValue(mimeType(for: file), forHTTPHeaderField: "Content-Type")
    request.setValue(file.deletingPathExtension().lastPathComponent, forHTTPHeaderField: "Idempotency-Key")
    let task = session.uploadTask(with: request, fromFile: file)
    task.taskDescription = file.lastPathComponent
    if counted {
      lock.lock()
      mine.insert(task.taskIdentifier)
      expected[task.taskIdentifier] = (try? file.resourceValues(forKeys: [.fileSizeKey]).fileSize).map(Int64.init) ?? 0
      lock.unlock()
    }
    task.resume()
  }

  /// Names of files that already have a task in this session.
  func inFlight() async -> Set<String> {
    let tasks = await session.allTasks
    return Set(tasks.filter { $0.state == .running || $0.state == .suspended }.compactMap(\.taskDescription))
  }

  private func mimeType(for file: URL) -> String {
    UTType(filenameExtension: file.pathExtension)?.preferredMIMEType ?? "application/octet-stream"
  }

  func urlSession(_ session: URLSession, task: URLSessionTask, didSendBodyData bytesSent: Int64, totalBytesSent: Int64,
                  totalBytesExpectedToSend: Int64) {
    lock.lock()
    guard mine.contains(task.taskIdentifier) else { lock.unlock(); return }
    sent[task.taskIdentifier] = totalBytesSent
    if totalBytesExpectedToSend > 0 { expected[task.taskIdentifier] = totalBytesExpectedToSend }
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
    lock.lock()
    let counted = mine.remove(task.taskIdentifier) != nil
    if counted { sent[task.taskIdentifier] = expected[task.taskIdentifier] }
    lock.unlock()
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
    for file in staged { Uploader.shared.upload(file, api: api, token: token, counted: true) }
    // Earlier shares that never got through ride along, with their original keys
    for file in leftovers { Uploader.shared.upload(file, api: api, token: token, counted: false) }
  }

  /// Deletes outbox files older than a day; returns older leftovers that have no running upload.
  private func tidy(_ outbox: URL) async -> [URL] {
    let fm = FileManager.default
    let busy = await Uploader.shared.inFlight()
    let files = (try? fm.contentsOfDirectory(at: outbox, includingPropertiesForKeys: [.contentModificationDateKey])) ?? []
    var leftovers: [URL] = []
    for file in files {
      let age = Date().timeIntervalSince((try? file.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? Date())
      if age > maxAge {
        try? fm.removeItem(at: file)
      } else if age > leftoverAge, !busy.contains(file.lastPathComponent) {
        leftovers.append(file)
      }
    }
    return leftovers
  }

  /// Copies the original file (no decoding) to `outbox/<uuid>.<ext>`.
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
