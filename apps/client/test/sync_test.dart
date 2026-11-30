import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:path/path.dart' as p;
import 'package:anj_cloud/core/state/manifest.dart';
import 'package:anj_cloud/core/state/model.dart';
import 'package:anj_cloud/core/local/root_tree.dart';
import 'package:anj_cloud/core/sync/evictions.dart' show openedCopyKept;
import 'package:anj_cloud/core/sync/sync_engine.dart';
import 'package:anj_cloud/platform/native/native_root_fs.dart';

import 'fakes.dart';

void main() {
  // Deletions under Documents here are not about the settle time of spec
  // #34 P7 (H1); top_folders_test.dart covers it.
  setUpAll(() => SyncEngine.debugTopDeleteSettleAll = Duration.zero);
  tearDownAll(() => SyncEngine.debugTopDeleteSettleAll = null);
  late Directory fixture;
  late RootTree tree;
  late Manifest store;
  late FakeCloud cloud;
  late SyncEngine engine;
  RootTree newTree(String name) {
    final parent = Directory('${fixture.path}/$name')..createSync();
    return RootTree.setup(parent.path, name, NativeRootFs());
  }

  setUp(() {
    fixture = Directory.systemTemp.createTempSync('anj-client-test-');
    tree = newTree('a');
    store = Manifest(Directory('${fixture.path}/profile-a'));
    store.setSetting('retention', 'local');
    cloud = FakeCloud();
    engine = SyncEngine(store, tree, cloud);
  });
  tearDown(() {
    engine.close();
    fixture.deleteSync(recursive: true);
  });
  File local(String path) => File('${tree.root.path}/$path');
  Future<void> baseline([String path = 'Documents/note.txt']) async {
    local(path).writeAsStringSync('original');
    await engine.tick();
  }

  test(
    'recursively uploads arbitrary nested folders and modified files',
    () async {
      tree.ensureDirectory('Music/Albums/Deep');
      final file = local('Music/Albums/Deep/track.txt')
        ..writeAsStringSync('first');
      await engine.tick();
      expect(
        String.fromCharCodes(cloud.files['Music/Albums/Deep/track.txt']!),
        'first',
      );
      file.writeAsStringSync('second');
      await engine.tick();
      expect(
        String.fromCharCodes(cloud.files['Music/Albums/Deep/track.txt']!),
        'second',
      );
    },
  );
  test(
    'offline filesystem deletion survives restart and uses old version',
    () async {
      await baseline();
      local('Documents/note.txt').deleteSync();
      cloud.online = false;
      await engine.tick();
      expect(store.operations.values.any((o) => o.kind == 'delete'), isTrue);
      engine.close();
      store = Manifest(Directory('${fixture.path}/profile-a'));
      tree = RootTree(
        Directory('${fixture.path}/a/anj-cloud'),
        Directory('${fixture.path}/a/.anj-cloud-a'),
        NativeRootFs(),
      );
      cloud.online = true;
      engine = SyncEngine(store, tree, cloud);
      await engine.tick();
      expect(cloud.files.containsKey('Documents/note.txt'), isFalse);
      expect(cloud.deletes, 1);
    },
  );
  test('remote recursive deletion clears metadata and removes only empty local directories', () async {
    tree.ensureDirectory('Documents/Gone/Nested');
    local('Documents/Gone/Nested/child.txt')
        .writeAsStringSync('safe retained bytes');
    await engine.tick();
    await engine.tick();
    cloud.files.removeWhere((path, _) => path.startsWith('Documents/Gone/'));
    cloud.directories.removeWhere(
      (path) => path == 'Documents/Gone' || path.startsWith('Documents/Gone/'),
    );
    cloud.versions.removeWhere(
      (path, _) =>
          path == 'Documents/Gone' || path.startsWith('Documents/Gone/'),
    );
    await engine.tick();
    expect(Directory('${tree.root.path}/Documents/Gone').existsSync(), isFalse);
    // Deleted means gone (spec #62): no row, no copy.
    expect(
      store.entries.keys.where((k) => k.startsWith('Documents/Gone')),
      isEmpty,
    );
    expect(
      tree.staging.listSync().where(
        (f) => f.path.split('/').last.startsWith('preserved-'),
      ),
      isEmpty,
    );
    await engine.tick();
    expect(cloud.directories.contains('Documents/Gone'), isFalse);
    expect(
      cloud.files.keys.any((path) => path.startsWith('Documents/Gone/')),
      isFalse,
    );
  });
  test('remote deleted folder with a new local descendant: the deletion wins, '
      'nothing is uploaded (spec #62)', () async {
    tree.ensureDirectory('Documents/Gone');
    await engine.tick();
    await engine.tick();
    cloud.directories.remove('Documents/Gone');
    cloud.versions.remove('Documents/Gone');
    local('Documents/Gone/new.txt').writeAsStringSync('unuploaded');
    await engine.tick();
    await engine.tick();
    expect(local('Documents/Gone/new.txt').existsSync(), isFalse);
    expect(Directory('${tree.root.path}/Documents/Gone').existsSync(), isFalse);
    expect(store.entries.values.where((e) => e.conflict != null), isEmpty);
    expect(cloud.files.containsKey('Documents/Gone/new.txt'), isFalse);
    expect(cloud.directories.contains('Documents/Gone'), isFalse);
  });
  test('empty directory removal refuses changed identity, unknown contents and symlink parents', () async {
    tree.ensureDirectory('Documents/Nonempty');
    local('Documents/Nonempty/unknown.txt').writeAsStringSync('keep');
    final identity = (await tree.snapshot())['Documents/Nonempty']!.identity!;
    expect(
      () => tree.removeEmptyDirectory('Documents/Nonempty', identity),
      throwsA(isA<FileSystemException>()),
    );
    tree.ensureDirectory('Documents/Empty');
    expect(
      () => tree.removeEmptyDirectory('Documents/Empty', identity),
      throwsA(isA<FileSystemException>()),
    );
    final outside = Directory('${fixture.path}/outside')..createSync();
    Directory('${outside.path}/empty').createSync();
    Link('${tree.root.path}/Documents/alias').createSync(outside.path);
    expect(
      () => tree.removeEmptyDirectory('Documents/alias/empty', identity),
      throwsA(isA<FileSystemException>()),
    );
    expect(Directory('${outside.path}/empty').existsSync(), isTrue);
    expect(local('Documents/Nonempty/unknown.txt').readAsStringSync(), 'keep');
  });
  test('opening a cloud-only file is not editing; a changed working copy is pinned with a truthful Cloud pending status', () async {
    // Documents itself never takes the legacy Cloud choice (spec #34 P7).
    store.setSetting('retention', 'cloud');
    cloud.put('Library/open.txt', 'remote bytes');
    await engine.tick();
    final path = await engine.openFile('Library/open.txt');
    expect(File(path).readAsStringSync(), 'remote bytes');
    expect(local('Library/open.txt').existsSync(), isFalse);
    await engine.tick();
    // Decisions #183/#184: an unchanged copy is not an edit; the Cloud row
    // explains the opened copy it keeps.
    expect(store.entries['Library/open.txt']!.status, openedCopyKept);
    File(path).writeAsStringSync('edited bytes', flush: true);
    await engine.tick();
    expect(
      store.entries['Library/open.txt']!.status,
      contains('Cloud pending'),
    );
    expect(store.entries['Library/open.txt']!.status, contains('pinned'));
    expect(File(path).readAsStringSync(), 'edited bytes');
  });
  test('a local delete beats a remote edit (spec #62)', () async {
    await baseline();
    local('Documents/note.txt').deleteSync();
    cloud.put('Documents/note.txt', 'remote edit');
    await engine.tick();
    expect(cloud.deletes, 1);
    expect(cloud.files.containsKey('Documents/note.txt'), isFalse);
    expect(store.entries.containsKey('Documents/note.txt'), isFalse);
  });
  test(
    'a remote deletion beats unsynchronized local edits and never reuploads '
    'them (spec #62)',
    () async {
      await baseline();
      local('Documents/note.txt').writeAsStringSync('local edit');
      cloud.remove('Documents/note.txt');
      await engine.tick();
      await engine.tick();
      expect(cloud.files.containsKey('Documents/note.txt'), isFalse);
      expect(local('Documents/note.txt').existsSync(), isFalse);
      expect(store.entries.containsKey('Documents/note.txt'), isFalse);
    },
  );
  test(
    'simultaneous edits keep both as files: the cloud\'s at the name, this '
    'device\'s beside it (spec #62)',
    () async {
      await baseline();
      local('Documents/note.txt').writeAsStringSync('local edit');
      cloud.put('Documents/note.txt', 'remote edit');
      await engine.tick();
      await engine.tick();
      final e = store.entries['Documents/note.txt']!;
      expect(e.conflict, isNull);
      expect(e.remoteCopy, isNull);
      expect(local(e.path).readAsStringSync(), 'remote edit');
      final aside = store.entries.keys.singleWhere(
        (k) => k.startsWith('Documents/note (conflict '),
      );
      expect(local(aside).readAsStringSync(), 'local edit');
      expect(String.fromCharCodes(cloud.files[aside]!), 'local edit');
    },
  );
  test('missing root pauses without creating mass-deletion intents', () async {
    await baseline();
    tree.root.renameSync('${fixture.path}/a/moved');
    await engine.tick();
    expect(engine.message, contains('Paused'));
    expect(store.operations.values.any((o) => o.kind == 'delete'), isFalse);
    expect(cloud.deletes, 0);
  });
  test(
    'symlinks are ignored without a row and without reading their targets '
    '(spec #62)',
    () async {
      final outside = File('${fixture.path}/outside')
        ..writeAsStringSync('outside private bytes');
      Link('${tree.root.path}/escape').createSync(outside.path);
      await engine.tick();
      expect(store.entries.containsKey('escape'), isFalse);
      expect(cloud.files.containsKey('escape'), isFalse);
      expect(outside.readAsStringSync(), 'outside private bytes');
    },
  );
  test('native installation refuses overwrite and symlink parent', () async {
    final stage = tree.newStagedFile()..writeAsStringSync('incoming');
    local('Documents/existing').writeAsStringSync('keep');
    expect(
      () => tree.installAbsent('Documents/existing', stage),
      throwsA(isA<FileSystemException>()),
    );
    expect(local('Documents/existing').readAsStringSync(), 'keep');
    final outside = Directory('${fixture.path}/outside')..createSync();
    Link('${tree.root.path}/link').createSync(outside.path);
    expect(
      () => tree.installAbsent('link/new', stage),
      throwsA(isA<FileSystemException>()),
    );
    expect(File('${outside.path}/new').existsSync(), isFalse);
  });
  test('failed uploads preserve source and do not advance baseline', () async {
    local('Documents/note.txt').writeAsStringSync('pending');
    cloud.failUpload = true;
    await engine.tick();
    expect(local('Documents/note.txt').readAsStringSync(), 'pending');
    expect(store.entries['Documents/note.txt']!.baselineHash, isNull);
    expect(store.operations.values.any((o) => o.kind == 'upload'), isTrue);
  });
  test(
    'Cloud releases proven clean local bytes without remote deletion',
    () async {
      // Documents itself is never Cloud-only (spec #34 P7).
      tree.ensureDirectory('Documents/Cloud');
      await baseline('Documents/Cloud/note.txt');
      engine.setRetention('Documents/Cloud', Retention.cloud);
      await engine.tick();
      expect(local('Documents/Cloud/note.txt').existsSync(), isFalse);
      expect(cloud.deletes, 0);
      expect(
        String.fromCharCodes(cloud.files['Documents/Cloud/note.txt']!),
        'original',
      );
      expect(store.entries['Documents/Cloud/note.txt']!.status, 'cloud-only');
      expect(store.operations.values.any((o) => o.kind == 'evict'), isFalse);
      expect(tree.staging.listSync(), isEmpty);
      await engine.tick();
      expect(cloud.deletes, 0);
    },
  );
  test('second Cloud profile sees recursive entries without fake placeholder files', () async {
    // Documents itself never takes the legacy Cloud choice (spec #34 P7).
    tree.ensureDirectory('Library');
    await baseline('Library/note.txt');
    final b = newTree('b');
    final db = Manifest(Directory('${fixture.path}/profile-b'));
    db.setSetting('retention', 'cloud');
    final second = SyncEngine(db, b, cloud);
    try {
      await second.tick();
      expect(db.entries['Library/note.txt']!.status, 'cloud-only');
      expect(File('${b.root.path}/Library/note.txt').existsSync(), isFalse);
    } finally {
      second.close();
    }
  });
  test(
    'working copy edits synchronize without root reverting them later',
    () async {
      await baseline();
      final opened = File(await engine.openFile('Documents/note.txt'));
      opened.writeAsStringSync('editor change');
      await engine.tick();
      await engine.tick();
      expect(
        String.fromCharCodes(cloud.files['Documents/note.txt']!),
        'editor change',
      );
      expect(local('Documents/note.txt').readAsStringSync(), 'editor change');
    },
  );
  test(
    'folder deletion stays pending before server concurrency qualification',
    () async {
      // An ordinary folder: deleting Documents itself is never sent
      // (spec #34 P7).
      tree.ensureDirectory('Library');
      await baseline('Library/note.txt');
      await engine.tick();
      Directory('${tree.root.path}/Library').deleteSync(recursive: true);
      await engine.tick();
      expect(cloud.files.containsKey('Library/note.txt'), isTrue);
      expect(
        store.entries['Library']!.status,
        contains('awaiting server proof'),
      );
      expect(cloud.deletes, 0);
    },
  );
  test('interrupted preserve recovers as internal absence rather than external deletion', () async {
    await baseline();
    final e = store.entries['Documents/note.txt']!;
    final preserved = tree.newStagedFile('crash');
    final op = Operation(
      uniqueId(),
      'preserve',
      e.path,
      expectedEtag: e.etag,
      staged: preserved.path,
    );
    store.operations[op.id] = op;
    store.save();
    tree.native.quarantine(tree.fd, e.path, preserved.path);
    await engine.tick();
    expect(cloud.deletes, 0);
    expect(local(e.path).readAsStringSync(), 'original');
    // The replayed copy is no Recovery copy (spec #62): it goes.
    expect(e.preservedCopies, isEmpty);
    expect(preserved.existsSync(), isFalse);
  });
  test('late writes through an open descriptor after a replacement are not '
      'kept (spec #62: no copy, no conflict)', () async {
    await baseline();
    final held = local('Documents/note.txt').openSync(mode: FileMode.append);
    try {
      cloud.put('Documents/note.txt', 'remote replacement');
      await engine.tick();
      held.writeStringSync(' late local edit');
      held.flushSync();
      await engine.tick();
      final entry = store.entries['Documents/note.txt']!;
      expect(entry.conflict, isNull);
      expect(entry.preservedCopies, isEmpty);
      expect(local(entry.path).readAsStringSync(), 'remote replacement');
      expect(
        String.fromCharCodes(cloud.files['Documents/note.txt']!),
        'remote replacement',
      );
      expect(
        tree.staging.listSync().where(
          (f) => p.basename(f.path).startsWith('preserved-'),
        ),
        isEmpty,
      );
    } finally {
      held.closeSync();
    }
  });
  test('explicit Delete everywhere removes the local source and never '
      'resurrects it; a late write leaves nothing behind (spec #62)', () async {
    await baseline();
    final held = local('Documents/note.txt').openSync(mode: FileMode.append);
    try {
      engine.requestDelete('Documents/note.txt');
      await engine.tick();
      expect(local('Documents/note.txt').existsSync(), isFalse);
      expect(cloud.files.containsKey('Documents/note.txt'), isFalse);
      held.writeStringSync(' late editor write');
      held.flushSync();
      await engine.tick();
      expect(cloud.files.containsKey('Documents/note.txt'), isFalse);
      expect(store.entries.containsKey('Documents/note.txt'), isFalse);
      expect(
        store.operations.values.where(
          (op) => op.kind == 'trash' || op.path == 'Documents/note.txt',
        ),
        isEmpty,
      );
    } finally {
      held.closeSync();
    }
  });
  test(
    'lost upload acknowledgement clears its intent before a later edit',
    () async {
      cloud.loseNextUploadAcknowledgement = true;
      local('Documents/note.txt').writeAsStringSync('first accepted');
      await engine.tick();
      expect(store.operations.values.any((op) => op.kind == 'upload'), isTrue);
      await engine.tick();
      expect(store.operations.values.any((op) => op.kind == 'upload'), isFalse);
      local('Documents/note.txt').writeAsStringSync('second edit');
      await engine.tick();
      expect(
        String.fromCharCodes(cloud.files['Documents/note.txt']!),
        'second edit',
      );
      expect(store.entries['Documents/note.txt']!.conflict, isNull);
    },
  );
  test(
    'a newer local edit is preserved across interrupted-upload recovery',
    () async {
      await baseline();
      cloud.loseNextUploadAcknowledgement = true;
      local('Documents/note.txt')
          .writeAsStringSync('accepted before lost acknowledgement');
      await engine.tick();
      local('Documents/note.txt').writeAsStringSync('newer local edit');
      await engine.tick();
      expect(
        String.fromCharCodes(cloud.files['Documents/note.txt']!),
        'newer local edit',
      );
      expect(store.entries['Documents/note.txt']!.conflict, isNull);
      expect(store.operations.values.any((op) => op.kind == 'upload'), isFalse);
    },
  );
  test('sync engine refuses persisted root/profile overlap before scanning SQLite files', () {
    final nested = Manifest(
      Directory('${tree.root.path}/nested-private-profile'),
    );
    try {
      expect(
        () => SyncEngine(nested, tree, cloud),
        throwsA(isA<FileSystemException>()),
      );
    } finally {
      nested.close();
    }
  });
  test('an interrupted upload meeting another cloud version resolves by '
      'itself (spec #62), with no private path in the manifest', () async {
    cloud.loseNextUploadAcknowledgement = true;
    local('Documents/note.txt').writeAsStringSync('local accepted bytes');
    await engine.tick();
    cloud.put('Documents/note.txt', 'different remote bytes');
    await engine.tick();
    await engine.tick();
    for (final table in ['entries', 'operations']) {
      for (final row in store.db.select('SELECT body FROM $table')) {
        expect((row['body'] as String).contains('/proc/self/fd/'), isFalse);
      }
    }
    final row = store.entries['Documents/note.txt']!;
    expect(row.conflict, isNull);
    expect(row.remoteCopy, isNull);
    expect(local(row.path).readAsStringSync(), 'different remote bytes');
    final aside = store.entries.keys.singleWhere(
      (k) => k.startsWith('Documents/note (conflict '),
    );
    expect(local(aside).readAsStringSync(), 'local accepted bytes');
  });
}
