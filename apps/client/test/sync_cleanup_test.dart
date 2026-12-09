import 'dart:convert';
import 'dart:io';

import 'package:anj_cloud/core/local/root_tree.dart';
import 'package:anj_cloud/core/state/manifest.dart';
import 'package:anj_cloud/core/state/model.dart';
import 'package:anj_cloud/core/sync/device_trash.dart';
import 'package:anj_cloud/core/sync/entry_projection.dart';
import 'package:anj_cloud/core/sync/sync_cleanup.dart';
import 'package:anj_cloud/core/sync/sync_engine.dart';
import 'package:anj_cloud/core/sync/sync_schedule.dart';
import 'package:anj_cloud/platform/native/native_root_fs.dart';
import 'package:anj_cloud/ui/library_view.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:path/path.dart' as p;

import 'fakes.dart';

/// [FakeCloud] whose folder deletion works (the shipped gateway's).
class _FolderCloud extends FakeCloud {
  @override
  bool get safeFolderDeletion => true;

  @override
  Future<void> deleteFolder(
    String path, {
    required Map<String, String> versions,
  }) async {
    check();
    if (this.versions[path] != versions[path]) {
      throw const CloudFailure('changed', status: 412);
    }
    for (final key in files.keys.toList()) {
      if (p.posix.isWithin(path, key)) remove(key);
    }
    directories.removeWhere((d) => d == path || p.posix.isWithin(path, d));
    this.versions.removeWhere((d, _) => d == path || p.posix.isWithin(path, d));
  }
}

/// A second name [link] for [existing]: `ln` on Linux and macOS, `mklink /H`
/// on Windows (no elevation needed; mklink reads '/' as a switch).
void _hardLink(String existing, String link) {
  final result = Platform.isWindows
      ? Process.runSync('cmd', [
          '/d',
          '/c',
          'mklink',
          '/H',
          p.normalize(link),
          p.normalize(existing),
        ])
      : Process.runSync('ln', [existing, link]);
  expect(result.exitCode, 0, reason: '${result.stdout}${result.stderr}');
}

/// Whether this process can make symbolic links. On Windows that needs
/// SeCreateSymbolicLinkPrivilege (elevation or Developer Mode), which the
/// client's unelevated process does not normally have.
final bool _canSymlink = () {
  if (!Platform.isWindows) return true;
  final probe = Directory.systemTemp.createTempSync('anj-link-probe-');
  final target = File('${probe.path}/target')..writeAsStringSync('');
  final link = Link('${probe.path}/link');
  try {
    link.createSync(target.path);
    link.deleteSync();
    return true;
  } on FileSystemException {
    return false;
  } finally {
    target.deleteSync();
    probe.deleteSync();
  }
}();

/// The skip reason of a symlink fixture where links cannot be made.
Object get _symlinks => _canSymlink
    ? false
    : 'this Windows process cannot create symlinks '
          '(SeCreateSymbolicLinkPrivilege: elevation or Developer Mode)';

/// Spec #62: deleted means gone, no stuck rows.
void main() {
  setUpAll(() => SyncEngine.debugTopDeleteSettleAll = Duration.zero);
  tearDownAll(() => SyncEngine.debugTopDeleteSettleAll = null);
  late Directory fixture;
  late RootTree tree;
  late Manifest store;
  late _FolderCloud cloud;
  late SyncEngine engine;
  const dir = 'Documents/work';

  /// Everything outside the private area the tests must never see change.
  late Directory outside;

  setUp(() async {
    fixture = Directory.systemTemp.createTempSync('anj-cleanup-');
    outside = Directory('${fixture.path}/outside')..createSync();
    tree = RootTree.setup(
      (Directory('${fixture.path}/files')..createSync()).path,
      'cleanup',
      NativeRootFs(),
    );
    store = Manifest(Directory('${fixture.path}/profile'))
      ..setSetting('retention', 'local');
    cloud = _FolderCloud();
    engine = SyncEngine(store, tree, cloud)
      ..deviceName = 'halo'
      ..wallClock = () => DateTime(2026, 11, 30, 9);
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
  Iterable<Operation> ops([String? kind]) =>
      store.operations.values.where((o) => kind == null || o.kind == kind);
  Future<Map<String, dynamic>> row(String path) async =>
      Map<String, dynamic>.from(
        jsonDecode(jsonEncode(await projectEntry(engine, store.entries[path]!)))
            as Map,
      );
  Future<void> settle() async {
    await engine.tick();
    await engine.tick();
  }

  Future<String> synced(String name, String text) async {
    final path = '$dir/$name';
    local(path).parent.createSync(recursive: true);
    local(path).writeAsStringSync(text, flush: true);
    await settle();
    expect(cloud.files[path], text.codeUnits);
    return path;
  }

  Map<String, Object?> delete(List<String> paths) =>
      engine.applyBulk('delete', [
        for (final path in paths)
          {
            'path': path,
            'kind': store.entries[path]!.kind.name,
            'selectionVersion': engine.selectionVersion(store.entries[path]!),
          },
      ]);

  bool noTrace(String path) =>
      store.entries.keys.every((k) => k != path && !p.isWithin(path, k)) &&
      ops().every(
        (o) =>
            o.path != path &&
            !p.isWithin(path, o.path) &&
            (o.data['entryPath'] as String? ?? o.path) != path,
      );

  group('the private area is the only thing cleanup deletes', () {
    late PrivateArea area;
    setUp(() => area = engine.cleanup.area);

    String stagedName(String role) =>
        p.join(tree.staging.path, '$role-${'ab' * 16}');

    test('a name directly in staging is removed', () {
      final name = stagedName('download');
      File(name).writeAsStringSync('staged');
      expect(area.unlink(name), PrivateUnlink.removed);
      expect(File(name).existsSync(), isFalse);
      expect(area.unlink(name), PrivateUnlink.absent);
    });

    test('a root file, an outside file, another profile\'s staging and a '
        'traversal are never touched', () {
      final rootFile = local('$dir/keep.txt')..writeAsStringSync('root');
      final elsewhere = File('${outside.path}/keep.txt')
        ..writeAsStringSync('outside');
      final other = Directory('${fixture.path}/.anj-cloud-staging-otherpro')
        ..createSync();
      final otherFile = File('${other.path}/download-${'cd' * 16}')
        ..writeAsStringSync('other profile');
      for (final target in [
        rootFile.path,
        elsewhere.path,
        otherFile.path,
        '${tree.staging.path}/../outside/keep.txt',
        '${tree.staging.path}/..',
        '..',
        '',
      ]) {
        expect(area.unlink(target), PrivateUnlink.outside, reason: target);
      }
      expect(rootFile.readAsStringSync(), 'root');
      expect(elsewhere.readAsStringSync(), 'outside');
      expect(otherFile.readAsStringSync(), 'other profile');
    });

    test('a symlink in staging goes as a link; its target stays', () {
      final file = File('${outside.path}/target.txt')
        ..writeAsStringSync('target');
      final folder = Directory('${outside.path}/folder')..createSync();
      File('${folder.path}/inside.txt').writeAsStringSync('inside');
      final toFile = stagedName('download');
      final toFolder = stagedName('working');
      Link(toFile).createSync(file.path);
      Link(toFolder).createSync(folder.path);
      expect(area.unlink(toFile), PrivateUnlink.removed);
      expect(area.unlink(toFolder), PrivateUnlink.removed);
      expect(
        FileSystemEntity.typeSync(toFile, followLinks: false),
        FileSystemEntityType.notFound,
      );
      expect(file.readAsStringSync(), 'target');
      expect(File('${folder.path}/inside.txt').readAsStringSync(), 'inside');
    }, skip: _symlinks);

    test('a folder in staging goes without following a link inside it', () {
      final file = File('${outside.path}/target.txt')
        ..writeAsStringSync('target');
      final folder = Directory(stagedName('folder'))..createSync();
      Link('${folder.path}/link').createSync(file.path);
      Link('${folder.path}/up').createSync(outside.path);
      expect(area.unlink(folder.path), PrivateUnlink.removed);
      expect(folder.existsSync(), isFalse);
      expect(file.readAsStringSync(), 'target');
      expect(outside.existsSync(), isTrue);
    }, skip: _symlinks);

    test('a hard link to an outside or root name: that name keeps its '
        'bytes', () {
      final elsewhere = File('${outside.path}/linked.txt')
        ..writeAsStringSync('outside bytes');
      final rootFile = local('$dir/linked.txt')
        ..writeAsStringSync('root bytes');
      final a = stagedName('download');
      final b = stagedName('preserved');
      _hardLink(elsewhere.path, a);
      _hardLink(rootFile.path, b);
      expect(area.unlink(a), PrivateUnlink.removed);
      expect(area.unlink(b), PrivateUnlink.removed);
      expect(elsewhere.readAsStringSync(), 'outside bytes');
      expect(rootFile.readAsStringSync(), 'root bytes');
    });

    test('a link outside that points into staging is not followed in', () {
      final inside = File(stagedName('download'))..writeAsStringSync('mine');
      final link = Link('${outside.path}/into-staging')
        ..createSync(tree.staging.path);
      expect(
        area.unlink('${link.path}/${p.basename(inside.path)}'),
        PrivateUnlink.outside,
      );
      expect(inside.readAsStringSync(), 'mine');
    }, skip: _symlinks);
  });

  group('cleanup rule', () {
    test('row 1: a folder deleted in the cloud and a file moved out of the '
        'root are gone in one pass, with every private name', () async {
      for (var i = 0; i < 24; i++) {
        local('$dir/tree/${i % 3}/f$i.txt')
          ..parent.createSync(recursive: true)
          ..writeAsStringSync('file $i');
      }
      final moved = await synced('moved.txt', 'moved out');
      await settle();
      expect(cloud.files.keys.where((k) => k.startsWith('$dir/tree/')), hasLength(24));
      // Device B deletes the folder in the cloud; this device's user moves
      // a synced file out of the root, on the same filesystem.
      for (final key in cloud.files.keys.toList()) {
        if (key.startsWith('$dir/tree/')) cloud.remove(key);
      }
      cloud.directories.removeWhere((d) => d.startsWith('$dir/tree'));
      cloud.versions.removeWhere((d, _) => d.startsWith('$dir/tree'));
      local(moved).renameSync('${outside.path}/moved.txt');
      await engine.tick();
      expect(noTrace('$dir/tree'), isTrue);
      expect(noTrace(moved), isTrue);
      expect(Directory('${tree.root.path}/$dir/tree').existsSync(), isFalse);
      expect(File('${outside.path}/moved.txt').readAsStringSync(), 'moved out');
      expect(cloud.files.containsKey(moved), isFalse);
      expect(staged(), isEmpty);
      expect(store.setting(SyncCleanup.pendingKey), isNull);
    });

    test('a remote deletion wins over unsynchronized local edits', () async {
      final path = await synced('edited.txt', 'v1');
      local(path).writeAsStringSync('edited here', flush: true);
      cloud.remove(path);
      await engine.tick();
      expect(local(path).existsSync(), isFalse);
      expect(noTrace(path), isTrue);
      expect(staged(), isEmpty);
    });

    test('a local folder delete wins over a changed child in the cloud',
        () async {
      final path = await synced('f/child.txt', 'v1');
      final folder = '$dir/f';
      cloud.put(path, 'changed on device B');
      cloud.versions[folder] = '"changed"';
      delete([folder]);
      await settle();
      expect(cloud.files.containsKey(path), isFalse);
      expect(cloud.directories.contains(folder), isFalse);
      expect(Directory('${tree.root.path}/$folder').existsSync(), isFalse);
      expect(noTrace(folder), isTrue);
      expect(store.entries.values.where((e) => e.conflict != null), isEmpty);
    });

    test('Windows: an open handle defers the unlink to the next pass; the '
        'row is gone at once', () async {
      final path = await synced('held.txt', 'held');
      var held = true;
      engine.cleanup.area.unlinkHook = (path, type) {
        if (held) {
          throw const FileSystemException(
            'The process cannot access the file because it is being used by '
            'another process.',
            '',
            OSError('sharing violation', 32),
          );
        }
        File(path).deleteSync();
      };
      cloud.remove(path);
      await engine.tick();
      expect(noTrace(path), isTrue, reason: 'the row does not wait');
      final pending = engine.cleanup.pending;
      expect(pending, isNotEmpty);
      expect(staged(), isNotEmpty);
      held = false;
      await engine.tick();
      expect(engine.cleanup.pending, isEmpty);
      expect(staged(), isEmpty);
      expect(store.setting(SyncCleanup.pendingKey), isNull);
    });

    test('row 5: a never-uploaded file is deleted with no Undo and nothing '
        'in the cloud', () async {
      cloud.online = false;
      final path = '$dir/never.txt';
      local(path).writeAsStringSync('never uploaded', flush: true);
      await engine.tick();
      expect(store.entries[path]!.etag, isNull);
      final result = delete([path]);
      expect(result['undoable'], isFalse);
      expect(await row(path).then(visibleInLibrary), isFalse);
      cloud.online = true;
      await engine.tick();
      expect(local(path).existsSync(), isFalse);
      expect(noTrace(path), isTrue);
      expect(cloud.files.containsKey(path), isFalse);
      expect(cloud.deletes, 0);
      expect(engine.deviceTrash.items(), isEmpty);
      expect(staged(), isEmpty);
    });

    test('row 5: against a gateway without /trash/ the delete proceeds with '
        'no Undo and no device-Trash entry', () async {
      cloud.trashRoutes = false;
      // The next pass asks the server about its Trash again.
      store.deleteSetting(DeviceTrash.checkedSetting);
      final path = await synced('old-gateway.txt', 'bytes');
      expect(store.setting(DeviceTrash.serverSetting), 'no');
      final result = delete([path]);
      expect(result['undoable'], isFalse);
      await engine.tick();
      expect(cloud.files.containsKey(path), isFalse);
      expect(local(path).existsSync(), isFalse);
      expect(engine.deviceTrash.items(), isEmpty);
      expect(noTrace(path), isTrue);
      expect(staged(), isEmpty);
    });

    test('a synced file deleted with a server Trash offers Undo', () async {
      final path = await synced('undo.txt', 'bytes');
      expect(delete([path])['undoable'], isTrue);
    });
  });

  group('conflicts resolve themselves', () {
    test('edit/edit: the cloud keeps the name, this device\'s version is an '
        'ordinary synced file beside it', () async {
      final path = await synced('both.txt', 'v1');
      cloud.put(path, 'cloud edit');
      local(path).writeAsStringSync('local edit', flush: true);
      await settle();
      await engine.tick();
      const aside = '$dir/both (conflict halo 2026-11-30).txt';
      expect(local(path).readAsStringSync(), 'cloud edit');
      expect(local(aside).readAsStringSync(), 'local edit');
      expect(cloud.files[aside], 'local edit'.codeUnits);
      expect(cloud.files[path], 'cloud edit'.codeUnits);
      expect(store.entries.values.where((e) => e.conflict != null), isEmpty);
      expect(store.entries[aside]!.status, 'current local');
    });

    test('a clash numbers the conflict copy', () async {
      final path = await synced('n.txt', 'v1');
      local('$dir/n (conflict halo 2026-11-30).txt')
          .writeAsStringSync('taken', flush: true);
      await settle();
      cloud.put(path, 'cloud');
      local(path).writeAsStringSync('mine', flush: true);
      await settle();
      expect(
        local('$dir/n (conflict halo 2026-11-30 2).txt').readAsStringSync(),
        'mine',
      );
    });

    test('a type clash: the cloud item keeps the name, the local one becomes '
        'a conflict copy', () async {
      final path = await synced('kind', 'a file');
      local(path).deleteSync();
      Directory('${tree.root.path}/$path').createSync();
      File('${tree.root.path}/$path/inside.txt').writeAsStringSync('in');
      await settle();
      await engine.tick();
      expect(local(path).readAsStringSync(), 'a file');
      final aside = Directory('${tree.root.path}/$dir/kind (conflict halo 2026-11-30)');
      expect(File('${aside.path}/inside.txt').readAsStringSync(), 'in');
      expect(store.entries.values.where((e) => e.conflict != null), isEmpty);
    });
  });

  group('every row can be cleared', () {
    test('Too large is This device only, not amber; Delete removes it', () async {
      cloud.uploadLimit = 8;
      final path = '$dir/big.bin';
      local(path).writeAsStringSync('more than eight bytes', flush: true);
      await settle();
      final shown = await row(path);
      expect(tooLarge(shown), isTrue);
      expect(badgeLabel(shown), 'This device only (over 8 bytes)');
      expect(needsAttention(shown), isFalse);
      expect(
        deriveStatus(
          paused: false,
          offline: false,
          unpaired: false,
          message: engine.message,
          entries: store.entries.values,
          operations: store.operations.values,
        ),
        isNot(SyncStatus.attention),
      );
      final result = delete([path]);
      expect(result['undoable'], isFalse);
      await engine.tick();
      expect(local(path).existsSync(), isFalse);
      expect(noTrace(path), isTrue);
    });

    test('unsupported item kinds have no row and are never a removal',
        () async {
      final fifo = '${tree.root.path}/$dir/pipe';
      expect(Process.runSync('mkfifo', [fifo]).exitCode, 0);
      await settle();
      expect(store.entries.containsKey('$dir/pipe'), isFalse);
      expect(cloud.files.containsKey('$dir/pipe'), isFalse);
    }, skip: Platform.isWindows ? 'Windows has no FIFOs (mkfifo)' : false);

    test('Dismiss removes the row and ignores the path until it changes',
        () async {
      final path = await synced('dismissed.txt', 'v1');
      store.entries[path]!.status = 'pending: some error no rule resolves';
      store.save();
      engine.dismissRow(path);
      expect(store.entries.containsKey(path), isFalse);
      await settle();
      expect(store.entries.containsKey(path), isFalse, reason: 'ignored');
      expect(local(path).readAsStringSync(), 'v1');
      expect(cloud.files[path], 'v1'.codeUnits, reason: 'nothing deleted');
      // Changed: no longer ignored. Without the dismissed row's history it
      // meets the cloud's version as an edit on both sides.
      local(path).writeAsStringSync('changed', flush: true);
      await settle();
      await engine.tick();
      const aside = '$dir/dismissed (conflict halo 2026-11-30).txt';
      expect(local(path).readAsStringSync(), 'v1');
      expect(cloud.files[aside], 'changed'.codeUnits);
      expect(store.entries.values.where((e) => e.conflict != null), isEmpty);
    });
  });

  group('presentation', () {
    Map<String, dynamic> file(String path, String status,
            [Map<String, dynamic> extra = const {}]) =>
        {
          'path': path,
          'kind': 'file',
          'status': status,
          'effectiveRetention': 'local',
          ...extra,
        };

    test('a deleted folder leaves no Library or folder-context row; context '
        'appears only above a live row', () {
      final rows = libraryRows([
        file('Documents/Revit content/a/b.rfa', 'deleted remotely'),
        file('Documents/Revit content/c.rfa', 'removed locally'),
        file('Documents/Live/kept.txt', 'current local'),
      ], LibraryTab.home, const {});
      expect(rows.map((r) => r.path), [
        'Documents',
        'Documents/Live',
        'Documents/Live/kept.txt',
      ]);
      final search = libraryRows(
        [file('Documents/gone.txt', 'deleted')],
        LibraryTab.home,
        const {},
        search: 'gone',
      );
      expect(search, isEmpty);
    });

    test('every remaining attention row offers an action that clears it', () {
      final rows = [
        file('a', 'pending: forced fixture failure'),
        file('b', 'conflict', {'conflict': 'no rule resolves this'}),
        file('c', 'Cloud pending: staging directory changed.'),
        file('d', 'delete pending: refused'),
        file("e", "This name can't sync: it is reserved.", {
          'cantSyncName': true,
          'presentationErrors': ["This name can't sync: it is reserved."],
        }),
        file('f', 'current local', {'finishPending': true}),
      ];
      for (final row in rows) {
        expect(needsAttention(row), isTrue, reason: row['path']);
        final clears =
            offersRetry(row) ||
            offersDismiss(row) ||
            row['cantSyncName'] == true ||
            row['finishPending'] == true;
        expect(clears, isTrue, reason: row['path']);
      }
      // Its own clearing actions instead of Dismiss.
      expect(offersDismiss(rows[4]), isFalse);
      expect(offersDismiss(rows[5]), isFalse);
      // Information only: never amber, nothing to clear.
      final tooLargeRow = file('g', tooLargeMessage(8), {
        'tooLarge': {'limit': 8},
      });
      expect(needsAttention(tooLargeRow), isFalse);
      expect(offersDismiss(tooLargeRow), isFalse);
    });
  });

  group('one-time purge', () {
    /// An incident-shaped profile in miniature: terminal rows under one
    /// folder with complete download artifacts, orphan private files, an
    /// uncertain artifact, a live row with preserved and check copies, a
    /// Keep both remote copy, a recorded conflict and a device-Trash entry.
    Future<Seeded> seed() async {
      final live = await synced('live.txt', 'live bytes');
      final bytes = {live: 'live bytes'};
      engine.close();
      store = Manifest(Directory('${fixture.path}/profile'));
      tree = RootTree(tree.root, tree.staging, NativeRootFs());
      String name(String role, int i) =>
          '$role-${i.toRadixString(16).padLeft(32, '0')}';
      File put(String n, String text) =>
          File(p.join(tree.staging.path, n))..writeAsStringSync(text);
      final stageId = NativeRootFs().identity(tree.stageFd);
      Operation artifact(String path, String n, String role, {String? identity}) {
        final op = Operation(
          uniqueId(),
          'artifact',
          path,
          staged: p.join(tree.staging.path, n),
          phase: 'complete',
        )..data = {
            'role': role,
            'name': n,
            'directoryIdentity': stageId,
            'identity': ?identity,
          };
        store.operations[op.id] = op;
        return op;
      }

      String identity(String n) =>
          NativeRootFs().releaseGuard().info(tree.stageFd, n).identity;
      for (var i = 0; i < 60; i++) {
        final path = 'Documents/Revit content/f$i.rvt';
        store.entries[path] = Entry(path, ItemKind.file)
          ..status = i.isEven ? 'deleted remotely' : 'deleted';
        if (i < 36) {
          final n = name('download', i);
          put(n, 'gone $i');
          artifact(path, n, 'download', identity: identity(n));
        }
      }
      store.entries['Documents/Revit content'] =
          Entry('Documents/Revit content', ItemKind.directory)
            ..status = 'deleted remotely';
      // Orphans, and an uncertain record whose file was replaced.
      put(name('download', 900), 'orphan');
      put(name('upload', 901), 'orphan');
      put('.anj-install-${'12' * 8}', 'interrupted install');
      put('.nomedia', '');
      final uncertain = name('download', 902);
      put(uncertain, 'replaced');
      artifact(live, uncertain, 'download', identity: 'not:this');
      // The live row's preserved and check copies, Keep both's remote copy.
      final preserved = name('preserved', 903);
      put(preserved, 'old version');
      artifact(live, preserved, 'preserved', identity: identity(preserved));
      store.operations['r'] = Operation(
        'r',
        'retained',
        live,
        staged: p.join(tree.staging.path, preserved),
      );
      store.entries[live]!.preservedCopies = [p.join(tree.staging.path, preserved)];
      final check = name('check', 904);
      put(check, 'checked');
      artifact(live, check, 'check', identity: identity(check));
      final remote = name('conflict', 905);
      put(remote, 'cloud copy');
      artifact(live, remote, 'conflict', identity: identity(remote));
      store.entries[live]!
        ..remoteCopy = p.join(tree.staging.path, remote)
        ..conflict = 'Both versions changed. Complete copies are retained.';
      // A device-Trash entry stays until it expires.
      final trashed = name('preserved', 906);
      put(trashed, 'in device trash');
      store.operations['t'] = Operation(
        't',
        'trash',
        '$dir/trashed.txt',
        staged: p.join(tree.staging.path, trashed),
      )..data = {'at': DateTime.now().millisecondsSinceEpoch, 'size': 15};
      store.save();
      return (
        live: live,
        bytes: bytes,
        trashed: trashed,
        doomed: {
          for (var i = 0; i < 36; i++) name('download', i),
          name('download', 900),
          name('upload', 901),
          '.anj-install-${'12' * 8}',
          uncertain,
          preserved,
          check,
          remote,
        },
      );
    }

    SyncEngine open() =>
        SyncEngine(store, tree, cloud)..wallClock = () => DateTime(2026, 11, 30);

    void endState(Seeded seeded) {
      expect(
        store.entries.values.where((e) => isTerminalStatus(e.status)),
        isEmpty,
      );
      expect(noTrace('Documents/Revit content'), isTrue);
      expect(ops('retained'), isEmpty);
      expect(store.entries[seeded.live]!.preservedCopies, isEmpty);
      expect(store.entries[seeded.live]!.remoteCopy, isNull);
      expect(store.entries[seeded.live]!.conflict, isNull);
      final left = staged();
      expect(left, containsAll(['.nomedia', seeded.trashed]));
      expect(left.toSet().intersection(seeded.doomed), isEmpty);
      expect(ops('trash'), hasLength(1));
      for (final MapEntry(key: path, value: text) in seeded.bytes.entries) {
        expect(local(path).readAsStringSync(), text);
      }
      expect(jsonDecode(store.setting(SyncCleanup.purgeKey)!)['step'], 'done');
    }

    test('purges incident-shaped clutter, and a second open changes nothing',
        () async {
      store.deleteSetting(SyncCleanup.purgeKey);
      final seeded = await seed();
      store.deleteSetting(SyncCleanup.purgeKey);
      engine = open();
      endState(seeded);
      final totals = CleanupTotals.fromJson(
        jsonDecode(store.setting(SyncCleanup.purgeKey)!)['totals'],
      );
      expect(totals.entries, greaterThanOrEqualTo(61));
      final before = jsonEncode([
        for (final e in store.entries.values) e.toJson(),
        for (final o in store.operations.values) o.toJson(),
      ]);
      engine.close();
      store = Manifest(Directory('${fixture.path}/profile'));
      tree = RootTree(tree.root, tree.staging, NativeRootFs());
      engine = open();
      expect(
        jsonEncode([
          for (final e in store.entries.values) e.toJson(),
          for (final o in store.operations.values) o.toJson(),
        ]),
        before,
      );
      endState(seeded);
      await engine.tick();
      expect(store.entries.values.where((e) => e.conflict != null), isEmpty);
    });

    test('a crash mid-purge finishes on the next open', () async {
      final seeded = await seed();
      store.deleteSetting(SyncCleanup.purgeKey);
      // A crash right after the first committed chunk.
      final cleanup = SyncCleanup(_Opened(store, tree, cloud))
        ..chunkRows = 10
        ..afterChunk = (step, _) => throw const _Crash();
      expect(cleanup.purgeOnce, throwsA(isA<_Crash>()));
      final mid = jsonDecode(store.setting(SyncCleanup.purgeKey)!) as Map;
      expect(mid['step'], 1);
      expect(
        store.entries.values.where((e) => isTerminalStatus(e.status)).length,
        lessThan(61),
      );
      engine = open();
      endState(seeded);
    });
  });
}

typedef Seeded = ({
  String live,
  Map<String, String> bytes,
  String trashed,
  Set<String> doomed,
});

class _Crash implements Exception {
  const _Crash();
}

/// An engine opened only far enough to run the purge by hand (the
/// constructor's own purge has already finished, so this one starts afresh
/// once its setting is cleared).
class _Opened extends SyncEngine {
  _Opened(Manifest store, RootTree tree, FakeCloud cloud)
    : super(_finished(store), tree, cloud) {
    store.deleteSetting(SyncCleanup.purgeKey);
  }

  static Manifest _finished(Manifest store) =>
      store..setSetting(SyncCleanup.purgeKey, jsonEncode({'step': 'done'}));
}
