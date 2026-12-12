// Spec #37 U-linux: the desktop updater's state machine with a fake feed and
// a fake manager port; manifests are signed with a throwaway Ed25519 key by
// the OpenSSL CLI (test fixture only).
import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:crypto/crypto.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:anj_cloud/core/app/controller.dart';
import 'package:anj_cloud/core/ports/self_update.dart';
import 'package:anj_cloud/core/state/model.dart';
import 'package:anj_cloud/core/update/desktop_updater.dart';
import 'package:anj_cloud/core/update/release.dart';
import 'package:anj_cloud/ui/app.dart';
import 'package:anj_cloud/ui/update_notice.dart';

import 'test_platform.dart';

class FakeFeed extends ChangeNotifier implements UpdateFeed {
  @override
  bool ready = true;
  @override
  String unavailable = DesktopUpdater.pairFirst;
  ReleaseManifest? served;
  Object? checkError;
  Object? downloadError;
  int downloads = 0;

  /// When set, the next answer waits for it (a check in flight).
  Completer<void>? gate;

  /// When set, a download waits for it (a download in flight).
  Completer<void>? downloadGate;
  @override
  Future<ReleaseManifest?> latest(String target) async {
    final waiting = gate;
    if (waiting != null) await waiting.future;
    if (checkError != null) throw checkError!;
    return served;
  }

  @override
  Future<void> download(
    ReleaseManifest manifest,
    File destination, {
    void Function(int received)? progress,
  }) async {
    downloads++;
    final waiting = downloadGate;
    if (waiting != null) await waiting.future;
    if (downloadError != null) throw downloadError!;
    await destination.writeAsBytes(
      utf8.encode('package ${manifest.versionCode}'),
    );
  }
}

class FakePort implements SelfUpdatePort {
  InstalledBuild? build = const InstalledBuild(
    target: linuxReleaseTarget,
    version: '2026.11.05.10',
    versionCode: 10,
  );
  SelfUpdateFailure? checkFailure;
  SelfUpdateFailure? handOverFailure;
  final calls = <String>[];
  @override
  Future<InstalledBuild?> installed() async => build;
  @override
  Future<void> prepare(Directory directory) async => calls.add('prepare');
  @override
  Future<void> check(File archive, File manifest) async {
    calls.add('check ${archive.existsSync()} ${manifest.existsSync()}');
    if (checkFailure != null) throw checkFailure!;
  }

  @override
  Future<void> handOver(File archive, File manifest, File result) async {
    calls.add('handOver ${archive.path.split('/').last}');
    if (handOverFailure != null) throw handOverFailure!;
  }
}

void main() {
  if (skipSuite('Desktop updater with OpenSSL-signed manifests', opensslSkip)) {
    return;
  }
  late Directory fixture;
  late File privateKey;
  late String keyText;

  setUpAll(() async {
    fixture = Directory.systemTemp.createTempSync('anj-updater-');
    privateKey = File('${fixture.path}/release.pem');
    final made = await Process.run(testOpenssl!, [
      'genpkey',
      '-algorithm',
      'ed25519',
      '-out',
      privateKey.path,
    ]);
    expect(made.exitCode, 0);
    final der = await Process.run(testOpenssl!, [
      'pkey',
      '-in',
      privateKey.path,
      '-pubout',
      '-outform',
      'DER',
    ], stdoutEncoding: null);
    final raw = (der.stdout as List<int>).sublist(12);
    keyText = '# test\ned25519 ${base64.encode(raw)}\n';
  });
  tearDownAll(() => fixture.deleteSync(recursive: true));

  ReleaseKey key() => ReleaseKey.parse(keyText)!;

  Future<ReleaseManifest> signed(int code, {int? floor, String? keyId}) async {
    final unsigned = ReleaseManifest(
      target: linuxReleaseTarget,
      version: '2026.11.05.$code',
      versionCode: code,
      size: 9,
      sha256: sha256.convert([code]).toString(),
      keyId: keyId ?? key().id,
      signature: '${'A' * 86}==',
    );
    final message = File('${fixture.path}/message')
      ..writeAsBytesSync(unsigned.signedMessage);
    final signature = File('${fixture.path}/signature');
    final done = await Process.run(testOpenssl!, [
      'pkeyutl',
      '-sign',
      '-inkey',
      privateKey.path,
      '-rawin',
      '-in',
      message.path,
      '-out',
      signature.path,
    ]);
    expect(done.exitCode, 0);
    return ReleaseManifest.fromJson({
      ...unsigned.toJson(),
      'signature': base64.encode(signature.readAsBytesSync()),
      'min_client_version_code': ?floor,
    }, linuxReleaseTarget);
  }

  late FakeFeed feed;
  late FakePort port;
  late Directory updates;
  late List<String> events;
  String? blocking;
  late ValueNotifier<int> busy;

  DesktopUpdater updater({String? key, void Function(String)? trace}) =>
      DesktopUpdater(
        feed: feed,
        port: port,
        directory: updates,
        loadKey: () async => key ?? keyText,
        quit: () async => events.add('quit'),
        blocker: () => blocking,
        busySignal: busy,
        recordLifecycle: trace,
      );

  setUp(() {
    feed = FakeFeed();
    port = FakePort();
    updates = Directory(
      '${fixture.path}/profile-${DateTime.now().microsecondsSinceEpoch}/updates',
    );
    events = [];
    blocking = null;
    busy = ValueNotifier(0);
  });

  // A short real wait, for showing that nothing (more) happens. Never used
  // to wait for work to finish: see [until].
  Future<void> settle() async {
    for (var i = 0; i < 20; i++) {
      await Future<void>.delayed(const Duration(milliseconds: 5));
    }
  }

  // Waits for a state the updater reaches by itself (the start-up check, a
  // download, the manager check: real file I/O, slow on a busy CI runner or
  // APFS), with a generous bound and a clear failure.
  Future<void> until(bool Function() condition, String what) async {
    final limit = DateTime.now().add(const Duration(seconds: 10));
    while (!condition()) {
      if (DateTime.now().isAfter(limit)) fail('Not reached within 10 s: $what');
      await Future<void>.delayed(const Duration(milliseconds: 5));
    }
  }

  /// The start-up check (and any download and manager check) has ended.
  Future<void> idle(DesktopUpdater update) =>
      until(() => !update.busy, 'the check, download and manager check end');

  List<String> staged() => updates.existsSync()
      ? (updates.listSync().map((e) => e.path.split('/').last).toList()..sort())
      : [];

  test('a build without a receipt or a release key never checks', () async {
    port.build = null;
    final noReceipt = updater();
    await noReceipt.start();
    expect(noReceipt.phase, DesktopUpdatePhase.off);
    port.build = FakePort().build;
    final noKey = updater(key: '# no key yet\n');
    await noKey.start();
    await settle();
    expect(noKey.enabled, isFalse);
    expect(feed.downloads, 0);
  });

  test('start: a newer signed release downloads, is checked by the manager '
      'and offered once', () async {
    feed.served = await signed(11);
    final update = updater();
    await update.start();
    await idle(update);
    expect(update.phase, DesktopUpdatePhase.ready);
    expect(update.notice, 'Update available (version 2026.11.05.11)');
    expect(update.status, isNull);
    expect(port.calls, ['prepare', 'check true true']);
    expect(staged(), ['11.json', '11.tar.gz']);
    expect(
      ReleaseManifest.fromJson(
        jsonDecode(File('${updates.path}/11.json').readAsStringSync()),
        linuxReleaseTarget,
      ),
      feed.served,
    );
    // The same release again: nothing new is downloaded.
    await update.check();
    expect(feed.downloads, 1);
  });

  test(
    'a bad signature, another key or a downgrade is never downloaded',
    () async {
      final good = await signed(11);
      final cases = {
        'signature': ReleaseManifest.fromJson({
          ...good.toJson(),
          'version_code': 12,
        }, linuxReleaseTarget),
        'key': await signed(11, keyId: '0123456789abcdef'),
      };
      for (final MapEntry(key: name, value: manifest) in cases.entries) {
        feed = FakeFeed()..served = manifest;
        final update = updater();
        await update.start();
        await idle(update);
        expect(update.phase, DesktopUpdatePhase.idle, reason: name);
        expect(update.status, DesktopUpdater.verifyFailed, reason: name);
        expect(update.detail, isNotEmpty);
        expect(update.notice, isNull);
        expect(feed.downloads, 0, reason: name);
        expect(staged(), isEmpty);
      }
      feed = FakeFeed()..served = await signed(10);
      final same = updater();
      await same.start();
      await idle(same);
      expect(
        (same.phase, same.status, feed.downloads),
        (DesktopUpdatePhase.idle, null, 0),
      );
    },
  );

  test(
    'a download or manager check that fails verification is discarded',
    () async {
      feed.served = await signed(11);
      feed.downloadError = const ReleaseRefused('checksum differs');
      final refused = updater();
      await refused.start();
      await idle(refused);
      expect(
        (refused.status, refused.detail),
        (DesktopUpdater.verifyFailed, 'checksum differs'),
      );
      expect(staged(), isEmpty);

      feed.downloadError = null;
      port.checkFailure = const SelfUpdateFailure(
        "The update's receipt does not match its signed version.",
      );
      final manager = updater();
      await manager.start();
      await idle(manager);
      expect(manager.status, DesktopUpdater.verifyFailed);
      expect(manager.phase, DesktopUpdatePhase.idle);
      expect(staged(), isEmpty);
    },
  );

  test('an unreachable server or a cut-off download stays silent', () async {
    feed.checkError = const CloudFailure('offline');
    final offline = updater();
    await offline.start();
    await idle(offline);
    expect((offline.phase, offline.status), (DesktopUpdatePhase.idle, null));
    feed
      ..checkError = null
      ..served = await signed(11)
      ..downloadError = const CloudFailure('The download was cut off.');
    await offline.check();
    expect((offline.phase, offline.status), (DesktopUpdatePhase.idle, null));
    expect(staged(), isEmpty);
    feed.downloadError = null;
    await offline.check();
    expect(offline.phase, DesktopUpdatePhase.ready);
  });

  test('Later hides the notice until the next scheduled check', () async {
    feed.served = await signed(11);
    final update = updater();
    await update.start();
    await idle(update);
    update.later();
    expect(update.notice, isNull);
    await update.check();
    expect(update.notice, isNull);
    await update.check(scheduled: true);
    expect(update.notice, 'Update available (version 2026.11.05.11)');
    expect(feed.downloads, 1);
  });

  test(
    'Update now waits for syncing and Finish editing, hands over, then quits',
    () async {
      feed.served = await signed(11);
      final update = updater();
      await update.start();
      await idle(update);
      blocking = 'files finish syncing';
      final done = update.updateNow();
      await settle();
      expect(update.phase, DesktopUpdatePhase.waiting);
      expect(update.notice, contains('starts when files finish syncing'));
      expect(port.calls.where((c) => c.startsWith('handOver')), isEmpty);
      blocking = 'Finish editing completes';
      busy.value++;
      await settle();
      expect(update.phase, DesktopUpdatePhase.waiting);
      blocking = null;
      busy.value++;
      await done;
      expect(port.calls.last, 'handOver 11.tar.gz');
      expect(events, ['quit']);
      expect(update.phase, DesktopUpdatePhase.installing);
    },
  );

  test(
    'cancelled acceptance can be requeued without a duplicate handoff',
    () async {
      feed.served = await signed(11);
      final trace = <String>[];
      final update = updater(trace: trace.add);
      await update.start();
      await idle(update);
      blocking = 'files finish syncing';
      final cancelled = update.updateNow();
      update.cancelWaiting();
      final accepted = update.updateNow();
      await cancelled;
      expect(port.calls.where((c) => c.startsWith('handOver')), isEmpty);
      blocking = null;
      busy.value++;
      await accepted;
      expect(port.calls.where((c) => c.startsWith('handOver')), [
        'handOver 11.tar.gz',
      ]);
      expect(trace, [
        'update_accepted',
        'update_cancelled',
        'update_accepted',
        'update_handoff',
      ]);
      expect(events, ['quit']);
    },
  );

  test('a check in flight at Update now never touches the handed-over files '
      '(review M2)', () async {
    feed.served = await signed(11);
    final update = updater();
    await update.start();
    await idle(update);
    // Installing: the answer (a newer release, even) arrives after the hand-over.
    feed.gate = Completer<void>();
    final inFlight = update.check(scheduled: true);
    await settle();
    await update.updateNow();
    expect(port.calls.last, 'handOver 11.tar.gz');
    feed.served = await signed(12);
    feed.gate!.complete();
    await inFlight;
    expect(update.phase, DesktopUpdatePhase.installing);
    expect(feed.downloads, 1);
    expect(staged(), ['11.json', '11.tar.gz']);
    expect(port.calls.where((c) => c == 'prepare'), hasLength(1));

    // Waiting for sync: the answer arrives while Update now waits.
    feed = FakeFeed()..served = await signed(11);
    updates = Directory('${updates.path}-waiting');
    events.clear();
    port.calls.clear();
    final waiting = updater();
    await waiting.start();
    await idle(waiting);
    feed.gate = Completer<void>();
    final pending = waiting.check(scheduled: true);
    await settle();
    blocking = 'files finish syncing';
    final done = waiting.updateNow();
    await settle();
    feed.served = await signed(12);
    feed.gate!.complete();
    await pending;
    expect(waiting.phase, DesktopUpdatePhase.waiting);
    expect(feed.downloads, 1);
    expect(staged(), ['11.json', '11.tar.gz']);
    blocking = null;
    busy.value++;
    await done;
    expect(port.calls.last, 'handOver 11.tar.gz');
    expect(events, ['quit']);
  });

  test(
    'Cancel while waiting returns to the offer; a hand-over failure is shown',
    () async {
      feed.served = await signed(11);
      final update = updater();
      await update.start();
      await idle(update);
      blocking = 'files finish syncing';
      final done = update.updateNow();
      await settle();
      update.cancelWaiting();
      await done;
      expect(update.phase, DesktopUpdatePhase.ready);
      expect(events, isEmpty);
      blocking = null;
      port.handOverFailure = const SelfUpdateFailure('no manager');
      await update.updateNow();
      expect(
        (update.phase, update.status, update.detail),
        (DesktopUpdatePhase.ready, DesktopUpdater.installFailed, 'no manager'),
      );
      expect(events, isEmpty);
    },
  );

  test("the manager's outcome is read once at the next start", () async {
    updates.createSync(recursive: true);
    File('${updates.path}/result.json').writeAsStringSync(
      jsonEncode({'ok': true, 'version': '2026.11.05.11', 'version_code': 11}),
    );
    File('${updates.path}/11.tar.gz').writeAsStringSync('stale');
    final ok = updater();
    await ok.start();
    expect(ok.status, 'Updated to version 2026.11.05.11');
    expect(staged(), isEmpty);
    File('${updates.path}/result.json').writeAsStringSync(
      jsonEncode({'ok': false, 'message': 'AnJ Cloud did not quit in time'}),
    );
    final failed = updater();
    await failed.start();
    expect(
      (failed.status, failed.detail),
      (DesktopUpdater.installFailed, 'AnJ Cloud did not quit in time'),
    );
    failed.dismissStatus();
    expect(failed.status, isNull);
  });

  test('a minimum version above this one shows Update required', () async {
    feed.served = await signed(11, floor: 11);
    final update = updater();
    await update.start();
    await idle(update);
    expect(update.notice, 'Update required (version 2026.11.05.11)');
    feed.downloadError = const CloudFailure('offline');
    final waiting = updater();
    await waiting.start();
    await idle(waiting);
    expect((waiting.notice, waiting.status), (null, 'Update required'));
  });

  testWidgets('the notice offers Update now and Later', (tester) async {
    late DesktopUpdater update;
    await tester.runAsync(() async {
      feed.served = await signed(11);
      update = updater();
      await update.start();
      await idle(update);
    });
    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: AnimatedBuilder(
            animation: update,
            builder: (context, _) => UpdateNotice(updater: update),
          ),
        ),
      ),
    );
    expect(
      find.text('Update available (version 2026.11.05.11)'),
      findsOneWidget,
    );
    await tester.tap(find.byKey(const ValueKey('update-later')));
    await tester.pump();
    expect(find.byKey(const ValueKey('update-notice')), findsNothing);
    await tester.runAsync(() => update.check(scheduled: true));
    await tester.pump();
    await tester.runAsync(() async {
      await tester.tap(find.byKey(const ValueKey('update-now')));
      await until(() => events.isNotEmpty, 'Update now hands over and quits');
    });
    await tester.pump();
    expect(events, ['quit']);
    expect(find.textContaining('AnJ Cloud restarts by itself'), findsOneWidget);
  });

  group('Check for updates (the menu item)', () {
    const upToDate =
        'AnJ Cloud is up to date. Installed version 2026.11.05.10.';

    test(
      'a newer release: checking, then downloading, then the notice',
      () async {
        final update = updater();
        await update.start();
        await idle(update);
        expect((update.status, update.busy), (null, false));
        feed
          ..served = await signed(11)
          ..gate = Completer<void>()
          ..downloadGate = Completer<void>();
        final done = update.check(manual: true);
        expect((update.status, update.busy), (DesktopUpdater.checking, true));
        feed.gate!.complete();
        await until(
          () => update.phase == DesktopUpdatePhase.downloading,
          'the download begins',
        );
        expect(update.status, 'Downloading update (version 2026.11.05.11)…');
        expect(update.busy, isTrue);
        feed.downloadGate!.complete();
        await done;
        expect(update.phase, DesktopUpdatePhase.ready);
        expect(update.notice, 'Update available (version 2026.11.05.11)');
        expect((update.status, update.busy), (null, false));
      },
    );

    test('nothing newer: up to date with the installed version', () async {
      final update = updater();
      await update.start();
      await idle(update);
      await update.check(manual: true);
      expect(update.status, upToDate);
      expect(update.notice, isNull);
      update.dismissStatus();
      expect(update.status, isNull);
      // An automatic check stays silent.
      await update.check();
      expect(update.status, isNull);
    });

    test('a failing feed: could not check, with the reason', () async {
      final update = updater();
      await update.start();
      await idle(update);
      feed.checkError = const CloudFailure(
        'The server did not answer in time.',
      );
      await update.check(manual: true);
      expect(update.status, DesktopUpdater.checkFailed);
      expect(update.detail, 'The server did not answer in time.');
      expect((update.phase, update.busy), (DesktopUpdatePhase.idle, false));
      // Asked again and answered: the old failure goes.
      feed.checkError = null;
      await update.check(manual: true);
      expect(update.status, upToDate);
    });

    test('a failing download and a refused release are reported', () async {
      final update = updater();
      await update.start();
      await idle(update);
      feed
        ..served = await signed(11)
        ..downloadError = const CloudFailure('The download was cut off.');
      await update.check(manual: true);
      expect(update.status, DesktopUpdater.downloadFailed);
      expect(update.detail, 'The download was cut off.');
      expect(staged(), isEmpty);
      feed
        ..downloadError = null
        ..served = await signed(12, keyId: '0123456789abcdef');
      await update.check(manual: true);
      expect(update.status, DesktopUpdater.verifyFailed);
      expect(update.detail, isNotNull);
    });

    test('while downloading: says so and reports the end', () async {
      feed
        ..served = await signed(11)
        ..downloadGate = Completer<void>();
      final update = updater();
      await update.start();
      await until(
        () => update.phase == DesktopUpdatePhase.downloading,
        'the start-up download begins',
      );
      expect((update.status, update.busy), (null, true));
      await update.check(manual: true);
      expect(update.status, 'Downloading update (version 2026.11.05.11)…');
      feed.downloadGate!.complete();
      await until(
        () => update.phase == DesktopUpdatePhase.ready,
        'the download and manager check end',
      );
      expect(update.notice, 'Update available (version 2026.11.05.11)');
      expect(update.status, isNull);
      expect(feed.downloads, 1);
    });

    test('after Later: the notice comes back', () async {
      feed.served = await signed(11);
      final update = updater();
      await update.start();
      await idle(update);
      update.later();
      expect(update.notice, isNull);
      await update.check(manual: true);
      expect(update.notice, 'Update available (version 2026.11.05.11)');
      expect(update.status, isNull);
      expect(feed.downloads, 1, reason: 'the verified download is kept');
    });

    test('after Later, with the feed not askable: the notice comes back and '
        'the status says why', () async {
      feed.served = await signed(11);
      final update = updater();
      await update.start();
      await idle(update);
      for (final reason in [
        DesktopUpdater.syncNotRunning,
        DesktopUpdater.pairFirst,
      ]) {
        update.later();
        expect(update.notice, isNull);
        feed
          ..ready = false
          ..unavailable = reason;
        await update.check(manual: true);
        expect(update.notice, 'Update available (version 2026.11.05.11)');
        expect(update.status, reason);
        expect((update.phase, update.busy), (DesktopUpdatePhase.ready, false));
      }
      expect(feed.downloads, 1, reason: 'the verified download is kept');
      // Dismissing the reason leaves the offer.
      update.dismissStatus();
      expect(update.notice, 'Update available (version 2026.11.05.11)');
    });

    test('a check already running reports to the user', () async {
      final update = updater();
      await update.start();
      await idle(update);
      feed.gate = Completer<void>();
      final automatic = update.check();
      expect((update.status, update.busy), (null, true));
      await update.check(manual: true);
      expect(update.status, DesktopUpdater.checking);
      feed.gate!.complete();
      await automatic;
      expect(update.status, upToDate);
    });

    test('not paired or sync not running: says why', () async {
      final update = updater();
      await update.start();
      await idle(update);
      feed.ready = false;
      await update.check(manual: true);
      expect(update.status, DesktopUpdater.pairFirst);
      feed.unavailable = DesktopUpdater.syncNotRunning;
      await update.check(manual: true);
      expect(update.status, DesktopUpdater.syncNotRunning);
      expect(update.busy, isFalse);
    });

    group('in the app menu', () {
      late Directory profile;
      late ClientController controller;
      setUp(() {
        profile = Directory.systemTemp.createTempSync('anj-updates-menu-');
        controller = ClientController(profile)..root = '/fixture/root';
      });
      tearDown(() {
        controller.dispose();
        profile.deleteSync(recursive: true);
      });

      final item = find.byKey(const ValueKey('check-for-updates'));
      Future<void> openMenu(WidgetTester tester) async {
        await tester.tap(find.byTooltip('AnJ Cloud menu'));
        await tester.pumpAndSettle();
      }

      Future<void> choose(WidgetTester tester) async {
        await openMenu(tester);
        await tester.tap(item);
        await tester.pumpAndSettle();
      }

      // The download and the manager check write real files: real time,
      // pumped in turns so continuations in the test zone run too.
      // Real time and pumps in turns, until [condition] holds (10 s bound):
      // the check, the download and the manager check do real file I/O, and
      // their continuations run in the test zone.
      Future<void> drain(
        WidgetTester tester,
        bool Function() condition,
        String what,
      ) async {
        final limit = DateTime.now().add(const Duration(seconds: 10));
        while (true) {
          await tester.runAsync(
            () => Future<void>.delayed(const Duration(milliseconds: 5)),
          );
          await tester.pump();
          if (condition()) {
            // The frame that shows it.
            await tester.pump();
            return;
          }
          if (DateTime.now().isAfter(limit)) {
            fail('Not reached within 10 s: $what');
          }
        }
      }

      bool enabled(WidgetTester tester) =>
          tester.widget<PopupMenuItem<Object?>>(item).enabled;

      String status(WidgetTester tester) => tester
          .widget<Text>(
            find
                .descendant(
                  of: find.byKey(const ValueKey('update-status')),
                  matching: find.byType(Text),
                )
                .first,
          )
          .data!;

      testWidgets('hidden in a build that cannot update itself', (
        tester,
      ) async {
        port.build = null;
        final update = updater();
        await tester.runAsync(update.start);
        await tester.pumpWidget(
          CloudApp(controller: controller, updater: update),
        );
        await openMenu(tester);
        expect(find.text('Trash'), findsOneWidget);
        expect(item, findsNothing);
        expect(find.text('Check for updates'), findsNothing);
      });

      testWidgets('shown when enabled; every outcome in the status line', (
        tester,
      ) async {
        final update = updater();
        await tester.runAsync(() async {
          await update.start();
          await idle(update);
        });
        await tester.pumpWidget(
          CloudApp(controller: controller, updater: update),
        );
        await openMenu(tester);
        expect(find.text('Check for updates'), findsOneWidget);
        expect(enabled(tester), isTrue);
        await tester.tapAt(Offset.zero);
        await tester.pumpAndSettle();

        // Up to date.
        await choose(tester);
        expect(status(tester), upToDate);

        // Checking, and disabled while it runs.
        feed.gate = Completer<void>();
        await choose(tester);
        expect(status(tester), DesktopUpdater.checking);
        await openMenu(tester);
        expect(enabled(tester), isFalse);
        await tester.tapAt(Offset.zero);
        await tester.pumpAndSettle();

        // Could not check, the reason as the tooltip.
        feed.checkError = const CloudFailure('offline');
        feed.gate!.complete();
        feed.gate = null;
        await drain(
          tester,
          () => update.status == DesktopUpdater.checkFailed,
          'the failed check',
        );
        expect(status(tester), DesktopUpdater.checkFailed);
        expect(
          find.byWidgetPredicate((w) => w is Tooltip && w.message == 'offline'),
          findsOneWidget,
        );

        // A newer release downloads (disabled meanwhile), then the notice.
        feed
          ..checkError = null
          ..served = await tester.runAsync(() => signed(11))
          ..downloadGate = Completer<void>();
        await choose(tester);
        await drain(
          tester,
          () => update.phase == DesktopUpdatePhase.downloading,
          'the download begins',
        );
        expect(status(tester), 'Downloading update (version 2026.11.05.11)…');
        await openMenu(tester);
        expect(enabled(tester), isFalse);
        await tester.tapAt(Offset.zero);
        await tester.pumpAndSettle();
        feed.downloadGate!.complete();
        await drain(
          tester,
          () => update.phase == DesktopUpdatePhase.ready,
          'the download and manager check end',
        );
        expect(find.byKey(const ValueKey('update-status')), findsNothing);
        expect(
          find.text('Update available (version 2026.11.05.11)'),
          findsOneWidget,
        );

        // Later, then the menu brings the notice back.
        await tester.tap(find.byKey(const ValueKey('update-later')));
        await tester.pumpAndSettle();
        expect(find.byKey(const ValueKey('update-notice')), findsNothing);
        await choose(tester);
        await drain(
          tester,
          () => update.notice != null && !update.busy,
          'the manual check ends',
        );
        expect(find.byKey(const ValueKey('update-notice')), findsOneWidget);

        // Waiting to install: disabled.
        blocking = 'files finish syncing';
        await tester.tap(find.byKey(const ValueKey('update-now')));
        await tester.pumpAndSettle();
        expect(update.phase, DesktopUpdatePhase.waiting);
        await openMenu(tester);
        expect(enabled(tester), isFalse);
        await tester.tapAt(Offset.zero);
        await tester.pumpAndSettle();
        update.cancelWaiting();
        await tester.pumpAndSettle();
      });

      testWidgets('after Later and with sync not running: the notice and the '
          'reason both show', (tester) async {
        feed.served = await tester.runAsync(() => signed(11));
        final update = updater();
        await tester.runAsync(() async {
          await update.start();
          await idle(update);
        });
        await tester.pumpWidget(
          CloudApp(controller: controller, updater: update),
        );
        await tester.tap(find.byKey(const ValueKey('update-later')));
        await tester.pumpAndSettle();
        expect(find.byKey(const ValueKey('update-notice')), findsNothing);
        feed
          ..ready = false
          ..unavailable = DesktopUpdater.syncNotRunning;
        await choose(tester);
        expect(
          find.text('Update available (version 2026.11.05.11)'),
          findsOneWidget,
        );
        expect(find.byKey(const ValueKey('update-now')), findsOneWidget);
        expect(status(tester), DesktopUpdater.syncNotRunning);
      });

      testWidgets('failed download, unverified release, unready feed', (
        tester,
      ) async {
        final update = updater();
        await tester.runAsync(() async {
          await update.start();
          await idle(update);
        });
        await tester.pumpWidget(
          CloudApp(controller: controller, updater: update),
        );
        feed
          ..served = await tester.runAsync(() => signed(11))
          ..downloadError = const CloudFailure('The download was cut off.');
        await choose(tester);
        await drain(
          tester,
          () => update.status == DesktopUpdater.downloadFailed,
          'the failed download',
        );
        expect(status(tester), DesktopUpdater.downloadFailed);
        feed
          ..downloadError = null
          ..served = await tester.runAsync(
            () => signed(12, keyId: '0123456789abcdef'),
          );
        await choose(tester);
        await drain(
          tester,
          () => update.status == DesktopUpdater.verifyFailed,
          'the refused release',
        );
        expect(status(tester), DesktopUpdater.verifyFailed);

        feed.ready = false;
        await choose(tester);
        expect(status(tester), DesktopUpdater.pairFirst);
        feed.unavailable = DesktopUpdater.syncNotRunning;
        await choose(tester);
        expect(status(tester), DesktopUpdater.syncNotRunning);
      });
    });
  });
}
