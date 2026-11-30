// Spec #62 acceptance row 2 (and the seeded half of rows 6 and 7): an
// upgraded profile shaped like the incident one, the candidate opening it
// (its one-time purge), and the end state checked. Reusable on every seat
// with a Dart toolchain and the native root library:
//
//   dart run tool/sync_first_seed.dart seed   WORK [--terminal 1000] [--downloads 600] [--phone]
//   dart run tool/sync_first_seed.dart open   WORK [--pause-ms 300]
//   dart run tool/sync_first_seed.dart verify WORK
//   dart run tool/sync_first_seed.dart state  WORK
//   dart run tool/sync_first_seed.dart pass   WORK
//
// `seed` makes WORK/files/anj-cloud (the synchronized root) and WORK/profile
// (the manifest and its private staging), writes no cloud request, and
// records the live files' hashes in WORK/seed.json. The rows are written with
// the manifest API, as an earlier client left them: about --terminal
// terminal rows under `Documents/Revit content` (deleted remotely, deleted,
// removed locally), --downloads complete `download` artifacts among them
// whose staging names hold the only link, orphan private files no record
// names, an uncertain artifact (its file replaced), a live row with a
// preserved copy (retained) and a check copy, a live row with Keep both's
// remoteCopy leftover, a recorded conflict, and one device-Trash entry that
// must stay. --phone adds phone folders' tagged (`phone-`) staging names.
//
// `open` constructs the engine exactly as the app's worker does, offline:
// its constructor runs the purge. --pause-ms prints `chunk <step> <rows>`
// after each committed chunk and sleeps, so a harness can kill it mid-purge
// (SIGKILL) and run `open` again. `verify` opens it once more (a second open
// must change nothing) and prints one JSON line; it exits 1 on any failure.
// `state` opens it and prints what is left (terminal rows, the pending
// unlink list, which seeded names are still in staging, attention rows);
// `pass` does the same after one offline pass (`SyncEngine.tick`, which ends
// with the cleanup every pass runs): with a staging name held open on
// Windows, the row goes at once and the name waits on the pending list for
// the next pass (tool/windows/sync_first_windows.ps1).
//
// Every command uses the platform's root boundary: Linux's, or on Windows
// anj_rootfs.dll (`ANJ_ROOTFS_LIBRARY`, else beside the executable).
import 'dart:convert';
import 'dart:io';

import 'package:anj_cloud/core/gateway/cloud_api.dart';
import 'package:anj_cloud/core/local/root_tree.dart';
import 'package:anj_cloud/core/ports/root_filesystem.dart';
import 'package:anj_cloud/core/state/manifest.dart';
import 'package:anj_cloud/core/state/model.dart';
import 'package:anj_cloud/core/sync/entry_projection.dart';
import 'package:anj_cloud/core/sync/sync_cleanup.dart';
import 'package:anj_cloud/core/sync/sync_engine.dart';
import 'package:anj_cloud/core/sync/sync_schedule.dart';
import 'package:anj_cloud/platform/native/native_root_fs.dart';
import 'package:anj_cloud/platform/windows/windows_root_fs.dart';
import 'package:crypto/crypto.dart';
import 'package:path/path.dart' as p;

const deletedFolder = 'Documents/Revit content';

Future<void> main(List<String> args) async {
  if (args.length < 2) {
    stderr.writeln('usage: sync_first_seed.dart seed|open|verify WORK [...]');
    exit(2);
  }
  final work = Directory(args[1]);
  int option(String name, int fallback) {
    final at = args.indexOf(name);
    return at < 0 ? fallback : int.parse(args[at + 1]);
  }

  switch (args[0]) {
    case 'seed':
      final result = seed(
        work,
        terminal: option('--terminal', 1000),
        downloads: option('--downloads', 600),
        phone: args.contains('--phone'),
      );
      stdout.writeln(jsonEncode(result));
    case 'open':
      final pause = option('--pause-ms', 0);
      if (pause > 0) {
        SyncCleanup.debugAfterChunk = (step, sofar) {
          stdout.writeln('chunk $step ${sofar.entries}');
          sleep(Duration(milliseconds: pause));
        };
      }
      final engine = open(work);
      stdout.writeln('opened ${engine.manifest.setting(SyncCleanup.purgeKey)}');
      engine.close();
    case 'verify':
      final verdict = await verify(work);
      stdout.writeln(jsonEncode(verdict));
      if (verdict['failed'] != null) exit(1);
    case 'state':
    case 'pass':
      final engine = open(work);
      if (args[0] == 'pass') {
        final watch = Stopwatch()..start();
        await engine.tick();
        stdout.writeln('pass ${watch.elapsedMilliseconds} ms');
      }
      stdout.writeln(jsonEncode(await state(work, engine)));
      engine.close();
    default:
      stderr.writeln('unknown command ${args[0]}');
      exit(2);
  }
}

String sha(List<int> bytes) => sha256.convert(bytes).toString();

/// This platform's root boundary: anj_rootfs.dll on Windows, else the
/// shared native library (Linux; Android and macOS pass their own).
RootFilesystem platformRootFs() =>
    Platform.isWindows ? windowsRootFilesystem() : NativeRootFs();

/// A second name [link] for the file [existing], as an install links it.
void hardLink(String existing, String link) {
  final result = Platform.isWindows
      // mklink /H needs no elevation (CreateHardLinkW).
      // mklink reads a '/' as a switch: Windows separators only.
      ? Process.runSync('cmd', [
          '/d',
          '/c',
          'mklink',
          '/H',
          p.normalize(link),
          p.normalize(existing),
        ])
      : Process.runSync('ln', [existing, link]);
  if (result.exitCode != 0 || !File(link).existsSync()) {
    throw FileSystemException(
      'hard link failed (${result.exitCode}): ${result.stderr}',
      link,
    );
  }
}

/// A fresh staging name as the engine makes them.
String _name(String role, int i, {bool phone = false}) =>
    '${phone ? 'phone-' : ''}$role-${i.toRadixString(16).padLeft(32, '0')}';

/// Where root path [path] is on disk: through the phone folders' mapping
/// (Android, spec #52), else beneath the root.
String onDisk(RootTree tree, String path) =>
    tree.phoneFolders?.absolutePath(path) ?? '${tree.root.path}/$path';

/// Every name in the private staging area: the profile's staging folder and,
/// on Android, the phone folders' shared staging.
List<String> stagingNames(RootTree tree) => [
  for (final folder in [tree.staging.path, ?tree.phoneFolders?.sharedStagePath])
    if (Directory(folder).existsSync())
      for (final item in Directory(folder).listSync()) p.basename(item.path),
]..sort();

/// Seeds [work]; returns the counts it wrote. [native] is the platform's
/// root boundary (the Linux one by default; Android's maps the phone
/// folders).
Map<String, Object?> seed(
  Directory work, {
  int terminal = 1000,
  int downloads = 600,
  bool phone = false,
  RootFilesystem? native,
  String tag = 'seed',
}) {
  if (work.existsSync() && work.listSync().isNotEmpty) {
    throw StateError('The work folder must be absent or empty.');
  }
  native ??= platformRootFs();
  final profile = Directory('${work.path}/profile')
    ..createSync(recursive: true);
  final tree = RootTree.setup(
    (Directory('${work.path}/files')..createSync(recursive: true)).path,
    'seed0000',
    native,
    profileDir: profile.path,
  );
  final store = Manifest(profile)
    ..setSetting('retention', 'local')
    ..setSetting('profileId', 'seed0000')
    ..setSetting('root', tree.root.path)
    ..setSetting('staging', tree.staging.path);
  final guard = native.releaseGuard();
  final stage = native.identity(tree.stageFd);
  var counter = 0;
  String staged(String name) => p.join(tree.staging.path, name);
  // A phone folder's tagged name lands in shared staging (spec #52).
  File put(String name, String text) =>
      File(tree.stagedFile(staged(name)).path)
        ..writeAsStringSync(text, flush: true);
  String identity(String name) => guard.info(tree.stageFd, name).identity;
  Operation artifact(
    String path,
    String name,
    String role, {
    String? identity,
    String? entryPath,
    String phase = 'complete',
    String? hash,
  }) {
    final op =
        Operation(
            '${++counter}'.padLeft(32, '0'),
            'artifact',
            path,
            staged: staged(name),
            phase: phase,
            hash: hash,
            expectedEtag: '"seed"',
          )
          ..data = {
            'role': role,
            'name': name,
            'directoryIdentity': stage,
            'identity': ?identity,
            'entryPath': ?entryPath,
          };
    store.operations[op.id] = op;
    return op;
  }

  final live = <String, String>{};
  // [tag] keeps a shared device's phone folders apart from other runs.
  final projects = 'Documents/anj-f29-$tag projects';
  Entry liveFile(String path, String text) {
    final file = File(onDisk(tree, path))
      ..parent.createSync(recursive: true)
      ..writeAsStringSync(text, flush: true);
    for (
      var parent = p.posix.dirname(path);
      parent != '.';
      parent = p.posix.dirname(parent)
    ) {
      store.entries.putIfAbsent(
        parent,
        () => Entry(parent, ItemKind.directory)
          ..etag = '"seed-dir"'
          ..expectedPresent = true
          ..status = 'current local',
      );
    }
    final hash = sha(file.readAsBytesSync());
    live[path] = hash;
    // Its download's staging name: a hard link to the file, as installs
    // make where the platform can link (not Android: installs rename).
    if (native!.hardLinks) {
      final alias = _name('download', 50000 + live.length);
      hardLink(file.path, staged(alias));
      artifact(
        path,
        alias,
        'download',
        identity: identity(alias),
        entryPath: path,
        hash: hash,
      );
    }
    return store.entries[path] = Entry(path, ItemKind.file)
      ..etag = '"seed-$hash"'
      ..baselineHash = hash
      ..localHash = hash
      ..size = text.length
      ..expectedPresent = true
      ..status = 'current local'
      ..recordRemoteVersion('"seed-$hash"', hash);
  }

  for (var i = 0; i < 20; i++) {
    liveFile('$projects/report $i.txt', 'live report $i\n' * 20);
  }
  if (phone) {
    liveFile('Music/anj-f29-$tag/track.mp3', 'phone music bytes\n' * 50);
    liveFile('Videos/anj-f29-$tag/clip.mp4', 'phone video bytes\n' * 50);
    // The user's own files in the phone folders, not yet synchronized:
    // nothing may touch them.
    for (final path in [
      'Music/anj-f29-$tag/untracked song.mp3',
      'Videos/anj-f29-$tag/untracked clip.mp4',
      'Documents/anj-f29-$tag/untracked note.txt',
    ]) {
      final file = File(onDisk(tree, path))
        ..parent.createSync(recursive: true)
        ..writeAsStringSync('the user\'s own $path\n' * 30, flush: true);
      live[path] = sha(file.readAsBytesSync());
    }
  }
  // Terminal rows under one folder; downloads among them hold the only
  // link to bytes long gone from the root.
  var made = 0;
  var downloadsMade = 0;
  store.entries[deletedFolder] = Entry(deletedFolder, ItemKind.directory)
    ..status = 'deleted remotely';
  for (var family = 0; made < terminal; family++) {
    final folder = '$deletedFolder/Family ${family.toString().padLeft(3, '0')}';
    store.entries[folder] = Entry(folder, ItemKind.directory)
      ..status = 'deleted remotely';
    made++;
    for (var i = 0; i < 24 && made < terminal; i++, made++) {
      final path = '$folder/part $i.rfa';
      store.entries[path] = Entry(path, ItemKind.file)
        ..status = switch (made % 10) {
          0 => 'deleted',
          1 => 'removed locally',
          _ => 'deleted remotely',
        };
      if (downloadsMade < downloads) {
        final name = _name(
          'download',
          ++downloadsMade,
          phone: phone && downloadsMade % 5 == 0,
        );
        put(name, 'gone $path\n');
        artifact(path, name, 'download', identity: identity(name));
      }
    }
  }
  final terminalRows = store.entries.values
      .where((e) => isTerminalStatus(e.status))
      .length;
  // Orphans: engine-made names no record mentions.
  final orphans = [
    for (var i = 0; i < 8; i++) _name('download', 60000 + i),
    _name('upload', 60100),
    _name('preserved', 60101),
    if (phone) _name('download', 60102, phone: true),
    '.anj-install-${'7' * 16}',
  ];
  for (final name in orphans) {
    put(name, 'orphan $name\n');
  }
  // An uncertain record: its file was replaced since it was recorded.
  final uncertain = _name('download', 61000);
  put(uncertain, 'replaced');
  artifact(
    '$projects/report 0.txt',
    uncertain,
    'download',
    identity: 'replaced:0',
  );
  // A live row's preserved (retained) and check copies.
  final keeper = '$projects/report 1.txt';
  final preserved = _name('preserved', 61001);
  put(preserved, 'an older version');
  artifact(keeper, preserved, 'preserved', identity: identity(preserved));
  final retained = Operation(
    uniqueId(),
    'retained',
    keeper,
    staged: staged(preserved),
  );
  store.operations[retained.id] = retained;
  store.entries[keeper]!.preservedCopies = [staged(preserved)];
  final check = _name('check', 61002);
  put(check, 'checked bytes');
  artifact(keeper, check, 'check', identity: identity(check));
  // Keep both's remoteCopy leftover on a live row, and a recorded conflict.
  final both = '$projects/report 2.txt';
  final remote = _name('conflict', 61003);
  put(remote, 'the cloud version kept by Keep both');
  artifact(both, remote, 'conflict', identity: identity(remote));
  store.entries[both]!.remoteCopy = staged(remote);
  store.entries['$projects/report 3.txt']!.conflict =
      'Both versions changed. Complete copies are retained.';
  // A device-Trash entry an earlier version made: it stays until it expires.
  final trashed = _name('preserved', 61004);
  put(trashed, 'in the device trash');
  final trash = Operation(
    uniqueId(),
    'trash',
    '$projects/old.txt',
    staged: staged(trashed),
  )..data = {'at': DateTime.now().millisecondsSinceEpoch, 'size': 19};
  store.operations[trash.id] = trash;
  store.save();
  final summary = {
    'root': tree.root.path,
    'staging': tree.staging.path,
    'profile': profile.path,
    'live': live,
    'terminalRows': terminalRows,
    'downloadArtifacts': downloadsMade,
    'orphans': orphans,
    'kept': [trashed],
    'doomed': [uncertain, preserved, check, remote],
    'phone': phone,
    'stagingFiles': stagingNames(tree).length,
  };
  File('${work.path}/seed.json').writeAsStringSync(jsonEncode(summary));
  store.close();
  tree.close();
  return summary;
}

/// The engine as the worker opens it (offline): the purge runs here.
SyncEngine open(Directory work, {RootFilesystem? native}) {
  final seeded =
      jsonDecode(File('${work.path}/seed.json').readAsStringSync()) as Map;
  final store = Manifest(Directory(seeded['profile'] as String));
  final tree = RootTree(
    Directory(seeded['root'] as String),
    Directory(seeded['staging'] as String),
    native ?? platformRootFs(),
  );
  return SyncEngine(store, tree, const DisconnectedCloud());
}

/// What [engine]'s profile holds now: the purge record, terminal rows, the
/// pending unlink list, which seeded names (`seed.json` `doomed`, `orphans`
/// and the first terminal download) are still in staging, and the rows
/// that would ask for attention, with the header status they derive.
Future<Map<String, Object?>> state(Directory work, SyncEngine engine) async {
  final seeded =
      jsonDecode(File('${work.path}/seed.json').readAsStringSync()) as Map;
  final store = engine.manifest;
  final names = stagingNames(engine.tree);
  final watched = <String>{
    _name('download', 1),
    ...(seeded['doomed'] as List).cast<String>(),
    ...(seeded['orphans'] as List).cast<String>(),
  };
  final attention = <String>[];
  for (final entry in store.entries.values) {
    final row =
        jsonDecode(jsonEncode(await projectEntry(engine, entry))) as Map;
    if (row['conflict'] != null ||
        (row['presentationErrors'] as List).isNotEmpty) {
      attention.add(entry.path);
    }
  }
  return {
    'purge': jsonDecode(store.setting(SyncCleanup.purgeKey) ?? 'null'),
    'terminalEntries': store.entries.values
        .where((e) => isTerminalStatus(e.status))
        .length,
    'rowsUnderDeletedFolder': store.entries.keys
        .where((k) => k == deletedFolder || p.posix.isWithin(deletedFolder, k))
        .length,
    'pending': [for (final name in engine.cleanup.pending) p.basename(name)],
    'stillInStaging': [
      for (final name in watched)
        if (names.contains(name)) name,
    ]..sort(),
    'stagingFiles': names.length,
    'attention': attention,
    'header': deriveStatus(
      paused: false,
      offline: false,
      unpaired: false,
      message: engine.message,
      entries: store.entries.values,
      operations: store.operations.values,
    ).label,
  };
}

String _dump(SyncEngine engine) => jsonEncode({
  'entries': [for (final e in engine.manifest.entries.values) e.toJson()]
    ..sort((a, b) => (a['path'] as String).compareTo(b['path'] as String)),
  'operations': [for (final o in engine.manifest.operations.values) o.toJson()]
    ..sort((a, b) => (a['id'] as String).compareTo(b['id'] as String)),
  'staging': stagingNames(engine.tree),
});

Future<Map<String, Object?>> verify(
  Directory work, {
  RootFilesystem Function()? native,
}) async {
  final seeded =
      jsonDecode(File('${work.path}/seed.json').readAsStringSync()) as Map;
  final claims = <String, Object?>{};
  String? failed;
  void claim(String name, bool passed, [Object? detail]) {
    claims[name] = detail ?? passed;
    if (!passed) failed ??= name;
  }

  var engine = open(work, native: native?.call());
  final store = engine.manifest;
  final purge = jsonDecode(store.setting(SyncCleanup.purgeKey) ?? '{}') as Map;
  claim('purge finished', purge['step'] == 'done', purge);
  final terminal = store.entries.values
      .where((e) => isTerminalStatus(e.status))
      .length;
  claim('0 terminal entries', terminal == 0, terminal);
  final underDeleted = [
    for (final path in store.entries.keys)
      if (path == deletedFolder || p.posix.isWithin(deletedFolder, path)) path,
    for (final op in store.operations.values)
      if (op.path == deletedFolder || p.posix.isWithin(deletedFolder, op.path))
        op.path,
  ];
  claim(
    'no row or operation under the deleted folder',
    underDeleted.isEmpty,
    underDeleted.length,
  );
  final keep = engine.cleanup.referencedNames();
  final names = stagingNames(engine.tree);
  final orphans = [
    for (final name in names)
      if (engineStagingName.hasMatch(name) && !keep.contains(name)) name,
  ];
  claim('0 orphan private files', orphans.isEmpty, orphans);
  final doomed = [
    for (final name in [
      ...seeded['doomed'] as List,
      ...seeded['orphans'] as List,
    ])
      if (names.contains(name)) name,
  ];
  claim('seeded copies and orphans gone', doomed.isEmpty, doomed);
  claim(
    'the device-Trash entry stays',
    (seeded['kept'] as List).every(names.contains) &&
        store.operations.values.any((o) => o.kind == 'trash'),
  );
  final recovery = [
    for (final e in store.entries.values)
      if (e.preservedCopies.isNotEmpty ||
          e.remoteCopy != null ||
          e.conflict != null)
        e.path,
    for (final o in store.operations.values)
      if (o.kind == 'retained') o.path,
  ];
  claim('no Recovery rows or copies', recovery.isEmpty, recovery);
  claim(
    'pending unlink list empty',
    store.setting(SyncCleanup.pendingKey) == null,
  );
  final changed = <String>[];
  for (final MapEntry(key: path, value: hash)
      in (seeded['live'] as Map).cast<String, String>().entries) {
    final file = File(onDisk(engine.tree, path));
    if (!file.existsSync() || sha(file.readAsBytesSync()) != hash) {
      changed.add(path);
    }
  }
  claim('live files byte-identical', changed.isEmpty, {
    'checked': (seeded['live'] as Map).length,
    'changed': changed,
  });
  final projected = [
    for (final entry in store.entries.values)
      Map<String, dynamic>.from(
        jsonDecode(jsonEncode(await projectEntry(engine, entry))) as Map,
      ),
  ];
  // The Library shows projected rows, and a folder-context row only above
  // one of them (ui/library_view.dart libraryRows): with no projected row
  // at or under the deleted folder, neither can appear.
  final context = [
    for (final row in projected)
      if (row['path'] == deletedFolder ||
          p.posix.isWithin(deletedFolder, row['path'] as String))
        row['path'],
  ];
  claim(
    'no Library or folder-context row for the deleted folder',
    context.isEmpty,
    context,
  );
  final attention = [
    for (final row in projected)
      if (row['conflict'] != null ||
          (row['presentationErrors'] as List).isNotEmpty)
        row['path'],
  ];
  claim('nothing needs attention', attention.isEmpty, attention);
  final before = _dump(engine);
  engine.close();
  engine = open(work, native: native?.call());
  final after = _dump(engine);
  claim('a second open changes nothing', before == after);
  claims['totals'] = purge['totals'];
  claims['stagingFiles'] = {
    'before': seeded['stagingFiles'],
    'after': stagingNames(engine.tree).length,
  };
  engine.close();
  return {'claims': claims, 'failed': ?failed};
}
