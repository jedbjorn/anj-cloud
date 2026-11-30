// Spec #62 rows 1, 3, 4 and 5 live: real Linux sync engines against a review
// gateway. Run by deploy/sync_first_client_fixture.py, which pairs two of
// Alice's devices and cleans up; this side drives the engines.
//
//   dart run tool/sync_first_fixture.dart CONFIG.json
//
// CONFIG: {origin, ca, a: {certificate, key}, b: {certificate, key}, work,
// folder}. Prints one JSON result line (the claims and their measured
// numbers); exits non-zero on the first failed claim. Presentation (amber,
// badges) is derived in ui/library_view.dart from the projected fields
// checked here, and covered by the widget tests.
import 'dart:convert';
import 'dart:io';

import 'package:anj_cloud/core/gateway/certificate_renewal.dart';
import 'package:anj_cloud/core/gateway/dav_api.dart';
import 'package:anj_cloud/core/gateway/trash_api.dart';
import 'package:anj_cloud/core/local/root_tree.dart';
import 'package:anj_cloud/core/state/manifest.dart';
import 'package:anj_cloud/core/state/model.dart';
import 'package:anj_cloud/core/sync/entry_projection.dart';
import 'package:anj_cloud/core/sync/sync_activity.dart';
import 'package:anj_cloud/core/sync/sync_cleanup.dart';
import 'package:anj_cloud/core/sync/sync_engine.dart';
import 'package:anj_cloud/core/sync/sync_schedule.dart';
import 'package:anj_cloud/platform/native/native_root_fs.dart';
import 'package:crypto/crypto.dart';
import 'package:path/path.dart' as p;

/// The gateway's DAV client with two fixture switches: a gateway without
/// the /trash/ routes (row 5, stubbed), and an upload that fails for a
/// reason no rule resolves (row 4's forced error).
class _FixtureDav extends DavCloud {
  _FixtureDav(super.origin, super.context)
    : super(folderDeletionQualified: true);
  bool noTrash = false;
  final failUploads = <String>{};

  @override
  Future<ServerTrash?> listTrash() async =>
      noTrash ? null : await super.listTrash();

  @override
  Future<String> upload(String path, File source, {required String? etag}) {
    if (failUploads.any(path.endsWith)) {
      throw const CloudFailure('Forced fixture failure', status: 403);
    }
    return super.upload(path, source, etag: etag);
  }
}

class _Device {
  _Device(this.name, this.engine, this.dav, this.work);
  final String name;
  final SyncEngine engine;
  final _FixtureDav dav;
  final Directory work;
  Manifest get store => engine.manifest;
  RootTree get tree => engine.tree;
  File file(String path) => File('${tree.root.path}/$path');
  Future<void> settle([int passes = 2]) async {
    for (var i = 0; i < passes; i++) {
      await engine.tick();
    }
  }

  List<String> staging() =>
      tree.staging.listSync().map((f) => p.basename(f.path)).toList()..sort();
}

Future<void> main(List<String> args) async {
  final config =
      jsonDecode(File(args.single).readAsStringSync()) as Map<String, dynamic>;
  final work = Directory(config['work'] as String);
  if (work.existsSync()) throw StateError('Fixture work path must be absent.');
  work.createSync(recursive: true);
  final folder = config['folder'] as String;
  SyncEngine.debugTopDeleteSettleAll = Duration.zero;
  _Device device(String name) {
    final keys = config[name] as Map<String, dynamic>;
    final context = SecurityContext(withTrustedRoots: false)
      ..setTrustedCertificates(config['ca'] as String)
      ..useCertificateChain(keys['certificate'] as String)
      ..usePrivateKey(keys['key'] as String);
    final dav = _FixtureDav(Uri.parse(config['origin'] as String), context);
    final cloud = ActivityCloud(
      PausableCloud(RenewableCloud(dav)),
      SyncActivity(),
    );
    final base = Directory('${work.path}/$name')..createSync();
    final tree = RootTree.setup(
      (Directory('${base.path}/files')..createSync()).path,
      'f29-$name',
      NativeRootFs(),
      profileDir: (Directory('${base.path}/profile')..createSync()).path,
    );
    final store = Manifest(Directory('${base.path}/profile'))
      ..setSetting('retention', 'local');
    final engine = SyncEngine(store, tree, cloud)..deviceName = 'device $name';
    return _Device(name, engine, dav, base);
  }

  final a = device('a');
  final b = device('b');
  final claims = <String, Object?>{};
  void claim(String name, bool passed, [Object? detail]) {
    claims[name] = detail ?? passed;
    if (!passed) {
      stdout.writeln(jsonEncode({'failed': name, 'claims': claims}));
      exit(1);
    }
  }

  String path(String name) => '$folder/$name';
  String sha(List<int> bytes) => sha256.convert(bytes).toString();
  Map<String, Object?> delete(_Device d, List<String> paths) =>
      d.engine.applyBulk('delete', [
        for (final at in paths)
          {
            'path': at,
            'kind': d.store.entries[at]!.kind.name,
            'selectionVersion': d.engine.selectionVersion(
              d.store.entries[at]!,
            ),
          },
      ]);
  bool noTrace(_Device d, String at) =>
      d.store.entries.keys.every((k) => k != at && !p.isWithin(at, k)) &&
      d.store.operations.values.every(
        (o) =>
            o.kind == 'trash' ||
            (o.path != at &&
                !p.isWithin(at, o.path) &&
                (o.data['entryPath'] as String? ?? o.path) != at),
      );
  Future<List<Map<String, dynamic>>> rows(_Device d) async => [
    for (final entry in d.store.entries.values)
      Map<String, dynamic>.from(
        jsonDecode(jsonEncode(await projectEntry(d.engine, entry))) as Map,
      ),
  ];
  Future<List<String>> search(_Device d, String query) async => [
    for (final row in await rows(d))
      if ((row['path'] as String).toLowerCase().contains(query.toLowerCase()) &&
          !isTerminalStatus(row['status'] as String?))
        row['path'] as String,
  ];
  SyncStatus header(_Device d) => deriveStatus(
    paused: false,
    offline: false,
    unpaired: false,
    message: d.engine.message,
    entries: d.store.entries.values,
    operations: d.store.operations.values,
  );
  int conflicts(_Device d) =>
      d.store.entries.values.where((e) => e.conflict != null).length;

  try {
    await a.settle(1);
    await b.settle(1);
    claim(
      'folder synced down on both devices',
      Directory('${a.tree.root.path}/$folder').existsSync() &&
          Directory('${b.tree.root.path}/$folder').existsSync(),
    );

    // ---------------------------------------------------------------- Row 1
    // Device B makes the tree; A downloads it, so A's private staging holds
    // the downloads' names (hard links, where installs link).
    const files = 200;
    for (var i = 0; i < files; i++) {
      b.file(path('Tree/sub ${i % 10}/file $i.txt'))
        ..parent.createSync(recursive: true)
        ..writeAsStringSync('row 1 file $i\n' * 4);
    }
    final moved = path('moved out.txt');
    b.file(moved).writeAsStringSync('moved out bytes\n' * 64, flush: true);
    await b.settle(3);
    await a.settle(2);
    final movedHash = sha(a.file(moved).readAsBytesSync());
    final onA = Directory('${a.tree.root.path}/${path('Tree')}')
        .listSync(recursive: true)
        .whereType<File>()
        .length;
    claim('row 1: the 200-file tree synced to device A', onA == files, onA);
    final stagingBefore = a.staging().length;
    claim(
      'row 1: A holds private download names for them',
      stagingBefore >= files,
      stagingBefore,
    );
    // Device B deletes the folder in the cloud.
    delete(b, [path('Tree')]);
    await b.settle(1);
    // This device's user moves a synced file out of the root, same volume.
    final outside = Directory('${work.path}/outside')..createSync();
    a.file(moved).renameSync('${outside.path}/moved out.txt');
    final pass = Stopwatch()..start();
    await a.engine.tick();
    pass.stop();
    claim(
      'row 1: one pass on A: no row, operation or private name remains',
      noTrace(a, path('Tree')) && noTrace(a, moved),
    );
    claim(
      'row 1: the folder is gone from A\'s root',
      !Directory('${a.tree.root.path}/${path('Tree')}').existsSync(),
    );
    claim(
      'row 1: search finds neither',
      (await search(a, 'Tree/')).isEmpty &&
          (await search(a, 'moved out')).isEmpty,
    );
    final staged = a.staging();
    claim('row 1: private staging holds nothing for them', staged.isEmpty, {
      'before': stagingBefore,
      'after': staged.length,
      'pending': a.engine.cleanup.pending.length,
    });
    claim(
      'row 1: the outside file keeps its bytes',
      sha(File('${outside.path}/moved out.txt').readAsBytesSync()) ==
          movedHash,
    );
    final trash = (await a.dav.listTrash())!;
    final item = trash.items.where((i) => i.path == path('Tree')).firstOrNull;
    claim('row 1: the folder is in the server Trash', item != null);
    await a.engine.trashRestore(serverId: item!.id);
    await a.settle(2);
    final back = Directory('${a.tree.root.path}/${path('Tree')}')
        .listSync(recursive: true)
        .whereType<File>()
        .length;
    claim('row 1: server Trash restores the folder', back == files, {
      'files': back,
      'passMs': pass.elapsedMilliseconds,
    });
    await b.settle(2);

    // ---------------------------------------------------------------- Row 3
    // Edit/edit.
    a.file(path('both.txt')).writeAsStringSync('v1', flush: true);
    await a.settle();
    await b.settle();
    b.file(path('both.txt')).writeAsStringSync('B edit', flush: true);
    await b.settle(1);
    a.file(path('both.txt')).writeAsStringSync('A edit', flush: true);
    await a.settle(2);
    await b.settle(2);
    final aside = a.engine.conflictName(path('both.txt'));
    final asideName = Directory('${a.tree.root.path}/$folder')
        .listSync()
        .map((f) => p.basename(f.path))
        .where((n) => n.startsWith('both (conflict device a '))
        .toList();
    claim('row 3 edit/edit: the cloud version keeps the name on A and B',
        a.file(path('both.txt')).readAsStringSync() == 'B edit' &&
            b.file(path('both.txt')).readAsStringSync() == 'B edit');
    claim(
      'row 3 edit/edit: A\'s version is an ordinary synced file on both',
      asideName.length == 1 &&
          b.file(path(asideName.single)).readAsStringSync() == 'A edit' &&
          a.store.entries[path(asideName.single)]?.etag != null,
      {'aside': asideName, 'nextFree': p.basename(aside)},
    );
    claim('row 3 edit/edit: no conflict row on either device',
        conflicts(a) == 0 && conflicts(b) == 0);

    // A deletion meets an edit: the deletion wins on every device.
    a.file(path('deleted.txt')).writeAsStringSync('v1', flush: true);
    await a.settle();
    await b.settle();
    delete(b, [path('deleted.txt')]);
    await b.settle(1);
    a.file(path('deleted.txt')).writeAsStringSync('edited on A', flush: true);
    await a.settle(2);
    await b.settle(1);
    claim(
      'row 3 deletion vs edit: gone on both, no row',
      !a.file(path('deleted.txt')).existsSync() &&
          !b.file(path('deleted.txt')).existsSync() &&
          noTrace(a, path('deleted.txt')) &&
          noTrace(b, path('deleted.txt')),
    );

    // A folder deletion meets a changed child in the cloud.
    a.file(path('Gone/child.txt'))
      ..parent.createSync(recursive: true)
      ..writeAsStringSync('v1', flush: true);
    await a.settle(3);
    await b.settle(2);
    b.file(path('Gone/child.txt')).writeAsStringSync('B edit', flush: true);
    await b.settle(1);
    delete(a, [path('Gone')]);
    await a.settle(2);
    await b.settle(2);
    claim(
      'row 3 folder deletion vs changed child: gone on both, no row',
      !Directory('${a.tree.root.path}/${path('Gone')}').existsSync() &&
          !Directory('${b.tree.root.path}/${path('Gone')}').existsSync() &&
          noTrace(a, path('Gone')) &&
          noTrace(b, path('Gone')) &&
          conflicts(a) == 0,
    );

    // The local item type changes: the cloud item keeps the name.
    a.file(path('kind')).writeAsStringSync('a file', flush: true);
    await a.settle();
    await b.settle();
    a.file(path('kind')).deleteSync();
    Directory('${a.tree.root.path}/${path('kind')}').createSync();
    a.file(path('kind/inside.txt')).writeAsStringSync('in', flush: true);
    await a.settle(3);
    await b.settle(2);
    final kindAside = Directory('${a.tree.root.path}/$folder')
        .listSync()
        .map((f) => p.basename(f.path))
        .where((n) => n.startsWith('kind (conflict device a '))
        .toList();
    claim(
      'row 3 type change: the cloud file keeps the name, the folder is a '
      'conflict copy on both',
      a.file(path('kind')).readAsStringSync() == 'a file' &&
          kindAside.length == 1 &&
          b.file(path('${kindAside.single}/inside.txt')).readAsStringSync() ==
              'in' &&
          conflicts(a) == 0 &&
          conflicts(b) == 0,
      kindAside,
    );

    // A View only share's file edited here: the edit is discarded.
    final viewOnly = config['viewOnly'] as String?;
    if (viewOnly != null) {
      final shared = a.store.entries.values
          .where(
            (e) =>
                e.kind == ItemKind.file &&
                e.path.endsWith('/$viewOnly') &&
                a.engine.viewOnly(e.path),
          )
          .map((e) => e.path)
          .firstOrNull;
      claim('row 3 View only: the share reached A', shared != null);
      final original = a.file(shared!).readAsStringSync();
      a.file(shared).writeAsStringSync('edit on a View only file', flush: true);
      await a.settle(2);
      claim(
        'row 3 View only: the cloud version is restored, no conflict row',
        a.file(shared).readAsStringSync() == original && conflicts(a) == 0,
      );
    }

    // ---------------------------------------------------------------- Row 4
    // Too large: This device only, not amber, the header not Needs
    // attention, and Delete removes it.
    await a.settle(1);
    final limit = a.dav.uploadLimit;
    claim('row 4: the gateway reports its upload limit', limit != null, limit);
    final big = path('big.bin');
    final raf = a.file(big).openSync(mode: FileMode.write);
    raf.setPositionSync(limit! + 1024 * 1024);
    raf.writeByteSync(1);
    raf.closeSync();
    await a.settle(2);
    final tooLarge = (await rows(a)).firstWhere((r) => r['path'] == big);
    claim(
      'row 4 Too large: This device only, not an error, header not Needs '
      'attention',
      tooLarge['tooLarge'] is Map &&
          (tooLarge['presentationErrors'] as List).isEmpty &&
          tooLarge['conflict'] == null &&
          header(a) != SyncStatus.attention,
      {
        'status': tooLarge['status'],
        'tooLarge': tooLarge['tooLarge'],
        'header': header(a).label,
      },
    );
    final bigDelete = delete(a, [big]);
    await a.settle(1);
    claim(
      'row 4 Too large: Delete removes the file (no Undo: never uploaded)',
      !a.file(big).existsSync() &&
          noTrace(a, big) &&
          bigDelete['undoable'] == false,
    );

    // Can't sync this name: Rename clears it.
    a.file(path('.htaccess')).writeAsStringSync('name', flush: true);
    await a.settle(1);
    final named = (await rows(a)).firstWhere(
      (r) => r['path'] == path('.htaccess'),
    );
    claim(
      'row 4 Can\'t sync this name: the row offers Rename',
      named['cantSyncName'] == true,
      named['status'],
    );
    await a.engine.renameLocal(path('.htaccess'), 'htaccess.txt');
    await a.settle(2);
    claim(
      'row 4 Can\'t sync this name: Rename clears it',
      !a.store.entries.containsKey(path('.htaccess')) &&
          a.store.entries[path('htaccess.txt')]?.etag != null,
    );

    // Finish pending: Finish editing clears it.
    a.file(path('edit.txt')).writeAsStringSync('v1', flush: true);
    await a.settle();
    final working = await a.engine.openFile(path('edit.txt'));
    File(working).writeAsStringSync('edited in an editor', flush: true);
    await a.settle(1);
    final copies = a.engine.workingCopies(path('edit.txt'));
    a.engine.editing.request(path('edit.txt'), [
      for (final copy in copies) Map<String, dynamic>.from(copy),
    ]);
    final pending = (await rows(a)).firstWhere(
      (r) => r['path'] == path('edit.txt'),
    );
    claim(
      'row 4 Finish pending: shown with its Finish action',
      pending['finishPending'] == true,
    );
    await a.settle(2);
    final finished = (await rows(a)).firstWhere(
      (r) => r['path'] == path('edit.txt'),
    );
    claim(
      'row 4 Finish pending: Finish editing clears it',
      finished['finishPending'] != true &&
          (finished['workingCopies'] as List).isEmpty &&
          a.file(path('edit.txt')).readAsStringSync() == 'edited in an editor',
      finished['status'],
    );

    // A forced error no rule resolves: Retry, then Dismiss, clear it.
    a.dav.failUploads.add('forced.txt');
    a.file(path('forced.txt')).writeAsStringSync('forced', flush: true);
    await a.settle(1);
    final forced = a.store.entries[path('forced.txt')]!;
    claim(
      'row 4 forced error: an amber error row',
      forced.status.startsWith('pending:'),
      forced.status,
    );
    a.engine.retryRow(path('forced.txt'));
    a.dav.failUploads.clear();
    await a.settle(1);
    claim(
      'row 4 forced error: Retry clears it once the cause is gone',
      a.store.entries[path('forced.txt')]?.etag != null,
      a.store.entries[path('forced.txt')]?.status,
    );
    a.dav.failUploads.add('forced2.txt');
    a.file(path('forced2.txt')).writeAsStringSync('forced', flush: true);
    await a.settle(1);
    a.engine.dismissRow(path('forced2.txt'));
    await a.settle(1);
    claim(
      'row 4 forced error: Dismiss removes the row and it stays gone',
      !a.store.entries.containsKey(path('forced2.txt')),
    );
    a.dav.failUploads.clear();

    // ---------------------------------------------------------------- Row 5
    // A never-uploaded file: removed, no Undo, nothing in Trash.
    a.file(path('never.txt')).writeAsStringSync('never uploaded', flush: true);
    await a.engine.tick(remote: RemotePolicy.never);
    claim(
      'row 5: the file is not uploaded yet',
      a.store.entries[path('never.txt')]?.etag == null,
    );
    final never = delete(a, [path('never.txt')]);
    await a.settle(1);
    final trashAfter = (await a.dav.listTrash())!.items
        .where((i) => i.path == path('never.txt'))
        .length;
    claim(
      'row 5: a never-uploaded delete is removed with no Undo and no Trash '
      'entry',
      never['undoable'] == false &&
          !a.file(path('never.txt')).existsSync() &&
          noTrace(a, path('never.txt')) &&
          trashAfter == 0 &&
          a.engine.deviceTrash.items().isEmpty,
    );
    // Delete and Undo an uploaded file.
    a.file(path('undo.txt')).writeAsStringSync('undo me', flush: true);
    await a.settle();
    final undo = delete(a, [path('undo.txt')]);
    await a.settle(1);
    claim(
      'row 5: the uploaded file is deleted, with Undo',
      undo['undoable'] == true &&
          !a.file(path('undo.txt')).existsSync() &&
          noTrace(a, path('undo.txt')),
    );
    final undone = await a.engine.undoDelete(
      (undo['paths'] as List).cast<String>(),
      undo['at'] as int,
    );
    await a.settle(2);
    claim(
      'row 5: Undo restores it',
      a.file(path('undo.txt')).readAsStringSync() == 'undo me',
      undone,
    );
    // A gateway without /trash/ (stubbed): deleted, no Undo, no device Trash.
    a.dav.noTrash = true;
    a.store.deleteSetting('serverTrashChecked');
    a.file(path('old-gateway.txt')).writeAsStringSync('old', flush: true);
    await a.settle();
    final old = delete(a, [path('old-gateway.txt')]);
    await a.settle(1);
    claim(
      'row 5: without /trash/ the delete proceeds with no Undo and no '
      'device-Trash entry',
      old['undoable'] == false &&
          !a.file(path('old-gateway.txt')).existsSync() &&
          noTrace(a, path('old-gateway.txt')) &&
          a.engine.deviceTrash.items().isEmpty,
    );
    a.dav.noTrash = false;
    claim(
      'no pending unlink left on either device',
      a.store.setting(SyncCleanup.pendingKey) == null &&
          b.store.setting(SyncCleanup.pendingKey) == null,
    );
    stdout.writeln(jsonEncode({'claims': claims}));
  } finally {
    a.engine.close();
    b.engine.close();
  }
}
