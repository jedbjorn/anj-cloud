import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';

import '../app/controller.dart';
import '../ports/self_update.dart';
import 'release.dart';
import 'update_blocker.dart';

export 'update_blocker.dart' show controllerUpdateBlocker, updateStartsWhen;

/// Where the updater's checks and downloads go: in the app, the
/// controller's worker, which holds this device's certificate.
abstract interface class UpdateFeed implements Listenable {
  /// True while the feed can be asked (paired, worker running).
  bool get ready;

  /// Why the feed cannot be asked while [ready] is false, for the user's
  /// Check for updates.
  String get unavailable;
  Future<ReleaseManifest?> latest(String target);
  Future<void> download(
    ReleaseManifest manifest,
    File destination, {
    void Function(int received)? progress,
  });
}

class ControllerUpdateFeed implements UpdateFeed {
  ControllerUpdateFeed(this.controller);
  final ClientController controller;
  @override
  bool get ready => controller.releaseFeedReady;
  @override
  String get unavailable => controller.pairingState != 'paired'
      ? DesktopUpdater.pairFirst
      : DesktopUpdater.syncNotRunning;
  @override
  Future<ReleaseManifest?> latest(String target) =>
      controller.releaseManifest(target);
  @override
  Future<void> download(
    ReleaseManifest manifest,
    File destination, {
    void Function(int received)? progress,
  }) => controller.downloadRelease(manifest, destination, progress: progress);
  @override
  void addListener(VoidCallback listener) => controller.addListener(listener);
  @override
  void removeListener(VoidCallback listener) =>
      controller.removeListener(listener);
}

/// What the user's Check for updates shows in the status line.
enum DesktopCheck {
  none,

  /// "Checking for updates…"
  checking,

  /// "AnJ Cloud is up to date. Installed version X."
  upToDate,

  /// "Downloading update (version X)…", until the notice or a failure.
  downloading,
}

enum DesktopUpdatePhase {
  /// This build cannot update itself (no receipt, no release key, not
  /// started by the installed manager).
  off,

  /// Nothing to offer.
  idle,

  /// A newer release is downloading in the background.
  downloading,

  /// Downloaded and verified: **Update available — Update now / Later**.
  ready,

  /// Update now was chosen; waiting for syncing or Finish editing to end.
  waiting,

  /// Handed to the installed manager; the app is quitting.
  installing,
}

/// The desktop in-app updater (spec #37 U-linux, decision #159). It checks
/// the household server's feed when the feed becomes ready (the app's start)
/// and every [checkEvery]; downloads a newer release in the background into
/// the profile's private [directory]; verifies it (Ed25519 signature against
/// the key built into this app, size, SHA-256, target, version code, then
/// the installed manager's own check); then shows one notice. Nothing is
/// installed without **Update now**. Any failed verification discards the
/// download and says only "Update could not be verified" in the status.
///
/// **Check for updates** in the app menu runs the same [check] with
/// `manual: true`: it reports every outcome in the status line ([status])
/// and brings back a notice dismissed with Later.
class DesktopUpdater extends ChangeNotifier {
  DesktopUpdater({
    required this.feed,
    required this.port,
    required this.directory,
    required this.loadKey,
    required this.quit,
    required this.blocker,
    this.recordLifecycle,
    this.busySignal,
    this.checkEvery = const Duration(hours: 6),
  });

  final UpdateFeed feed;
  final SelfUpdatePort port;

  /// `<profile>/updates`: private staging the manager also checks.
  final Directory directory;

  /// The built-in release key file's text (an asset); null when absent.
  final Future<String?> Function() loadKey;

  /// Quits the app cleanly (the lifecycle's Quit).
  final Future<void> Function() quit;
  final void Function(String)? recordLifecycle;
  int _waitingAttempt = 0;

  /// Why an install must wait; null when it may start (see
  /// [controllerUpdateBlocker]).
  final String? Function() blocker;

  /// Notifies when [blocker] may have changed (the controller).
  final Listenable? busySignal;
  final Duration checkEvery;

  DesktopUpdatePhase phase = DesktopUpdatePhase.off;
  InstalledBuild? installed;
  ReleaseKey? key;

  /// The verified release on offer (ready, waiting, installing).
  ReleaseManifest? offered;

  /// The release being downloaded (downloading).
  ReleaseManifest? downloading;

  /// The server's newest release advertises a minimum version above this
  /// one (spec #37 rule 5): shown as "Update required".
  bool required = false;

  /// Later was chosen for [offered]; the notice returns at the next
  /// scheduled check.
  bool dismissed = false;

  /// Status line: "Update could not be verified" or "Update could not be
  /// installed"; [detail] keeps the reason (shown on request).
  String? problem;
  String? detail;

  /// "Updated to version X" once after a successful update.
  String? updated;

  /// What the user's Check for updates is showing in the status line
  /// until the notice takes over, the status is dismissed, or a failure
  /// replaces it; [DesktopCheck.none] when the user did not ask.
  DesktopCheck checkResult = DesktopCheck.none;

  Timer? _timer;
  bool _checking = false;
  bool _wasReady = false;

  /// The running check or download reports its outcome (the user asked).
  bool _reporting = false;

  bool get enabled => phase != DesktopUpdatePhase.off;

  /// A check or download is running, or an install waits or runs: the
  /// menu's Check for updates is disabled.
  bool get busy =>
      _checking ||
      phase == DesktopUpdatePhase.downloading ||
      phase == DesktopUpdatePhase.waiting ||
      phase == DesktopUpdatePhase.installing;

  static const verifyFailed = 'Update could not be verified';
  static const installFailed = 'Update could not be installed';

  // The Android item's wording (spec #28 A7, `UpdatePanel`) where it
  // applies; the reason of a failure is [detail], as for the others.
  static const checking = 'Checking for updates…';
  static const checkFailed = 'Could not check for updates';
  static const downloadFailed = 'The update could not be downloaded';
  static const pairFirst = 'Pair this device to check for updates.';
  static const syncNotRunning =
      'Sync is not running: check for updates again once it has started.';

  File _archive(ReleaseManifest manifest) =>
      File('${directory.path}/${manifest.versionCode}.tar.gz');
  File _manifestFile(ReleaseManifest manifest) =>
      File('${directory.path}/${manifest.versionCode}.json');
  File get _result => File('${directory.path}/result.json');

  Future<void> start() async {
    try {
      installed = await port.installed();
      final text = await loadKey();
      key = text == null ? null : ReleaseKey.parse(text);
    } on FormatException {
      key = null;
    }
    _readResult();
    _clear();
    if (installed == null || key == null) {
      // A development build, or one made before the household key existed:
      // no checks, no notices.
      phase = DesktopUpdatePhase.off;
      notifyListeners();
      return;
    }
    phase = DesktopUpdatePhase.idle;
    feed.addListener(_feedChanged);
    _timer = Timer.periodic(
      checkEvery,
      (_) => unawaited(check(scheduled: true)),
    );
    notifyListeners();
    _feedChanged();
  }

  /// The manager's outcome from the previous run's Update now.
  void _readResult() {
    try {
      if (!_result.existsSync()) return;
      final data = jsonDecode(_result.readAsStringSync());
      if (data is Map && data['ok'] == true) {
        updated = 'Updated to version ${data['version']}';
      } else {
        problem = installFailed;
        detail = data is Map ? '${data['message']}' : null;
      }
    } on Object {
      problem = installFailed;
    }
  }

  /// Every file in the staging folder (a previous run's download or
  /// result); the folder is created private for the manager's check.
  void _clear() {
    try {
      if (directory.existsSync()) {
        for (final entry in directory.listSync()) {
          entry.deleteSync(recursive: true);
        }
      }
    } on FileSystemException {
      // Retried at the next download; a stale file is never trusted.
    }
  }

  void _feedChanged() {
    final ready = feed.ready;
    if (ready && !_wasReady) unawaited(check());
    _wasReady = ready;
  }

  /// One feed check. Automatic checks are silent (an unreachable server
  /// just waits for the next); [manual] (the menu's Check for updates)
  /// reports every outcome in [status]. [scheduled] (the 6-hourly check)
  /// and [manual] bring a notice dismissed with Later back.
  Future<void> check({bool scheduled = false, bool manual = false}) async {
    final build = installed;
    if (build == null || phase == DesktopUpdatePhase.off) return;
    if (manual) {
      problem = detail = updated = null;
      // A verified offer dismissed with Later comes back at once, also when
      // the feed cannot be asked: the notice shows, and the status says why
      // the check could not run.
      if (phase == DesktopUpdatePhase.ready) dismissed = false;
      if (!feed.ready) {
        checkResult = DesktopCheck.none;
        problem = feed.unavailable;
        notifyListeners();
        return;
      }
      if (phase == DesktopUpdatePhase.downloading) {
        // Already fetching a newer release: say so and report its end.
        _reporting = true;
        checkResult = DesktopCheck.downloading;
        notifyListeners();
        return;
      }
      if (phase == DesktopUpdatePhase.waiting ||
          phase == DesktopUpdatePhase.installing) {
        // The notice already says what happens next.
        notifyListeners();
        return;
      }
      _reporting = true;
      checkResult = DesktopCheck.checking;
      notifyListeners();
      // A check already running reports to the user when it ends.
      if (_checking) return;
    }
    if (_checking ||
        !feed.ready ||
        phase == DesktopUpdatePhase.downloading ||
        phase == DesktopUpdatePhase.waiting ||
        phase == DesktopUpdatePhase.installing) {
      return;
    }
    _checking = true;
    notifyListeners();
    try {
      final ReleaseManifest? latest;
      try {
        latest = await feed.latest(build.target);
      } on Object catch (error) {
        // Offline, server restarting, an unreadable record: next check.
        if (_reporting) _report(problem: checkFailed, reason: '$error');
        return;
      }
      // Update now may have been chosen while the server answered (review
      // M2): the files handed to the manager are never touched again.
      if (!_mayChangeOffer) return _report();
      final floor = latest?.minClientVersionCode;
      required = floor != null && build.versionCode < floor;
      if (latest == null || latest.versionCode <= build.versionCode) {
        _discardOffer();
        phase = DesktopUpdatePhase.idle;
        if (_reporting) {
          _reporting = false;
          checkResult = DesktopCheck.upToDate;
        }
        notifyListeners();
        return;
      }
      if (phase == DesktopUpdatePhase.ready && latest == offered) {
        if (scheduled && dismissed) dismissed = false;
        // The notice is the answer.
        return _report();
      }
      await _fetch(latest);
    } on Object {
      // Never thrown to the timer or the menu.
      if (_reporting) _report(problem: checkFailed);
    } finally {
      _checking = false;
      _reporting = false;
      notifyListeners();
    }
  }

  /// Ends the user's check: [checkResult] goes and [problem] (with its
  /// [reason]), if any, is the status.
  void _report({String? problem, String? reason}) {
    _reporting = false;
    checkResult = DesktopCheck.none;
    if (problem != null) {
      this.problem = problem;
      detail = reason;
    }
    notifyListeners();
  }

  /// Only idle or offering: never while waiting to install or installing,
  /// when the offered files belong to the hand-over.
  bool get _mayChangeOffer =>
      phase == DesktopUpdatePhase.idle || phase == DesktopUpdatePhase.ready;

  Future<void> _fetch(ReleaseManifest latest) async {
    if (!_mayChangeOffer) return;
    final build = installed!;
    final refusal = desktopRefusal(
      latest,
      key,
      build.versionCode,
      build.target,
    );
    if (refusal != null) return _unverified(refusal);
    _discardOffer();
    phase = DesktopUpdatePhase.downloading;
    downloading = latest;
    if (_reporting) checkResult = DesktopCheck.downloading;
    notifyListeners();
    final archive = _archive(latest);
    final manifest = _manifestFile(latest);
    try {
      await directory.create(recursive: true);
      await port.prepare(directory);
      await feed.download(latest, archive);
      await manifest.writeAsString(jsonEncode(latest.toJson()), flush: true);
      // The installed manager verifies exactly what it will install.
      await port.check(archive, manifest);
    } on ReleaseRefused catch (error) {
      return _unverified(error.message);
    } on SelfUpdateFailure catch (error) {
      return _unverified(error.message);
    } on Object catch (error) {
      _delete(latest);
      downloading = null;
      phase = DesktopUpdatePhase.idle;
      if (_reporting) {
        _report(problem: downloadFailed, reason: '$error');
      } else {
        notifyListeners();
      }
      return;
    }
    downloading = null;
    offered = latest;
    dismissed = false;
    problem = detail = null;
    phase = DesktopUpdatePhase.ready;
    _report();
  }

  void _unverified(String reason) {
    _clear();
    _reporting = false;
    checkResult = DesktopCheck.none;
    downloading = null;
    offered = null;
    problem = verifyFailed;
    detail = reason;
    phase = DesktopUpdatePhase.idle;
    notifyListeners();
  }

  void _delete(ReleaseManifest manifest) {
    for (final file in [_archive(manifest), _manifestFile(manifest)]) {
      try {
        if (file.existsSync()) file.deleteSync();
      } on FileSystemException {
        // Cleared at the next start.
      }
    }
  }

  void _discardOffer() {
    final previous = offered;
    if (previous != null) _delete(previous);
    offered = null;
  }

  /// Later: hide the notice until the next scheduled check.
  void later() {
    if (phase != DesktopUpdatePhase.ready) return;
    dismissed = true;
    notifyListeners();
  }

  /// Update now: once nothing is syncing and no Finish editing is pending,
  /// hand over to the manager and quit cleanly.
  Future<void> updateNow() async {
    final release = offered;
    if (phase != DesktopUpdatePhase.ready || release == null) return;
    final attempt = ++_waitingAttempt;
    phase = DesktopUpdatePhase.waiting;
    recordLifecycle?.call('update_accepted');
    notifyListeners();
    await _idle();
    if (phase != DesktopUpdatePhase.waiting || attempt != _waitingAttempt) {
      return;
    }
    phase = DesktopUpdatePhase.installing;
    notifyListeners();
    try {
      await port.handOver(_archive(release), _manifestFile(release), _result);
    } on SelfUpdateFailure catch (error) {
      recordLifecycle?.call('update_handoff_failed');
      problem = installFailed;
      detail = error.message;
      phase = DesktopUpdatePhase.ready;
      notifyListeners();
      return;
    }
    recordLifecycle?.call('update_handoff');
    await quit();
  }

  /// Back from waiting to the offer.
  void cancelWaiting() {
    if (phase != DesktopUpdatePhase.waiting) return;
    recordLifecycle?.call('update_cancelled');
    phase = DesktopUpdatePhase.ready;
    notifyListeners();
  }

  /// What an install currently waits for (shown while [phase] is waiting).
  String? get waitingFor => blocker();

  Future<void> _idle() async {
    if (blocker() == null) return;
    final done = Completer<void>();
    void changed() {
      if (!done.isCompleted &&
          (blocker() == null || phase != DesktopUpdatePhase.waiting)) {
        done.complete();
      }
    }

    busySignal?.addListener(changed);
    addListener(changed);
    // Also re-checked periodically: not every change notifies.
    final poll = Timer.periodic(const Duration(seconds: 1), (_) => changed());
    try {
      await done.future;
    } finally {
      poll.cancel();
      busySignal?.removeListener(changed);
      removeListener(changed);
    }
    notifyListeners();
  }

  /// The banner: null when nothing is to be shown.
  String? get notice {
    final release = offered;
    if (release == null) return null;
    final label = required ? 'Update required' : 'Update available';
    return switch (phase) {
      DesktopUpdatePhase.ready when !dismissed =>
        '$label (version ${release.version})',
      DesktopUpdatePhase.waiting => updateStartsWhen(
        release.version,
        waitingFor,
      ),
      DesktopUpdatePhase.installing =>
        'Installing version ${release.version}: AnJ Cloud restarts by itself…',
      _ => null,
    };
  }

  /// The status line beside sync status: a failure, the user's Check for
  /// updates while it runs or when it found nothing newer, "Update
  /// required" without a verified offer, or a completed update.
  String? get status {
    if (problem != null) return problem;
    switch (checkResult) {
      case DesktopCheck.checking:
        return checking;
      case DesktopCheck.upToDate:
        return 'AnJ Cloud is up to date. '
            'Installed version ${installed?.version}.';
      case DesktopCheck.downloading:
        final release = downloading;
        if (release != null) {
          return 'Downloading update (version ${release.version})…';
        }
      case DesktopCheck.none:
        break;
    }
    if (required && offered == null) return 'Update required';
    return updated;
  }

  void dismissStatus() {
    problem = detail = updated = null;
    checkResult = DesktopCheck.none;
    notifyListeners();
  }

  @override
  void dispose() {
    _timer?.cancel();
    feed.removeListener(_feedChanged);
    super.dispose();
  }
}
