import 'dart:convert';
import 'dart:io';

import 'package:anj_cloud/core/local/root_tree.dart';
import 'package:anj_cloud/core/ports/release_guard.dart';
import 'package:anj_cloud/core/state/manifest.dart';
import 'package:anj_cloud/core/state/model.dart';
import 'package:anj_cloud/core/sync/sync_cleanup.dart';
import 'package:anj_cloud/core/sync/sync_engine.dart';
import 'package:anj_cloud/platform/native/eviction_native.dart';
import 'package:anj_cloud/platform/native/native_root_fs.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:path/path.dart' as p;

import 'fakes.dart';

/// The root boundary with switches for a failing install or put-back (a
/// Windows sharing violation, an I/O error).
class _FlakyFs extends NativeRootFs {
  bool failInstall = false;
  int failRestores = 0;
  @override
  ReleaseGuard releaseGuard() => _FlakyGuard(this);
}

class _FlakyGuard extends EvictionNative {
  _FlakyGuard(this.boundary) : super(boundary);
  final _FlakyFs boundary;
  static const _violation = OSError('sharing violation', 32);

  @override
  void install(int root, String path, int stage, String name) {
    if (boundary.failInstall) {
      throw FileSystemException('fixture: install refused', path, _violation);
    }
    super.install(root, path, stage, name);
  }

  @override
  void restore(int root, String path, int stage, String name) {
    if (boundary.failRestores > 0) {
      boundary.failRestores--;
      throw FileSystemException('fixture: put-back refused', path, _violation);
    }
    super.restore(root, path, stage, name);
  }
}

/// Spec #62 fix round 1 (independent review of PR #71): a rename, a
/// replacement, freeing space and a failed install are no deletions; no
/// bytes only this device has are removed, and nothing accumulates.
void main() {
  setUpAll(() => SyncEngine.debugTopDeleteSettleAll = Duration.zero);
  tearDownAll(() => SyncEngine.debugTopDeleteSettleAll = null);
  late Directory fixture;
  late _FlakyFs fs;
  late RootTree tree;
  late Manifest store;
  late FakeCloud cloud;
  late SyncEngine engine;
  const dir = 'Documents/fix1';

  SyncEngine open() => SyncEngine(store, tree, cloud)
    ..deviceName = 'halo'
    ..wallClock = () => DateTime(2026, 12, 1, 9);

  setUp(() async {
    fixture = Directory.systemTemp.createTempSync('anj-fix1-');
    fs = _FlakyFs();
    tree = RootTree.setup(
      (Directory('${fixture.path}/files')..createSync()).path,
      'fix1',
      fs,
    );
    store = Manifest(Directory('${fixture.path}/profile'))
      ..setSetting('retention', 'local');
    cloud = FakeCloud();
    engine = open();
    tree.ensureDirectory(dir);
    await engine.tick();
  });
  tearDown(() {
    engine.close();
    fixture.deleteSync(recursive: true);
  });

  File local(String path) => File('${tree.root.path}/$path');
  List<String> staged() =>
      tree.staging.listSync().map((f) => p.basename(f.path)).toList()..sort();
  Iterable<Operation> artifacts(String path) => store.operations.values.where(
    (o) =>
        o.kind == 'artifact' &&
        (o.data['entryPath'] as String? ?? o.path) == path,
  );
  Future<String> synced(String name, String text) async {
    final path = '$dir/$name';
    local(path).writeAsStringSync(text, flush: true);
    await engine.tick();
    await engine.tick();
    expect(cloud.files[path], text.codeUnits);
    return path;
  }

  group('finding 3: a cloud replacement is no deletion', () {
    test('a failed install leaves the live file at its name; the next pass '
        'installs the new version', () async {
      final path = await synced('unchanged.txt', 'original bytes');
      cloud.put(path, 'remote newer bytes');
      fs.failInstall = true;
      await engine.tick();
      expect(local(path).readAsStringSync(), 'original bytes');
      expect(store.entries[path]!.status, contains('install refused'));
      expect(store.entries[path]!.preservedCopies, isEmpty);
      expect(staged().where((s) => s.startsWith('preserved-')), isEmpty);
      fs.failInstall = false;
      await engine.tick();
      expect(local(path).readAsStringSync(), 'remote newer bytes');
    });

    test('a crash between moving the file aside and the install puts it '
        'back at the next start', () async {
      final path = await synced('crash.txt', 'original bytes');
      final entry = store.entries[path]!;
      // What replaceOwned leaves when the process dies before installing.
      engine.preserve(entry, facts: const {'replacing': true});
      store.save();
      expect(local(path).existsSync(), isFalse);
      engine.close();
      store = Manifest(Directory('${fixture.path}/profile'));
      tree = RootTree(tree.root, tree.staging, fs);
      engine = open();
      expect(local(path).readAsStringSync(), 'original bytes');
      await engine.tick();
      expect(local(path).readAsStringSync(), 'original bytes');
      expect(cloud.files[path], 'original bytes'.codeUnits);
      expect(cloud.deletes, 0);
      expect(staged().where((s) => s.startsWith('preserved-')), isEmpty);
    });
  });

  group('finding 2: freeing space is no deletion', () {
    late String path;
    setUp(() async {
      path = await synced('blob.bin', 'original bytes');
      engine.setRetention(dir, Retention.cloud);
    });

    /// Pauses the next eviction after its quarantine; returns that file.
    Future<File> quarantined() async {
      File? held;
      engine.evictions.barrier = (point, op, _) {
        if (point != 'quarantined') return;
        held = engine.artifacts.resolve(op.staged!);
        throw const FileSystemException('fixture: paused after quarantine');
      };
      await engine.tick();
      engine.evictions.barrier = null;
      expect(local(path).existsSync(), isFalse);
      expect(held!.readAsStringSync(), 'original bytes');
      return held!;
    }

    test('a changed quarantine whose name was taken meanwhile becomes a '
        'conflict copy beside it; both versions sync', () async {
      final held = await quarantined();
      held.writeAsStringSync('edit saved after the rename', flush: true);
      local(path).writeAsStringSync('replacement bytes', flush: true);
      for (var i = 0; i < 3; i++) {
        await engine.tick();
      }
      expect(String.fromCharCodes(cloud.files[path]!), 'replacement bytes');
      final aside = cloud.files.keys.singleWhere(
        (k) => k.startsWith('$dir/blob (conflict halo 2026-12-01)'),
      );
      expect(
        String.fromCharCodes(cloud.files[aside]!),
        'edit saved after the rename',
      );
      expect(store.entries.values.where((e) => e.conflict != null), isEmpty);
      expect(cloud.deletes, 0);
    });

    test('a put-back that fails for a passing reason keeps the changed '
        'quarantine and retries', () async {
      final held = await quarantined();
      held.writeAsStringSync('edit saved while freeing', flush: true);
      fs.failRestores = 2;
      await engine.tick();
      expect(held.readAsStringSync(), 'edit saved while freeing');
      expect(
        store.operations.values.where((o) => o.kind == 'evict'),
        hasLength(1),
      );
      await engine.tick();
      expect(held.readAsStringSync(), 'edit saved while freeing');
      for (var i = 0; i < 3; i++) {
        await engine.tick();
      }
      expect(
        String.fromCharCodes(cloud.files[path]!),
        'edit saved while freeing',
      );
      expect(store.entries.values.where((e) => e.conflict != null), isEmpty);
    });
  });

  test('finding 5: a never-uploaded file deleted offline is removed in that '
      'pass, with no listing', () async {
    cloud.online = false;
    final path = '$dir/device-only.txt';
    local(path).writeAsStringSync('device-only bytes', flush: true);
    await engine.tick(remote: RemotePolicy.never);
    expect(store.entries[path]!.etag, isNull);
    final result = engine.applyBulk('delete', [
      {
        'path': path,
        'kind': 'file',
        'selectionVersion': engine.selectionVersion(store.entries[path]!),
      },
    ]);
    expect(result['undoable'], isFalse);
    await engine.tick();
    expect(local(path).existsSync(), isFalse);
    expect(store.entries.containsKey(path), isFalse);
    expect(store.operations.values.where((o) => o.path == path), isEmpty);
    expect(staged(), isEmpty);
  });

  group('finding 6: nothing accumulates on a live row', () {
    test('two devices saving the same bytes: the downloaded copy is not '
        'kept', () async {
      final path = await synced('same.txt', 'before');
      local(path).writeAsStringSync('same edit', flush: true);
      cloud.put(path, 'same edit');
      await engine.tick();
      await engine.tick();
      expect(store.entries[path]!.status, 'current local');
      expect(
        artifacts(path).where((o) => o.data['role'] == 'conflict'),
        isEmpty,
      );
      expect(staged(), isEmpty);
    });

    test('a failed download leaves no partial copy; the retry downloads '
        'afresh', () async {
      final path = '$dir/remote.txt';
      cloud.put(path, 'remote bytes');
      cloud.failDownloads = 2;
      await engine.tick();
      await engine.tick();
      expect(artifacts(path), isEmpty);
      expect(staged(), isEmpty);
      await engine.tick();
      expect(local(path).readAsStringSync(), 'remote bytes');
      expect(artifacts(path).where((o) => o.phase != 'complete'), isEmpty);
    });
  });

  test('purge state survives: the pending list and the owed shared sweep are '
      'kept in settings', () {
    // Desktop: no phone folders, so no shared sweep is ever owed.
    expect(store.setting('cleanupSharedSweepOwedV1'), isNull);
    expect(jsonDecode(store.setting(SyncCleanup.purgeKey)!)['step'], 'done');
  });
}
