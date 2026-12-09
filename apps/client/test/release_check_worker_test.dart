// SC-235 (Feature #20, spec #37): the sync worker answers the update feed's
// check and download beside its passes and command queue. Queued, the app's
// start-up check waited for the first pass of a large library (minutes),
// timed out after 45 s and was not repeated for six hours.
import 'dart:async';
import 'dart:io';

import 'package:anj_cloud/core/gateway/releases_api.dart';
import 'package:anj_cloud/core/local/root_tree.dart';
import 'package:anj_cloud/core/state/manifest.dart';
import 'package:anj_cloud/core/state/model.dart';
import 'package:anj_cloud/core/sync/sync_engine.dart';
import 'package:anj_cloud/core/sync/worker.dart';
import 'package:anj_cloud/core/update/release.dart';
import 'package:anj_cloud/platform/native/native_root_fs.dart';
import 'package:flutter_test/flutter_test.dart';

import 'fakes.dart';

/// A cloud whose listing hangs until [listing] completes: a pass that is
/// still running (a large library's first pass).
class SlowListingCloud extends FakeCloud {
  final listing = Completer<void>();
  bool listed = false;
  @override
  Future<List<RemoteItem>> snapshot() async {
    listed = true;
    await listing.future;
    return super.snapshot();
  }
}

class FakeReleases implements ReleaseTransport {
  final checks = <String>[];
  @override
  Future<ReleaseManifest?> releaseManifest(String target) async {
    checks.add(target);
    return null;
  }

  @override
  Future<void> downloadRelease(
    ReleaseManifest manifest,
    File destination, {
    void Function(int received)? progress,
    Future<void>? cancel,
  }) async {
    await destination.writeAsString('package');
  }
}

void main() {
  late Directory fixture;
  late SlowListingCloud cloud;
  late SyncEngine engine;
  late FakeReleases releases;
  late List<Map> events;
  late StreamController<Object?> input;
  late WorkerLoop loop;
  late Future<void> done;

  setUp(() {
    fixture = Directory.systemTemp.createTempSync('anj-release-worker-');
    final parent = Directory('${fixture.path}/files')..createSync();
    final tree = RootTree.setup(parent.path, 'release', NativeRootFs());
    final store = Manifest(Directory('${fixture.path}/profile'))
      ..setSetting('retention', 'local');
    cloud = SlowListingCloud();
    engine = SyncEngine(store, tree, cloud);
    releases = FakeReleases();
    events = [];
    input = StreamController<Object?>();
    loop = WorkerLoop(
      engine,
      (event) => events.add(event as Map),
      interval: const Duration(minutes: 5),
      abortGrace: const Duration(milliseconds: 200),
      releases: releases,
    );
    done = loop.run(input.stream);
  });

  tearDown(() async {
    input.add({'action': 'stop'});
    if (!cloud.listing.isCompleted) cloud.listing.complete();
    await done;
    await input.close();
    fixture.deleteSync(recursive: true);
  });

  Future<void> until(bool Function() condition, String what) async {
    for (var i = 0; i < 300 && !condition(); i++) {
      await Future<void>.delayed(const Duration(milliseconds: 10));
    }
    expect(condition(), isTrue, reason: what);
  }

  Map? answer(String request) => events
      .where((e) => e['event'] == 'releaseResult' && e['request'] == request)
      .firstOrNull;

  test(
    'a releaseCheck sent during a pass is answered before the pass ends',
    () async {
      await until(() => cloud.listed, 'the first pass is listing the cloud');
      input.add({
        'action': 'releaseCheck',
        'target': linuxReleaseTarget,
        'request': 'r1',
      });
      await until(
        () => answer('r1') != null,
        'releaseCheck answered while the pass still runs',
      );
      expect(answer('r1')!['ok'], isTrue);
      expect(releases.checks, [linuxReleaseTarget]);
      expect(engine.passes, 0, reason: 'the pass had not ended');
      expect(cloud.listing.isCompleted, isFalse);
    },
  );

  test(
    'a releaseDownload sent during a pass runs before the pass ends',
    () async {
      await until(() => cloud.listed, 'the first pass is listing the cloud');
      final manifest = ReleaseManifest(
        target: linuxReleaseTarget,
        version: '2026.11.30.1',
        versionCode: 1,
        size: 7,
        sha256: '0' * 64,
        keyId: '0123456789abcdef',
        signature: '${'A' * 86}==',
      );
      final file = File('${fixture.path}/download.tar.gz');
      input.add({
        'action': 'releaseDownload',
        'target': linuxReleaseTarget,
        'manifest': manifest.toJson(),
        'path': file.path,
        'request': 'd1',
      });
      await until(
        () => answer('d1') != null,
        'releaseDownload answered while the pass still runs',
      );
      expect(answer('d1')!['ok'], isTrue, reason: '${answer('d1')}');
      expect(file.readAsStringSync(), 'package');
      expect(engine.passes, 0, reason: 'the pass had not ended');
    },
  );

  test(
    'a stopping worker answers a release request at once that it cannot',
    () async {
      await until(() => cloud.listed, 'the first pass is listing the cloud');
      input
        ..add({'action': 'stop'})
        ..add({
          'action': 'releaseCheck',
          'target': linuxReleaseTarget,
          'request': 'r2',
        });
      await until(() => answer('r2') != null, 'answered while stopping');
      expect(answer('r2')!['ok'], isFalse);
      expect(answer('r2')!['message'], contains('Sync stopped'));
      expect(releases.checks, isEmpty);
    },
  );
}
