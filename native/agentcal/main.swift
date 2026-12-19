// agentcal: reads and writes the Mac's calendar store (EventKit) for the agent.
//
// Usage: agentcal <command>   (arguments as a JSON object on stdin, result as JSON on stdout)
//   access      -> {"access": "full"|"denied"|"notDetermined"|"writeOnly"|"restricted"}
//   request     -> asks macOS for calendar access (shows the system prompt once), then as `access`
//   calendars   -> {"calendars": [...], "default": id}
//   events      {from, to, calendars?: [id], query?}        -> {"events": [...]}
//   create      {title, start, end, allDay?, location?, notes?, calendar?}  -> {"event": {...}}
//   update      {id, occurrence?, span?: "this"|"future", title?, start?, end?, allDay?, location?, notes?, calendar?}
//   delete      {id, occurrence?, span?}
//
// Accounts added in System Settings → Internet Accounts (Google, iCloud, Exchange) show up
// here. Every change is saved to the local store first and macOS syncs it with the server
// when the Mac is online, so changes made offline are kept and uploaded later.
//
// Dates: "2026-12-17T14:00" (local time), with an offset, or "2026-12-17" for all-day.
// Errors: {"error": "...", "access"?: ...} and exit status 1 (2 when access is missing).

import EventKit
import Foundation

// MARK: - Own the calendar permission
// macOS asks the "responsible" app for calendar access: normally whatever launched this tool
// (Terminal, the MacMiniAgent app, …). Re-launching ourselves with responsibility disclaimed
// makes this tool the one macOS asks about, so the grant is the same whoever starts it.

typealias DisclaimFn = @convention(c) (UnsafeMutablePointer<posix_spawnattr_t?>, Int32) -> Int32

func runDisclaimedIfNeeded() {
    let env = ProcessInfo.processInfo.environment
    guard env["AGENTCAL_DISCLAIMED"] == nil,
          let sym = dlsym(UnsafeMutableRawPointer(bitPattern: -2), "responsibility_spawnattrs_setdisclaim"),
          let path = Bundle.main.executablePath else { return }
    let disclaim = unsafeBitCast(sym, to: DisclaimFn.self)
    var attr: posix_spawnattr_t?
    posix_spawnattr_init(&attr)
    defer { posix_spawnattr_destroy(&attr) }
    guard disclaim(&attr, 1) == 0 else { return }

    let args = CommandLine.arguments
    var argv: [UnsafeMutablePointer<CChar>?] = args.map { strdup($0) } + [nil]
    let envStrings: [String] = env.map { "\($0.key)=\($0.value)" } + ["AGENTCAL_DISCLAIMED=1"]
    var envp: [UnsafeMutablePointer<CChar>?] = envStrings.map { strdup($0) } + [nil]
    defer { (argv + envp).forEach { free($0) } }

    var pid: pid_t = 0
    guard posix_spawn(&pid, path, nil, &attr, &argv, &envp) == 0 else { return }
    var status: Int32 = 0
    while waitpid(pid, &status, 0) == -1 && errno == EINTR {}
    exit((status & 0x7f) == 0 ? (status >> 8) & 0xff : 1)
}

// MARK: - JSON in / out

func emit(_ obj: Any, code: Int32 = 0) -> Never {
    let data = (try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])) ?? Data("{}".utf8)
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data("\n".utf8))
    exit(code)
}

func fail(_ message: String, code: Int32 = 1, extra: [String: Any] = [:]) -> Never {
    emit(extra.merging(["error": message]) { $1 }, code: code)
}

func readArgs() -> [String: Any] {
    let data = FileHandle.standardInput.readDataToEndOfFile()
    if data.isEmpty { return [:] }
    guard let obj = try? JSONSerialization.jsonObject(with: data), let dict = obj as? [String: Any] else {
        fail("Arguments must be a JSON object on stdin.")
    }
    return dict
}

// MARK: - Dates

let isoOut: ISO8601DateFormatter = {
    let f = ISO8601DateFormatter()
    f.timeZone = .current
    f.formatOptions = [.withInternetDateTime]
    return f
}()

func localFormatter(_ format: String) -> DateFormatter {
    let f = DateFormatter()
    f.locale = Locale(identifier: "en_US_POSIX")
    f.timeZone = .current
    f.dateFormat = format
    return f
}

let dayFormat = localFormatter("yyyy-MM-dd")
let localFormats = ["yyyy-MM-dd'T'HH:mm:ss", "yyyy-MM-dd'T'HH:mm", "yyyy-MM-dd HH:mm:ss", "yyyy-MM-dd HH:mm"].map(localFormatter)

func parseDate(_ value: Any?, field: String) -> Date? {
    guard let s = (value as? String)?.trimmingCharacters(in: .whitespaces), !s.isEmpty else { return nil }
    for opts: ISO8601DateFormatter.Options in [[.withInternetDateTime, .withFractionalSeconds], [.withInternetDateTime]] {
        let f = ISO8601DateFormatter()
        f.formatOptions = opts
        if let d = f.date(from: s) { return d }
    }
    for f in localFormats { if let d = f.date(from: s) { return d } }
    if let d = dayFormat.date(from: s) { return d }
    fail("\(field) \(s.debugDescription) is not a date. Use 2026-12-17T14:00 or 2026-12-17.")
}

func isDateOnly(_ value: Any?) -> Bool {
    guard let s = value as? String else { return false }
    return s.count == 10 && dayFormat.date(from: s) != nil
}

let calendarMath = Calendar.current

// MARK: - Store

let store = EKEventStore()

func accessName() -> String {
    switch EKEventStore.authorizationStatus(for: .event) {
    case .fullAccess: return "full"
    case .writeOnly: return "writeOnly"
    case .denied: return "denied"
    case .restricted: return "restricted"
    case .notDetermined: return "notDetermined"
    @unknown default: return "unknown"
    }
}

func requireAccess() {
    let a = accessName()
    guard a == "full" else {
        let hint = a == "notDetermined"
            ? "Calendar access hasn't been granted yet."
            : "Calendar access is off. Turn it on in System Settings → Privacy & Security → Calendars."
        fail(hint, code: 2, extra: ["access": a])
    }
}

func hex(_ cg: CGColor?) -> String {
    guard let c = cg?.converted(to: CGColorSpace(name: CGColorSpace.sRGB)!, intent: .defaultIntent, options: nil),
          let comps = c.components, comps.count >= 3 else { return "#8E8E93" }
    return String(format: "#%02X%02X%02X", Int(comps[0] * 255), Int(comps[1] * 255), Int(comps[2] * 255))
}

func sourceKind(_ s: EKSource?) -> String {
    guard let s else { return "other" }
    let title = s.title.lowercased()
    if title.contains("gmail") || title.contains("google") { return "google" }
    switch s.sourceType {
    case .local: return "local"
    case .exchange: return "exchange"
    case .calDAV: return title.contains("icloud") ? "icloud" : "caldav"
    case .subscribed: return "subscribed"
    case .birthdays: return "birthdays"
    default: return "other"
    }
}

func calendarJSON(_ c: EKCalendar) -> [String: Any] {
    ["id": c.calendarIdentifier, "title": c.title, "color": hex(c.cgColor),
     "source": c.source?.title ?? "", "kind": sourceKind(c.source),
     "writable": c.allowsContentModifications]
}

func eventJSON(_ e: EKEvent) -> [String: Any] {
    var out: [String: Any] = [
        "id": e.eventIdentifier ?? "", "title": e.title ?? "",
        "allDay": e.isAllDay, "calendar": e.calendar?.calendarIdentifier ?? "",
        "recurring": e.hasRecurrenceRules,
        "editable": e.calendar?.allowsContentModifications ?? false,
        "occurrence": isoOut.string(from: e.occurrenceDate ?? e.startDate),
    ]
    if e.isAllDay {
        out["start"] = dayFormat.string(from: e.startDate)
        // EventKit ends all-day events at 23:59:59 (or midnight) of the last day: report that day.
        out["end"] = dayFormat.string(from: e.endDate.addingTimeInterval(-1))
    } else {
        out["start"] = isoOut.string(from: e.startDate)
        out["end"] = isoOut.string(from: e.endDate)
    }
    if let l = e.location, !l.isEmpty { out["location"] = l }
    if let n = e.notes, !n.isEmpty { out["notes"] = n }
    if let u = e.url { out["url"] = u.absoluteString }
    let people = (e.attendees ?? []).compactMap { $0.name ?? $0.url.absoluteString.replacingOccurrences(of: "mailto:", with: "") }
    if !people.isEmpty { out["attendees"] = people }
    if let o = e.organizer, let n = o.name { out["organizer"] = n }
    return out
}

func findCalendar(_ value: Any?) -> EKCalendar? {
    guard let s = (value as? String)?.trimmingCharacters(in: .whitespaces), !s.isEmpty else { return nil }
    let cals = store.calendars(for: .event)
    if let c = cals.first(where: { $0.calendarIdentifier == s }) { return c }
    let named = cals.filter { $0.title.caseInsensitiveCompare(s) == .orderedSame }
    if let c = named.first(where: { $0.allowsContentModifications }) ?? named.first { return c }
    let names = cals.filter { $0.allowsContentModifications }.map { $0.title }
    fail("No calendar named \(s.debugDescription). Writable calendars: \(names.joined(separator: ", ")).")
}

/// The event, or for a repeating event the one occurrence starting at `occurrence`.
func findEvent(_ args: [String: Any]) -> EKEvent {
    guard let id = args["id"] as? String, !id.isEmpty else { fail("id is required.") }
    guard let first = store.event(withIdentifier: id) else {
        fail("No event with that id. It may have been deleted or changed by a sync; list events again.")
    }
    guard first.hasRecurrenceRules, let when = parseDate(args["occurrence"], field: "occurrence") else { return first }
    let pred = store.predicateForEvents(withStart: when.addingTimeInterval(-86400), end: when.addingTimeInterval(86400), calendars: [first.calendar])
    let match = store.events(matching: pred).filter { $0.eventIdentifier == id }
        .min { abs(($0.occurrenceDate ?? $0.startDate).timeIntervalSince(when)) < abs(($1.occurrenceDate ?? $1.startDate).timeIntervalSince(when)) }
    return match ?? first
}

/// Sets start/end (and all-day) from the arguments, keeping the duration when only start moves.
func applyTimes(_ e: EKEvent, _ args: [String: Any], creating: Bool) {
    let allDay = (args["allDay"] as? Bool) ?? (creating ? isDateOnly(args["start"]) : e.isAllDay)
    let oldDuration = creating ? 3600 : e.endDate.timeIntervalSince(e.startDate)
    var start = parseDate(args["start"], field: "start") ?? (creating ? nil : e.startDate)
    var end = parseDate(args["end"], field: "end")
    guard var s = start else { fail("start is required.") }
    if allDay {
        s = calendarMath.startOfDay(for: s)
        let lastDay = end.map { calendarMath.startOfDay(for: $0) } ?? (args["start"] != nil || creating ? s : calendarMath.startOfDay(for: e.endDate.addingTimeInterval(-1)))
        start = s
        end = max(lastDay, s)
    } else {
        end = end ?? s.addingTimeInterval(args["start"] != nil || creating ? (e.isAllDay && !creating ? 3600 : oldDuration) : oldDuration)
        if end! <= s { fail("end must be after start.") }
    }
    e.isAllDay = allDay
    e.startDate = start
    e.endDate = end
}

func applyText(_ e: EKEvent, _ args: [String: Any]) {
    if let t = args["title"] as? String { e.title = t }
    if let l = args["location"] as? String { e.location = l.isEmpty ? nil : l }
    if let n = args["notes"] as? String { e.notes = n.isEmpty ? nil : n }
}

func span(_ args: [String: Any]) -> EKSpan {
    (args["span"] as? String) == "future" ? .futureEvents : .thisEvent
}

// MARK: - Commands

runDisclaimedIfNeeded()

let command = CommandLine.arguments.dropFirst().first ?? ""
let args = readArgs()

switch command {
case "access":
    emit(["access": accessName()])

case "request":
    if accessName() == "notDetermined" {
        let done = DispatchSemaphore(value: 0)
        store.requestFullAccessToEvents { _, _ in done.signal() }
        _ = done.wait(timeout: .now() + 300)
    }
    emit(["access": accessName()])

case "calendars":
    requireAccess()
    let cals = store.calendars(for: .event).sorted {
        ($0.source?.title ?? "", $0.title) < ($1.source?.title ?? "", $1.title)
    }
    emit(["calendars": cals.map(calendarJSON), "default": store.defaultCalendarForNewEvents?.calendarIdentifier ?? ""])

case "events":
    requireAccess()
    store.refreshSourcesIfNecessary()   // ask macOS to pull server changes; harmless offline
    guard let from = parseDate(args["from"], field: "from"), let to = parseDate(args["to"], field: "to") else {
        fail("from and to are required.")
    }
    if to <= from { fail("to must be after from.") }
    var cals: [EKCalendar]? = nil
    if let ids = args["calendars"] as? [String], !ids.isEmpty {
        cals = store.calendars(for: .event).filter { ids.contains($0.calendarIdentifier) }
        if cals!.isEmpty { emit(["events": []]) }
    }
    var events = store.events(matching: store.predicateForEvents(withStart: from, end: to, calendars: cals))
    if let q = (args["query"] as? String)?.lowercased(), !q.isEmpty {
        events = events.filter { e in
            [e.title, e.location, e.notes].contains { ($0 ?? "").lowercased().contains(q) }
        }
    }
    events.sort { ($0.startDate, $0.title ?? "") < ($1.startDate, $1.title ?? "") }
    emit(["events": events.map(eventJSON)])

case "create":
    requireAccess()
    guard let title = (args["title"] as? String)?.trimmingCharacters(in: .whitespaces), !title.isEmpty else {
        fail("title is required.")
    }
    let e = EKEvent(eventStore: store)
    e.calendar = findCalendar(args["calendar"]) ?? store.defaultCalendarForNewEvents
    guard e.calendar != nil else { fail("There is no calendar to add events to.") }
    if !e.calendar.allowsContentModifications { fail("The calendar \(e.calendar.title.debugDescription) is read-only.") }
    applyText(e, args)
    e.title = title
    applyTimes(e, args, creating: true)
    do { try store.save(e, span: .thisEvent, commit: true) } catch { fail("Could not save: \(error.localizedDescription)") }
    emit(["event": eventJSON(e)])

case "update":
    requireAccess()
    let e = findEvent(args)
    if !(e.calendar?.allowsContentModifications ?? false) { fail("That event's calendar is read-only.") }
    if let c = findCalendar(args["calendar"]) {
        if !c.allowsContentModifications { fail("The calendar \(c.title.debugDescription) is read-only.") }
        e.calendar = c
    }
    applyText(e, args)
    if args["start"] != nil || args["end"] != nil || args["allDay"] != nil { applyTimes(e, args, creating: false) }
    do { try store.save(e, span: span(args), commit: true) } catch { fail("Could not save: \(error.localizedDescription)") }
    emit(["event": eventJSON(e)])

case "delete":
    requireAccess()
    let e = findEvent(args)
    if !(e.calendar?.allowsContentModifications ?? false) { fail("That event's calendar is read-only.") }
    let gone = eventJSON(e)
    do { try store.remove(e, span: span(args), commit: true) } catch { fail("Could not delete: \(error.localizedDescription)") }
    emit(["deleted": gone])

default:
    fail("Unknown command \(command.debugDescription). Use access, request, calendars, events, create, update or delete.")
}
