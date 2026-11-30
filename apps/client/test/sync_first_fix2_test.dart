import 'dart:io';

import 'package:anj_cloud/core/local/root_tree.dart';
import 'package:anj_cloud/core/state/manifest.dart';
import 'package:anj_cloud/core/state/model.dart';
import 'package:anj_cloud/core/sync/sync_engine.dart';
import 'package:anj_cloud/platform/native/native_root_fs.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:path/path.dart' as p;

import 'fakes.dart';

/// Spec #62 fix round 2 (independent re-review of PR #71 at b372d33b): when
/// the engine cannot read or cannot decide, it keeps the bytes and retries;
/// a free-space release, a replacement and an unacknowledged upload are no
/// deletions.
void main() {
  setUpAll(() => SyncEngine.debugTopDeleteSettleAll = Duration.zero);
  tearDownAll(() => SyncEngine.debugTopDeleteSettleAll = null);
  late Directory fixture;
  late RootTree tree;
  late Manifest store;
  late FakeCloud cloud;
  late SyncEngine engine;
  const dir = 'Documents/fix2';

  SyncEngine open() => SyncEngine(store, tree, cloud)
    ..deviceName = 'halo'
    ..wallClock = () => DateTime(2026, 12, 1, 9);

  setUp(() async {
    fixture = Directory.systemTemp.createTempSync('anj-fix2-');
    tree = RootTree.setup(
      (Directory('${fixture.path}/files')..createSync()).path,
      'fix2',
      NativeRootFs(),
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
  Future<String> synced(String name, String text) async {
    final path = '$dir/$name';
    local(path).writeAsStringSync(text, flush: true);
    await engine.tick();
    await engine.tick();
    expect(cloud.files[path], text.codeUnits);
    return path;
  }

  test('fix 2: a save that lands after a quarantine was found equal to the '
      'cloud and before its unlink is kept (a conflict copy beside the '
      'recreated name)', () async {
    final path = await synced('blob.bin', 'original bytes');
    engine.setRetention(dir, Retention.cloud);
    File? held;
    engine.evictions.barrier = (point, op, _) {
      if (point != 'quarantined') return;
      held = engine.artifacts.resolve(op.staged!);
      throw const FileSystemException('fixture: paused after quarantine');
    };
    await engine.tick();
    expect(held!.readAsStringSync(), 'original bytes');
    // The name is taken again meanwhile; the quarantine still equals the
    // cloud version, so the next pass would release it.
    local(path).writeAsStringSync('replacement bytes', flush: true);
    const late = 'editor save after the comparison';
    // A real writer in another process saves at the moment between the
    // comparison and the unlink (the release guard sees it), ...
    final trigger = File('${fixture.path}/trigger');
    final child = await Process.start('python3', [
      '-c',
      'import os,sys,time; p=sys.argv[1]\n'
          'while not os.path.exists(p): time.sleep(.002)\n'
          'path=open(p).read();f=os.open(path,os.O_WRONLY|os.O_TRUNC);'
          'os.write(f,sys.argv[2].encode());os.close(f)',
      trigger.path,
      late,
    ]);
    addTearDown(() => child.kill());
    var broken = false;
    engine.evictions.barrier = (point, op, fd) {
      if (point != 'before-equal-unlink') return;
      trigger.writeAsStringSync(
        p.join(tree.staging.path, p.basename(op.staged!)),
      );
      final deadline = DateTime.now().add(const Duration(seconds: 15));
      while (DateTime.now().isBefore(deadline)) {
        try {
          engine.artifacts.native.valid(fd);
        } on FileSystemException {
          broken = true;
          break;
        }
        sleep(const Duration(milliseconds: 1));
      }
    };
    // ... or, where the unlink is an ordinary queued one, just before it.
    engine.cleanup.area.unlinkHook = (target, type) {
      if (p.basename(target) == p.basename(held!.path)) {
        File(target).writeAsStringSync(late, flush: true);
      }
      if (type == FileSystemEntityType.directory) {
        Directory(target).deleteSync(recursive: true);
      } else {
        File(target).deleteSync();
      }
    };
    await engine.tick();
    engine.evictions.barrier = null;
    if (broken) {
      expect(await child.exitCode.timeout(const Duration(seconds: 15)), 0);
    }
    for (var i = 0; i < 4; i++) {
      await engine.tick();
    }
    expect(String.fromCharCodes(cloud.files[path]!), 'replacement bytes');
    final asides = cloud.files.keys
        .where((k) => k.startsWith('$dir/blob (conflict halo 2026-12-01)'))
        .toList();
    expect(asides, hasLength(1), reason: cloud.files.keys.join(', '));
    expect(String.fromCharCodes(cloud.files[asides.single]!), late);
    expect(cloud.deletes, 0);
  });

  test('fix 3: an upload whose response was lost may be in the cloud: its '
      'offline delete waits for the gateway and is sent there', () async {
    final path = '$dir/ack-lost.txt';
    local(path).writeAsStringSync('uploaded, response lost', flush: true);
    cloud.loseNextUploadAcknowledgement = true;
    await engine.tick();
    expect(cloud.files[path], 'uploaded, response lost'.codeUnits);
    expect(store.entries[path]!.etag, isNull);
    expect(engine.operation(path, 'upload')!.data['dispatchState'], 'started');
    cloud.online = false;
    engine.applyBulk('delete', [
      {
        'path': path,
        'kind': 'file',
        'selectionVersion': engine.selectionVersion(store.entries[path]!),
      },
    ]);
    await engine.tick();
    expect(engine.operation(path, 'delete'), isNotNull);
    cloud.online = true;
    for (var i = 0; i < 4; i++) {
      await engine.tick();
    }
    expect(
      cloud.files.containsKey(path),
      isFalse,
      reason:
          '${store.entries[path]?.toJson()} ${store.operations.values.where((o) => o.path == path).map((o) => '${o.kind} ${o.phase} ${o.expectedEtag} ${o.data}').toList()}',
    );
    expect(local(path).existsSync(), isFalse);
    expect(store.entries.containsKey(path), isFalse);
  });

  test('fix 4: a replacement interrupted after its install: the next pass '
      'establishes the new version and removes the set-aside copy', () async {
    final path = await synced('installed.txt', 'original bytes');
    cloud.put(path, 'installed bytes');
    final incoming = await engine.remoteCopy(
      (await cloud.snapshot()).singleWhere((item) => item.path == path),
      'download',
    );
    final entry = store.entries[path]!;
    // What replaceOwned leaves when the process dies after the install.
    engine.preserve(entry, facts: const {'replacing': true});
    final rollback = File(entry.preservedCopies.single);
    engine.installOwned(path, incoming);
    store.save();
    engine.close();
    store = Manifest(Directory('${fixture.path}/profile'));
    tree = RootTree(tree.root, tree.staging, NativeRootFs());
    engine = open();
    expect(local(path).readAsStringSync(), 'installed bytes');
    for (var i = 0; i < 3; i++) {
      await engine.tick();
    }
    expect(local(path).readAsStringSync(), 'installed bytes');
    expect(rollback.existsSync(), isFalse);
    expect(store.entries[path]!.preservedCopies, isEmpty);
    expect(
      store.operations.values.where((o) => o.data['replacing'] == true),
      isEmpty,
    );
    expect(staged().where((s) => s.startsWith('preserved-')), isEmpty);
    expect(cloud.files.keys.where((k) => k.contains('(conflict ')), isEmpty);
    expect(cloud.deletes, 0);
  });
}
