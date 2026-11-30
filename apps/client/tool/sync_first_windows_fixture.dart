// Spec #62 acceptance row 6, Windows part, live: two of Alice's devices as
// real sync engines on the Windows seat with the Windows root boundary
// (anj_rootfs.dll), against a review gateway reached through the seat's
// reverse forward. Run by deploy/sync_first_windows_fixture.py through
// tool/windows/sync_first_windows.ps1 -Mode live (unelevated).
//
//   dart run tool/sync_first_windows_fixture.dart CONFIG.json
//
// CONFIG: {origin, ca, a: {certificate, key}, b: {certificate, key}, work,
// folder}. Three parts, each on device A after device B changed the cloud:
//
// - Row 1, as tool/sync_first_fixture.dart runs it on Linux: B makes a
//   200-file tree, A syncs it, B deletes it, A's user moves another synced
//   file out of the root to a folder on the same volume; after one pass on
//   A no row, operation or private name is left for either, search finds
//   neither, the outside file keeps its bytes, server Trash restores it.
// - A held staging name during a pass: A's user deletes a synced file; its
//   download's staging name (a hard link to the same file) is held open by
//   another process without delete sharing. The pass removes the row at
//   once, nothing asks for attention, the name waits on the pending unlink
//   list; after release the next pass removes it.
// - A held user file: B deletes a file A's user holds open in the synced
//   folder. Recorded as observed while held (the file, its row, the header);
//   claimed: the header never says Needs attention, after release the next
//   pass converges (file, row, operations and private names gone) and the
//   deletion stands.
//
// Prints one JSON line {claims, sequence, failed?}; exits 1 if a claim failed.
import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:anj_cloud/core/gateway/certificate_renewal.dart';
import 'package:anj_cloud/core/gateway/dav_api.dart';
import 'package:anj_cloud/core/local/root_tree.dart';
import 'package:anj_cloud/core/state/manifest.dart';
import 'package:anj_cloud/core/state/model.dart';
import 'package:anj_cloud/core/sync/entry_projection.dart';
import 'package:anj_cloud/core/sync/sync_activity.dart';
import 'package:anj_cloud/core/sync/sync_engine.dart';
import 'package:anj_cloud/core/sync/sync_schedule.dart';
import 'package:anj_cloud/platform/windows/windows_root_fs.dart';
import 'package:crypto/crypto.dart';
import 'package:path/path.dart' as p;

class _Device {
  _Device(this.name, this.engine, this.dav);
  final String name;
  final SyncEngine engine;
  final DavCloud dav;
  Manifest get store => engine.manifest;
  RootTree get tree => engine.tree;
  File file(String path) => File(p.join(tree.root.path, path));
  Future<void> settle([int passes = 2]) async {
    for (var i = 0; i < passes; i++) {
      await engine.tick();
    }
  }

  List<String> staging() =>
      tree.staging.listSync().map((f) => p.basename(f.path)).toList()..sort();
}

/// Another process holding [path] open with FileShare.None (no delete
/// sharing), as an editor or a scanner can: Windows refuses every unlink of
/// the file, under any of its names, until [release]. It is told to close
/// by a flag file in [dir] and reports each step in another (its stdin is
/// not used: PowerShell's own host reads a redirected stdin).
class _Holder {
  _Holder._(this.process, this.path, this._release, this._done);
  final Process process;
  final String path;
  final File _release;
  final File _done;

  static Future<_Holder> start(String path, Directory dir, String tag) async {
    dir.createSync(recursive: true);
    String flag(String name) => p.join(dir.path, 'holder-$tag.$name');
    final ready = File(flag('ready'));
    final release = File(flag('release'));
    final done = File(flag('done'));
    String quote(String s) => "'${s.replaceAll("'", "''")}'";
    final script =
        '\$f = [System.IO.File]::Open(${quote(path)}, \'Open\', \'Read\', \'None\'); '
        'Set-Content -Encoding ascii ${quote(ready.path)} (Get-Date).ToString(\'o\'); '
        'while (-not (Test-Path ${quote(release.path)})) { Start-Sleep -Milliseconds 100 }; '
        '\$f.Close(); '
        'Set-Content -Encoding ascii ${quote(done.path)} (Get-Date).ToString(\'o\')';
    final encoded = base64.encode([
      for (final unit in script.codeUnits) ...[unit & 0xff, unit >> 8],
    ]);
    final process = await Process.start('powershell.exe', [
      '-NoProfile',
      '-NonInteractive',
      '-EncodedCommand',
      encoded,
    ]);
    process.stdout.drain<void>();
    process.stderr.drain<void>();
    var exited = false;
    unawaited(process.exitCode.then((_) => exited = true));
    final deadline = DateTime.now().add(const Duration(seconds: 30));
    while (!ready.existsSync()) {
      if (exited || DateTime.now().isAfter(deadline)) {
        process.kill();
        throw StateError('holder did not open $path');
      }
      await Future<void>.delayed(const Duration(milliseconds: 100));
    }
    return _Holder._(process, path, release, done);
  }

  /// Closes the handle; returns when the holder closed it (its own time).
  Future<String> release() async {
    _release.writeAsStringSync('release');
    final deadline = DateTime.now().add(const Duration(seconds: 30));
    while (!_done.existsSync()) {
      if (DateTime.now().isAfter(deadline)) {
        throw StateError('holder of $path did not release it');
      }
      await Future<void>.delayed(const Duration(milliseconds: 100));
    }
    await process.exitCode.timeout(const Duration(seconds: 30));
    return _done.readAsStringSync().trim();
  }
}

Future<void> main(List<String> args) async {
  if (!Platform.isWindows) throw StateError('This fixture runs on Windows.');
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
    final dav = DavCloud(
      Uri.parse(config['origin'] as String),
      context,
      folderDeletionQualified: true,
    );
    final cloud = ActivityCloud(
      PausableCloud(RenewableCloud(dav)),
      SyncActivity(),
    );
    final base = Directory(p.join(work.path, name))..createSync();
    final tree = RootTree.setup(
      (Directory(p.join(base.path, 'files'))..createSync()).path,
      'f29w-$name',
      windowsRootFilesystem(),
      profileDir: (Directory(p.join(base.path, 'profile'))..createSync()).path,
    );
    final store = Manifest(Directory(p.join(base.path, 'profile')))
      ..setSetting('retention', 'local');
    final engine = SyncEngine(store, tree, cloud)..deviceName = 'device $name';
    return _Device(name, engine, dav);
  }

  final sequence = <String>[];
  void note(String text) {
    final line = '${DateTime.now().toIso8601String()}  $text';
    sequence.add(line);
    stderr.writeln(line);
  }

  final claims = <String, Object?>{};
  final failures = <String>[];
  void claim(String name, bool passed, [Object? detail]) {
    claims[name] = detail ?? passed;
    note(
      '${passed ? 'PASS' : 'FAIL'} $name${detail == null ? '' : ' -- ${jsonEncode(detail)}'}',
    );
    if (!passed) failures.add(name);
  }

  void finish() {
    stdout.writeln(
      jsonEncode({
        'claims': claims,
        'sequence': sequence,
        if (failures.isNotEmpty) 'failed': failures,
      }),
    );
  }

  final a = device('a');
  final b = device('b');
  note('devices a and b opened: ${a.tree.root.path}, ${b.tree.root.path}');
  String path(String name) => '$folder/$name';
  String sha(List<int> bytes) => sha256.convert(bytes).toString();
  Map<String, Object?> delete(_Device d, List<String> paths) =>
      d.engine.applyBulk('delete', [
        for (final at in paths)
          {
            'path': at,
            'kind': d.store.entries[at]!.kind.name,
            'selectionVersion': d.engine.selectionVersion(d.store.entries[at]!),
          },
      ]);
  bool within(String at, String path) => p.posix.isWithin(at, path);
  bool noTrace(_Device d, String at) =>
      d.store.entries.keys.every((k) => k != at && !within(at, k)) &&
      d.store.operations.values.every(
        (o) =>
            o.kind == 'trash' ||
            (o.path != at &&
                !within(at, o.path) &&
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
  Future<List<String>> attention(_Device d) async => [
    for (final row in await rows(d))
      if (row['conflict'] != null ||
          (row['presentationErrors'] as List).isNotEmpty)
        row['path'] as String,
  ];
  String header(_Device d) => deriveStatus(
    paused: false,
    offline: false,
    unpaired: false,
    message: d.engine.message,
    entries: d.store.entries.values,
    operations: d.store.operations.values,
  ).label;
  // A's private names that belong to [at]: its operations' staging names.
  List<String> namesFor(_Device d, String at) => [
    for (final o in d.store.operations.values)
      if (o.staged != null &&
          (o.path == at || (o.data['entryPath'] as String?) == at))
        p.basename(o.staged!),
  ];
  // Whether another process can open [file] for writing now (a hold with
  // FileShare.None refuses it with a sharing violation).
  String openForWrite(String file) {
    try {
      File(file).openSync(mode: FileMode.append).closeSync();
      return 'opened';
    } on FileSystemException catch (e) {
      return 'refused: ${e.osError?.errorCode} ${e.osError?.message.trim()}';
    }
  }

  final holders = <_Holder>[];
  try {
    await a.settle(1);
    await b.settle(1);
    claim(
      'folder synced down on both devices',
      Directory(p.join(a.tree.root.path, folder)).existsSync() &&
          Directory(p.join(b.tree.root.path, folder)).existsSync(),
    );

    // ---------------------------------------------------------------- Row 1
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
    final onA = Directory(p.join(a.tree.root.path, path('Tree')))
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
    delete(b, [path('Tree')]);
    await b.settle(1);
    note('row 1: B deleted the tree in the cloud');
    final outside = Directory(p.join(work.path, 'outside'))..createSync();
    a.file(moved).renameSync(p.join(outside.path, 'moved out.txt'));
    note('row 1: A\'s user moved "moved out.txt" to ${outside.path}');
    final pass = Stopwatch()..start();
    await a.engine.tick();
    pass.stop();
    note('row 1: one pass on A took ${pass.elapsedMilliseconds} ms');
    claim(
      'row 1: one pass on A: no row, operation or private name remains',
      noTrace(a, path('Tree')) && noTrace(a, moved),
    );
    claim(
      'row 1: the folder is gone from A\'s root',
      !Directory(p.join(a.tree.root.path, path('Tree'))).existsSync(),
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
      sha(File(p.join(outside.path, 'moved out.txt')).readAsBytesSync()) ==
          movedHash,
    );
    final trash = (await a.dav.listTrash())!;
    final item = trash.items.where((i) => i.path == path('Tree')).firstOrNull;
    claim('row 1: the folder is in the server Trash', item != null);
    await a.engine.trashRestore(serverId: item!.id);
    await a.settle(2);
    final back = Directory(p.join(a.tree.root.path, path('Tree')))
        .listSync(recursive: true)
        .whereType<File>()
        .length;
    claim('row 1: server Trash restores the folder', back == files, {
      'files': back,
      'passMs': pass.elapsedMilliseconds,
    });
    await b.settle(2);

    // ------------------------------------------- A held staging name, a pass
    final heldPath = path('held/staged.txt');
    b.file(heldPath)
      ..parent.createSync(recursive: true)
      ..writeAsStringSync('held staging bytes\n' * 32, flush: true);
    await b.settle(2);
    await a.settle(2);
    final names = namesFor(a, heldPath);
    claim(
      'held pass: A holds a private download name for the file',
      names.isNotEmpty && names.every(a.staging().contains),
      names,
    );
    final heldName = p.join(a.tree.staging.path, names.first);
    a.file(heldPath).deleteSync();
    note('held pass: A\'s user deleted $heldPath');
    final holderDir = Directory(p.join(work.path, 'holders'));
    final stagingHolder = await _Holder.start(heldName, holderDir, 'staging');
    holders.add(stagingHolder);
    note(
      'held pass: holder pid ${stagingHolder.process.pid} holds '
      '${names.first} (FileShare.None)',
    );
    claim(
      'held pass: the hold is real (Windows refuses access to the name)',
      openForWrite(heldName).startsWith('refused'),
      openForWrite(heldName),
    );
    var watch = Stopwatch()..start();
    await a.engine.tick();
    note(
      'held pass: pass on A while held took ${watch.elapsedMilliseconds} ms',
    );
    claim(
      'held pass: the row is gone at once (no row, no operation)',
      noTrace(a, heldPath),
    );
    claim(
      'held pass: the name waits on the pending unlink list and is still '
      'in staging',
      a.engine.cleanup.pending.map(p.basename).contains(names.first) &&
          File(heldName).existsSync(),
      {'pending': a.engine.cleanup.pending.map(p.basename).toList()},
    );
    final heldAttention = await attention(a);
    claim(
      'held pass: nothing needs attention',
      heldAttention.isEmpty && header(a) != SyncStatus.attention.label,
      {'attention': heldAttention, 'header': header(a)},
    );
    claim(
      'held pass: search does not find it',
      (await search(a, 'held/staged')).isEmpty,
    );
    await a.engine.tick();
    claim(
      'held pass: a second pass while held keeps it pending, no row',
      noTrace(a, heldPath) &&
          a.engine.cleanup.pending.map(p.basename).contains(names.first),
    );
    final stagingClosed = await stagingHolder.release();
    holders.remove(stagingHolder);
    note('held pass: holder released (closed at $stagingClosed)');
    watch = Stopwatch()..start();
    await a.engine.tick();
    note('held pass: next pass on A took ${watch.elapsedMilliseconds} ms');
    claim(
      'held pass: the next pass after release removes the name; the list '
      'is empty',
      !File(heldName).existsSync() &&
          a.engine.cleanup.pending.isEmpty &&
          !a.staging().contains(names.first),
      {'pending': a.engine.cleanup.pending.length},
    );
    await b.settle(1);
    claim(
      'held pass: the deletion reached the cloud (gone on B)',
      !b.file(heldPath).existsSync() && noTrace(b, heldPath),
    );

    // ---------------------------------------------------- A held user file
    final userPath = path('held/user file.txt');
    b
        .file(userPath)
        .writeAsStringSync('the user has this open\n' * 32, flush: true);
    await b.settle(2);
    await a.settle(2);
    final userNames = namesFor(a, userPath);
    claim('held user file: synced to A', a.file(userPath).existsSync(), {
      'privateNames': userNames,
    });
    final userHolder = await _Holder.start(
      a.file(userPath).path,
      holderDir,
      'user',
    );
    holders.add(userHolder);
    note(
      'held user file: holder pid ${userHolder.process.pid} holds '
      '${a.file(userPath).path} (FileShare.None)',
    );
    delete(b, [userPath]);
    await b.settle(1);
    note('held user file: B deleted it in the cloud');
    final observed = <Map<String, Object?>>[];
    Future<Map<String, Object?>> observe(String when) async {
      final entry = a.store.entries[userPath];
      final row = entry == null
          ? null
          : Map<String, dynamic>.from(
              jsonDecode(jsonEncode(await projectEntry(a.engine, entry)))
                  as Map,
            );
      final seen = {
        'when': when,
        'fileExists': a.file(userPath).existsSync(),
        'row': row == null
            ? null
            : {
                'status': row['status'],
                'conflict': row['conflict'],
                'presentationErrors': row['presentationErrors'],
              },
        'operations': [
          for (final o in a.store.operations.values)
            if (o.path == userPath || o.data['entryPath'] == userPath)
              '${o.kind}${o.data['role'] == null ? '' : ':${o.data['role']}'}',
        ],
        'pending': a.engine.cleanup.pending.map(p.basename).toList(),
        'privateNamesInStaging': [
          for (final n in userNames)
            if (a.staging().contains(n)) n,
        ],
        'attention': await attention(a),
        'header': header(a),
        'message': a.engine.message,
      };
      observed.add(seen);
      note('held user file: $when: ${jsonEncode(seen)}');
      return seen;
    }

    await a.engine.tick();
    final first = await observe('after one pass while held');
    await a.engine.tick();
    final second = await observe('after a second pass while held');
    // Recorded, not claimed: while the file is held its row stays (the file
    // is still in the root) with the busy status (SC-048 F5).
    claim(
      'held user file: the header never says Needs attention while held',
      first['header'] != SyncStatus.attention.label &&
          second['header'] != SyncStatus.attention.label,
      {
        'header': [first['header'], second['header']],
      },
    );
    final userClosed = await userHolder.release();
    holders.remove(userHolder);
    note('held user file: holder released (closed at $userClosed)');
    await a.engine.tick();
    final after = await observe('after the next pass after release');
    claim(
      'held user file: the next pass after release converges (file, row, '
      'operations and private names gone)',
      after['fileExists'] == false &&
          noTrace(a, userPath) &&
          (after['pending'] as List).isEmpty &&
          (after['privateNamesInStaging'] as List).isEmpty &&
          (after['attention'] as List).isEmpty,
    );
    await b.settle(1);
    claim(
      'held user file: the deletion stands (not uploaded again, gone on B)',
      !b.file(userPath).existsSync() &&
          noTrace(b, userPath) &&
          !a.file(userPath).existsSync(),
    );
    claims['held user file: observed'] = observed;

    // ------------------------- A replacement while the old file is held open
    // (fix round 1, finding 3): B uploads a new version while another
    // process holds A's file open without delete sharing.
    final replacePath = path('held/replace.txt');
    const oldText = 'old version kept until the new one is installed\n';
    const newText = 'new version from device B\n';
    b.file(replacePath).writeAsStringSync(oldText * 16, flush: true);
    await b.settle(2);
    await a.settle(2);
    claim(
      'replacement: the old version is on A',
      a.file(replacePath).existsSync() &&
          a.file(replacePath).readAsStringSync() == oldText * 16,
    );
    final replaceHolder = await _Holder.start(
      a.file(replacePath).path,
      holderDir,
      'replace',
    );
    holders.add(replaceHolder);
    note(
      'replacement: holder pid ${replaceHolder.process.pid} holds '
      '${a.file(replacePath).path} (FileShare.None)',
    );
    b.file(replacePath).writeAsStringSync(newText * 16, flush: true);
    await b.settle(2);
    note('replacement: B uploaded the new version');
    // Sampled between the engine's await points during every pass below:
    // the old file must never be missing before the new one is installed.
    final missingSamples = <String>[];
    var samples = 0;
    final sampler = Timer.periodic(const Duration(milliseconds: 1), (_) {
      samples++;
      if (!a.file(replacePath).existsSync()) {
        missingSamples.add(DateTime.now().toIso8601String());
      }
    });
    Future<Map<String, Object?>> seeReplace(String when) async {
      final entry = a.store.entries[replacePath];
      final file = a.file(replacePath);
      String? text;
      try {
        text = file.existsSync() ? file.readAsStringSync() : null;
      } on FileSystemException catch (e) {
        text = 'unreadable: ${e.osError?.errorCode}';
      }
      final folderNames = Directory(
        p.join(a.tree.root.path, path('held')),
      ).listSync().map((f) => p.basename(f.path)).toList()..sort();
      final seen = {
        'when': when,
        'fileExists': file.existsSync(),
        'content': text == null
            ? null
            : text.startsWith('unreadable')
            ? text
            : text == oldText * 16
            ? 'old'
            : text == newText * 16
            ? 'new'
            : 'other',
        'status': entry?.status,
        'conflict': entry?.conflict,
        'operations': [
          for (final o in a.store.operations.values)
            if (o.path == replacePath || o.data['entryPath'] == replacePath)
              '${o.kind}${o.data['role'] == null ? '' : ':${o.data['role']}'}',
        ],
        'preservedCopies': entry?.preservedCopies.length,
        'folder': folderNames,
        'staging': a.staging().length,
        'attention': await attention(a),
        'header': header(a),
      };
      note('replacement: $when: ${jsonEncode(seen)}');
      return seen;
    }

    final replaceSeen = <Map<String, Object?>>[];
    await a.engine.tick();
    replaceSeen.add(await seeReplace('after one pass while held'));
    await a.engine.tick();
    replaceSeen.add(await seeReplace('after a second pass while held'));
    claim(
      'replacement while held: the old file stays at its name, no data '
      'lost, the header never says Needs attention',
      replaceSeen.every(
        (s) =>
            s['fileExists'] == true &&
            s['header'] != SyncStatus.attention.label,
      ),
      {
        'content': [for (final s in replaceSeen) s['content']],
        'status': [for (final s in replaceSeen) s['status']],
      },
    );
    final replaceClosed = await replaceHolder.release();
    holders.remove(replaceHolder);
    note('replacement: holder released (closed at $replaceClosed)');
    await a.engine.tick();
    replaceSeen.add(await seeReplace('after the next pass after release'));
    await a.engine.tick();
    replaceSeen.add(await seeReplace('after one more pass'));
    sampler.cancel();
    final last = replaceSeen.last;
    claim(
      'replacement: after release the new version is installed',
      last['content'] == 'new' && last['conflict'] == null,
      {
        'installedAfterPasses': [
          for (final s in replaceSeen.skip(2)) s['content'],
        ],
      },
    );
    claim(
      'replacement: the old file was never missing before the install',
      missingSamples.isEmpty,
      {'samples': samples, 'missing': missingSamples.length},
    );
    claim(
      'replacement: no set-aside copy is left (no conflict file, no '
      'preserved copy, no preserve or retained record, nothing pending)',
      (last['folder'] as List).every((n) => !'$n'.contains('(conflict')) &&
          (last['preservedCopies'] ?? 0) == 0 &&
          (last['operations'] as List).every(
            (o) => !'$o'.startsWith('preserve') && !'$o'.startsWith('retained'),
          ) &&
          a.engine.cleanup.pending.isEmpty &&
          (last['attention'] as List).isEmpty,
      {'folder': last['folder'], 'operations': last['operations']},
    );
    claims['replacement: observed'] = replaceSeen;

    // ------------- A cloud rename while A holds unsynced changed bytes (fix
    // round 1, finding 1): B renames the file; A changed it locally first.
    final oldName = path('ren/report.txt');
    final newName = path('ren/report renamed.txt');
    b.file(oldName)
      ..parent.createSync(recursive: true)
      ..writeAsStringSync('synced version\n' * 16, flush: true);
    await b.settle(2);
    await a.settle(2);
    final idBefore = a.store.entries[oldName]?.fileId;
    claim('rename: synced to A', a.file(oldName).existsSync(), {
      'fileId': idBefore,
    });
    b.file(oldName).renameSync(b.file(newName).path);
    await b.settle(2);
    note(
      'rename: B renamed it to "${p.posix.basename(newName)}"; '
      'B\'s row fileId ${b.store.entries[newName]?.fileId}',
    );
    claim(
      'rename: the cloud kept the file ID (a rename, not a delete + create)',
      idBefore != null && b.store.entries[newName]?.fileId == idBefore,
      {'before': idBefore, 'after': b.store.entries[newName]?.fileId},
    );
    const changed = 'changed on A, not yet synced\n';
    a.file(oldName).writeAsStringSync(changed * 8, flush: true);
    note('rename: A\'s user changed the file at the old name (unsynced)');
    List<String> renFolder() =>
        Directory(p.join(a.tree.root.path, path('ren')))
            .listSync()
            .map((f) => p.basename(f.path))
            .toList()
          ..sort();
    List<String> copies() => [
      for (final n in renFolder())
        if (n.contains('(conflict')) n,
    ];
    await a.engine.tick();
    final afterOne = renFolder();
    note('rename: after one pass A\'s folder holds ${jsonEncode(afterOne)}');
    await a.engine.tick();
    await a.engine.tick();
    final afterThree = renFolder();
    note(
      'rename: after three passes A\'s folder holds '
      '${jsonEncode(afterThree)}',
    );
    final aside = copies();
    String which(File f) {
      if (!f.existsSync()) return 'absent';
      final t = f.readAsStringSync();
      return t == changed * 8
          ? 'changed (A)'
          : t == 'synced version\n' * 16
          ? 'synced (cloud)'
          : 'other';
    }

    await b.settle(2);
    final renameSeen = {
      'aFolder': afterThree,
      'aNewName': which(a.file(newName)),
      'aOldNameExists': a.file(oldName).existsSync(),
      'aCopies': {for (final n in aside) n: which(a.file(path('ren/$n')))},
      'aRow': a.store.entries[newName]?.status,
      'aRowFileId': a.store.entries[newName]?.fileId,
      'bNewName': which(b.file(newName)),
      'bCopies': {for (final n in aside) n: which(b.file(path('ren/$n')))},
    };
    note('rename: observed ${jsonEncode(renameSeen)}');
    claims['rename: observed'] = renameSeen;
    // The accepted outcome (spec #62 fix round 2): the engine follows the
    // rename, so A's file moves to the new name with its edits and uploads
    // them; no conflict copy is made.
    claim(
      'rename: followed: the file is at the new name with A\'s changed '
      'bytes, the old name is gone, and no conflict copy is made',
      !a.file(oldName).existsSync() &&
          renameSeen['aNewName'] == 'changed (A)' &&
          aside.isEmpty,
      {'aNewName': renameSeen['aNewName'], 'copies': aside},
    );
    claim(
      'rename: further passes make no conflict copy',
      afterOne.every((n) => !n.contains('(conflict')) &&
          afterThree.every((n) => !n.contains('(conflict')),
      {'afterOne': afterOne, 'afterThree': afterThree},
    );
    claim(
      'rename: B converges to A\'s changed bytes at the new name',
      renameSeen['bNewName'] == 'changed (A)' &&
          (renameSeen['bCopies'] as Map).isEmpty,
    );
    claim(
      'end: no row anywhere needs attention on A or B',
      (await attention(a)).isEmpty && (await attention(b)).isEmpty,
    );
  } on Object catch (error, stack) {
    claim('fixture ran to the end', false, '$error\n$stack');
  } finally {
    for (final holder in holders) {
      holder.process.kill();
    }
    a.engine.close();
    b.engine.close();
    finish();
  }
  exit(failures.isEmpty ? 0 : 1);
}
