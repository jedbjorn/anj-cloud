import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:path/path.dart' as p;
import 'package:anj_cloud/core/sync/entry_projection.dart';
import 'package:anj_cloud/ui/library_view.dart';
import 'package:anj_cloud/core/state/manifest.dart';
import 'package:anj_cloud/core/state/model.dart';
import 'package:anj_cloud/core/local/root_tree.dart';
import 'package:anj_cloud/core/sync/sync_engine.dart';
import 'package:anj_cloud/platform/native/native_root_fs.dart';

import 'fakes.dart';
import 'test_platform.dart';

/// The PUT lands, but its response omits the version; another writer
/// replaces the file before the version is read back separately.
class _ReadBackCloud extends FakeCloud {
  String? raceText;
  @override
  Future<String> upload(
    String path,
    File source, {
    required String? etag,
  }) async {
    await super.upload(path, source, etag: etag);
    lastUploadReadBack = true;
    if (raceText != null) {
      put(path, raceText!);
      raceText = null;
    }
    return versions[path]!;
  }
}

/// Spec #12 (decision #37): redundant staging copies are released only when
/// the server provably holds the same bytes; everything else is retained.
void main() {
  // Spec #62: a deletion's copies go with its row, with no release proof;
  // the release rules still govern upload snapshots and working copies.
  const dir = 'Documents/issue/run';
  late Directory fixture;
  late RootTree tree;
  late Manifest store;
  late FakeCloud cloud;
  late SyncEngine engine;

  Future<void> boot(FakeCloud fake) async {
    engine.close();
    fixture.deleteSync(recursive: true);
    fixture = Directory.systemTemp.createTempSync('anj-staging-release-');
    tree = RootTree.setup(
      (Directory('${fixture.path}/files')..createSync()).path,
      'release',
      NativeRootFs(),
    );
    store = Manifest(Directory('${fixture.path}/profile'))
      ..setSetting('retention', 'local');
    cloud = fake;
    engine = SyncEngine(store, tree, cloud);
    tree.ensureDirectory(dir);
    await engine.tick();
    // Documents itself is never Cloud-only (spec #34 P7).
    engine.setRetention('Documents/issue', Retention.cloud);
    await engine.tick();
    engine.setRetention(dir, Retention.local);
    await engine.tick();
  }

  void restart() {
    final rootPath = tree.root.path;
    final stagePath = tree.staging.path;
    engine.close();
    tree = RootTree(Directory(rootPath), Directory(stagePath), NativeRootFs());
    store = Manifest(Directory('${fixture.path}/profile'));
    engine = SyncEngine(store, tree, cloud);
  }

  setUp(() async {
    // Same layout as the b35f858 field reproduction: a Local and Cloud folder
    // inside a Cloud-only folder.
    fixture = Directory.systemTemp.createTempSync('anj-staging-release-');
    tree = RootTree.setup(
      (Directory('${fixture.path}/files')..createSync()).path,
      'release',
      NativeRootFs(),
    );
    store = Manifest(Directory('${fixture.path}/profile'))
      ..setSetting('retention', 'local');
    cloud = FakeCloud();
    engine = SyncEngine(store, tree, cloud);
    tree.ensureDirectory(dir);
    await engine.tick();
    // Documents itself is never Cloud-only (spec #34 P7).
    engine.setRetention('Documents/issue', Retention.cloud);
    await engine.tick();
    engine.setRetention(dir, Retention.local);
    await engine.tick();
  });
  tearDown(() {
    engine.close();
    fixture.deleteSync(recursive: true);
  });

  File local(String name) => File('${tree.root.path}/$dir/$name');
  List<String> staged(String prefix) => tree.staging
      .listSync()
      .map((f) => p.basename(f.path))
      .where((name) => name.startsWith(prefix))
      .toList();
  Iterable<Operation> records(String path, [String? role]) =>
      engine.artifacts.records.where(
        (o) =>
            (o.data['entryPath'] ?? o.path) == path &&
            (role == null || o.data['role'] == role),
      );
  Iterable<Operation> retained(String path) => store.operations.values.where(
    (o) => o.kind == 'retained' && o.path == path,
  );
  Future<Map<String, dynamic>> project(String path) async =>
      Map<String, dynamic>.from(
        await projectEntry(engine, store.entries[path]!),
      );
  Future<void> uploaded(String name, String text) async {
    local(name).writeAsStringSync(text, flush: true);
    await engine.tick();
    expect(String.fromCharCodes(cloud.files['$dir/$name']!), text);
  }

  test(
    'three uploads in a Local and Cloud folder leave no upload snapshot',
    () async {
      for (var i = 0; i < 3; i++) {
        await uploaded('acc.txt', 'rev$i' * 10);
        expect(staged('upload-'), isEmpty);
      }
      expect(records('$dir/acc.txt', 'upload'), isEmpty);
      expect(local('acc.txt').readAsStringSync(), 'rev2' * 10);
      expect(store.entries['$dir/acc.txt']!.status, 'current local');
      expect(cloud.counter, greaterThanOrEqualTo(3));
      expect(engine.message, 'Reconciled.');
    },
  );

  test(
    'an upload with an unknown outcome keeps its snapshot and record',
    () async {
      cloud.loseNextUploadAcknowledgement = true;
      local('acc.txt')
          .writeAsStringSync('accepted, unacknowledged', flush: true);
      await engine.tick();
      final upload = store.operations.values.singleWhere(
        (o) => o.kind == 'upload',
      );
      final snapshot = records('$dir/acc.txt', 'upload').single;
      expect(snapshot.staged, upload.staged);
      expect(snapshot.expectedEtag, isNull);
      expect(staged('upload-'), [p.basename(upload.staged!)]);
      expect(
        File(upload.staged!).readAsStringSync(),
        'accepted, unacknowledged',
      );
      // The next pass proves the version by hash; only then is it released.
      await engine.tick();
      expect(store.operations.values.any((o) => o.kind == 'upload'), isFalse);
      expect(staged('upload-'), isEmpty);
      expect(records('$dir/acc.txt'), isEmpty);
      expect(local('acc.txt').readAsStringSync(), 'accepted, unacknowledged');
    },
  );







  test(
    'a downloaded file shows no staging files: its linked name is the file',
    () async {
      cloud.put('$dir/x.txt', 'x' * 40);
      await engine.tick();
      expect(local('x.txt').readAsStringSync(), 'x' * 40);
      final artifacts = engine.localArtifacts('$dir/x.txt');
      expect(artifacts['count'], 0);
      expect(artifacts['bytes'], 0);
      expect(artifacts['uncertain'], isFalse);
      expect(artifactSummary(await project('$dir/x.txt')), isNull);
      // The linked name stays: eviction and release still use it.
      if (tree.native.hardLinks) {
        expect(records('$dir/x.txt', 'download'), hasLength(1));
        expect(staged('download-'), hasLength(1));
      }
      // Once the file is gone from the root, the same name is a staging copy.
      local('x.txt').deleteSync();
      if (tree.native.hardLinks) {
        expect(engine.localArtifacts('$dir/x.txt')['count'], 1);
      }
    },
  );

  test(
    'artifact detail counts kinds and sizes hard-linked inodes once',
    () async {
      cloud.put('$dir/x.txt', 'x' * 40);
      await engine.tick();
      cloud.put('$dir/x.txt', 'y' * 50);
      await engine.tick();
      expect(local('x.txt').readAsStringSync(), 'y' * 50);
      final artifacts = engine.localArtifacts('$dir/x.txt');
      // Spec #62: the replaced version keeps no copy (no preserved copy, no
      // download alias) and the check copy goes once used. The new
      // download's name, where installs link, is the root file itself.
      expect(artifacts['count'], 0);
      expect(artifacts['bytes'], 0);
      expect(artifactSummary(await project('$dir/x.txt')), isNull);
      expect(staged(''), hasLength(tree.native.hardLinks ? 1 : 0));
    },
  );

  test('spec #62: a deletion leaves no copy, whatever its version proof '
      '(single, bulk, edited, held open, deleted elsewhere)', () async {
    final names = ['b.txt', 'c.txt', 'd.txt', 'e.txt', 'f.txt'];
    for (final name in names) {
      await uploaded(name, 'uploaded $name');
    }
    // Unknown version hash, an edit after the last sync, a file held open.
    store.entries['$dir/c.txt']!
      ..remoteHash = null
      ..remoteHashEtag = null;
    store.save();
    local('d.txt').writeAsStringSync('edited here', flush: true);
    final held = local('e.txt').openSync(mode: FileMode.append);
    try {
      engine.requestDelete('$dir/b.txt');
      engine.requestDelete('$dir/c.txt');
      engine.requestDelete('$dir/d.txt');
      engine.requestDelete('$dir/e.txt');
      cloud.remove('$dir/f.txt');
      await engine.tick();
      await engine.tick();
    } finally {
      held.closeSync();
    }
    for (final name in names) {
      expect(store.entries.containsKey('$dir/$name'), isFalse, reason: name);
      expect(retained('$dir/$name'), isEmpty, reason: name);
      expect(records('$dir/$name'), isEmpty, reason: name);
      expect(local(name).existsSync(), isFalse, reason: name);
    }
    expect(staged(''), isEmpty);
    expect(engine.message, 'Reconciled.');
  });

  group('review fixes', () {






    test(
      '3: a version read back separately is never release evidence',
      () async {
        final racing = _ReadBackCloud();
        await boot(racing);
        racing.raceText = 'other writer bytes';
        local('h.txt').writeAsStringSync('ours', flush: true);
        await engine.tick();
        final entry = store.entries['$dir/h.txt']!;
        expect(entry.etag, cloud.versions['$dir/h.txt']);
        expect(entry.remoteHashEtag, isNull);
        expect(entry.remoteHash, isNull);
        // Rule 1: the version was not recorded, so the snapshot is kept.
        final snapshot = records('$dir/h.txt', 'upload').single;
        expect(snapshot.data['versionReadBack'], isTrue);
        expect(File(snapshot.staged!).readAsStringSync(), 'ours');
        // Deleted, it leaves nothing, proof or not (spec #62).
        engine.requestDelete('$dir/h.txt');
        await engine.tick();
        expect(retained('$dir/h.txt'), isEmpty);
        expect(records('$dir/h.txt'), isEmpty);
        expect(store.entries.containsKey('$dir/h.txt'), isFalse);
      },
    );


    for (final known in [true, false]) {
      test(
        '5: an interrupted preserve converges (deleted version ${known ? 'known' : 'unknown'})',
        () async {
          await uploaded('b.txt', 'uploaded version');
          const path = '$dir/b.txt';
          final entry = store.entries[path]!;
          engine.requestDelete(path);
          await cloud.deleteFile(path, etag: entry.etag!);
          // acknowledgeDelete's preserve, interrupted after the rename and
          // before the record was completed or the retained op written.
          final op = engine.intent(path, 'preserve', etag: entry.etag);
          if (!known) {
            entry
              ..remoteHash = null
              ..remoteHashEtag = null;
          }
          final target = engine.artifacts.reserve(
            path,
            'preserved',
            create: false,
          );
          op.staged = tree.durablePath(target);
          op.hash = entry.baselineHash;
          store.save();
          engine.artifacts.native.preserve(
            tree.fd,
            path,
            tree.stageFd,
            p.basename(target.path),
          );
          restart();
          await engine.tick();
          // Deleted means gone (spec #62), known version or not.
          expect(store.entries.containsKey(path), isFalse);
          expect(engine.message, 'Reconciled.');
          expect(retained(path), isEmpty);
          expect(records(path), isEmpty);
          expect(staged('preserved-'), isEmpty);
        },
      );
    }
  });

  for (final phase in ['before-unlink', 'after-unlink-before-db']) {
    test(
      'a real process crash at $phase converges with no copy lacking a record',
      () async {
        final path = '${fixture.path}/crash-$phase';
        final dart = testDartExecutable;
        final crashed = await Process.run(dart, [
          'run',
          'tool/staging_release_fixture.dart',
          path,
          phase,
        ]);
        expect(
          crashed.exitCode,
          86,
          reason: '${crashed.stdout}\n${crashed.stderr}',
        );
        final interrupted = Manifest(Directory('$path/profile'));
        try {
          final copy = interrupted.operations.values.singleWhere(
            (o) => o.kind == 'artifact' && o.data['role'] == 'upload',
          );
          // Verified intent is durable before unlink; the record survives it.
          expect(copy.data['releasing'], isNotNull);
          expect(File(copy.staged!).existsSync(), phase == 'before-unlink');
        } finally {
          interrupted.close();
        }
        final resumed = await Process.run(dart, [
          'run',
          'tool/staging_release_fixture.dart',
          path,
          'resume',
        ]);
        expect(
          resumed.exitCode,
          0,
          reason: '${resumed.stdout}\n${resumed.stderr}',
        );
        final result =
            jsonDecode(File('$path/result.json').readAsStringSync()) as Map;
        expect(result['status'], 'current local');
        expect(result['remote_present'], isTrue);
        expect(result['root_present'], isTrue);
        expect(result['staged'], isEmpty);
        expect(result['unrecorded'], isEmpty);
        expect(result['records'], isEmpty);
        expect(result['retained'], 0);
        expect(result['preserved_copies'], isEmpty);
        expect(result['message'], 'Reconciled.');
      },
    );
  }
}
