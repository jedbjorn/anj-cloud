import 'dart:convert';
import 'dart:io';

import 'package:path/path.dart' as p;

import '../local/root_tree.dart';
import '../ports/phone_folders.dart';
import '../state/manifest.dart';
import '../state/model.dart';
import 'sync_engine.dart';
import 'top_folders.dart';

/// What one unlink in the private area did.
enum PrivateUnlink {
  /// The name was there and is gone now.
  removed,

  /// Nothing was there (already gone).
  absent,

  /// Not a name directly inside this profile's private area: never touched.
  outside,

  /// It could not be removed now (open on Windows, busy, permissions): the
  /// name is kept and retried at the next pass.
  deferred,
}

/// The only files this feature ever deletes (spec #62 Cleanup Rule, decision
/// #209 (1)): names directly inside this profile's private staging area —
/// `<profile>/staging/`, the `.anj-cloud-staging-<id8>` or legacy
/// `.anj-cloud-<profileId>` folder beside the root, whichever this profile
/// stages in — and, for a phone folder's tagged name (`phone-`), Android's
/// shared staging folder.
///
/// The guard is the path itself: a name is resolved through the open
/// staging descriptor ([RootTree.stagedFile]) and must be a single component
/// directly inside it; anything else (a root path, another profile's area,
/// an absolute path elsewhere, `..`) is [PrivateUnlink.outside] and is never
/// touched. No symlink is followed: a link in the area is removed as a link
/// and its target stays; a folder is removed without following any link
/// inside it. A hard link from the area to a name elsewhere is removed and
/// the other name keeps its bytes. No link count, identity or hash proof is
/// required (decision #209).
class PrivateArea {
  PrivateArea(this.tree);
  final RootTree tree;

  /// Test seam: removes the item at [path] (already resolved inside the
  /// area); throws a [FileSystemException] when it cannot now (a Windows
  /// open handle). Null: the platform removal below.
  void Function(String path, FileSystemEntityType type)? unlinkHook;

  /// [staged] as recorded (an absolute staging path, or a bare name) in the
  /// private staging folder's own spelling.
  String recorded(String staged) =>
      staged.contains('/') || staged.contains(r'\')
      ? staged
      : p.join(tree.staging.path, staged);

  /// The path through which [staged] is reached inside the area, or null
  /// when it is not a name directly inside it.
  String? resolve(String staged) {
    final name = p.basename(staged);
    if (name.isEmpty ||
        name == '.' ||
        name == '..' ||
        name.contains('/') ||
        name.contains(r'\') ||
        name.contains('\x00')) {
      return null;
    }
    try {
      return tree.stagedFile(recorded(staged)).path;
    } on FileSystemException {
      return null;
    }
  }

  /// The size of [staged] as it stands (0 when absent or not a file).
  int sizeOf(String staged) {
    final path = resolve(staged);
    if (path == null) return 0;
    try {
      final stat = FileStat.statSync(path);
      // statSync follows a link; a link's own size is what goes.
      return FileSystemEntity.typeSync(path, followLinks: false) ==
              FileSystemEntityType.file
          ? stat.size
          : 0;
    } on FileSystemException {
      return 0;
    }
  }

  /// A phone folder's tagged name while Android's shared staging cannot be
  /// reached (All files access revoked, storage unmounted): not reachable
  /// now, never "outside" (spec #62 fix round 1: its unlink stays owed).
  bool unreachable(String staged) {
    final phone = tree.phoneFolders;
    return phone != null &&
        p.basename(staged).startsWith(sharedStagingTag) &&
        (phone.paused || phone.sharedStagePath == null);
  }

  /// Removes [staged] from the private area. Never throws.
  PrivateUnlink unlink(String staged) {
    final path = resolve(staged);
    if (path == null) {
      return unreachable(staged)
          ? PrivateUnlink.deferred
          : PrivateUnlink.outside;
    }
    try {
      final type = FileSystemEntity.typeSync(path, followLinks: false);
      if (type == FileSystemEntityType.notFound) return PrivateUnlink.absent;
      final hook = unlinkHook;
      if (hook != null) {
        hook(path, type);
      } else if (type == FileSystemEntityType.link) {
        // The link itself, never its target.
        Link(path).deleteSync();
      } else if (type == FileSystemEntityType.directory) {
        // Links inside are removed as links, never followed.
        Directory(path).deleteSync(recursive: true);
      } else {
        File(path).deleteSync();
      }
      return PrivateUnlink.removed;
    } on FileSystemException {
      return FileSystemEntity.typeSync(path, followLinks: false) ==
              FileSystemEntityType.notFound
          ? PrivateUnlink.absent
          : PrivateUnlink.deferred;
    }
  }
}

/// Totals of one cleanup, for the client log and the purge record.
class CleanupTotals {
  int entries = 0;
  int operations = 0;
  int names = 0;
  int bytes = 0;
  int deferred = 0;
  void add(CleanupTotals other) {
    entries += other.entries;
    operations += other.operations;
    names += other.names;
    bytes += other.bytes;
    deferred += other.deferred;
  }

  Map<String, int> toJson() => {
    'entries': entries,
    'operations': operations,
    'names': names,
    'bytes': bytes,
    'deferred': deferred,
  };
  static CleanupTotals fromJson(Object? json) {
    final map = json is Map ? json : const {};
    int read(String key) => map[key] is int ? map[key] as int : 0;
    return CleanupTotals()
      ..entries = read('entries')
      ..operations = read('operations')
      ..names = read('names')
      ..bytes = read('bytes')
      ..deferred = read('deferred');
  }

  @override
  String toString() =>
      '$entries entries, $operations operations, $names names, $bytes bytes'
      '${deferred == 0 ? '' : ', $deferred deferred'}';
}

/// Work that is still moving an item (a move, an interrupted preserve or
/// folder creation, a device-trash restore): its row waits for it to finish.
const _movingKinds = {'move', 'preserve', 'createFolder', 'recover'};

/// Records that are not a row's private copies or pending work: device-trash
/// entries (left to expire, spec #62) and exclusion bookkeeping.
const _keptKinds = {'trash', 'excluded-entry', 'excluded-operation'};

/// Operation kinds a terminal row's cleanup never cancels.
const _untouchedKinds = {..._movingKinds, ..._keptKinds};

/// Records that are never pending work.
const _passiveKinds = {'artifact', 'retained', ..._keptKinds};

/// A name the engine generates in staging (`[phone-]<label>-<32 hex>[-…]`)
/// or an interrupted install's copy. Only such names are ever swept as
/// orphans; anything else in the folder (a `.nomedia` marker) stays.
final engineStagingName = RegExp(
  r'^(?:phone-)?[a-z][a-z0-9-]*-[0-9a-f]{32}(?:-.*)?$|^\.anj-install-',
);

/// Spec #62: deleted means gone, no stuck rows.
///
/// [clearTerminal] applies the Cleanup Rule to every row in a terminal
/// state ([terminalStatuses]): its pending work is cancelled, every private
/// name it owns is deleted, and the row is removed. The engine runs it at
/// the end of every pass, so a deletion leaves the Library, search and the
/// Recent/New chips in the pass that saw it.
///
/// Crash safety: the rows and operations go first, in one transaction with
/// the names they owned added to a durable pending list
/// ([pendingKey]); the names are unlinked afterwards and leave the list once
/// gone. A name that cannot be removed now (a Windows open handle) stays on
/// the list and is retried at the next pass; it never keeps its row.
///
/// [purgeOnce] is the one-time purge of an upgraded profile
/// ([purgeKey]), run by the engine's constructor before any pass.
class SyncCleanup {
  SyncCleanup(this.engine) : area = PrivateArea(engine.tree);
  final SyncEngine engine;
  final PrivateArea area;

  static const pendingKey = 'cleanupPendingUnlinksV1';
  static const purgeKey = 'syncFirstCleanupV1';

  /// Rows cleared per transaction during the one-time purge.
  int chunkRows = 200;

  /// Test seam: called after each committed purge chunk (a crash point).
  void Function(String step, CleanupTotals sofar)? afterChunk;

  /// The same seam for a purge run by the engine's constructor, before any
  /// instance hook can be set (the seeded-profile fixture's kill point).
  static void Function(String step, CleanupTotals sofar)? debugAfterChunk;

  void _chunkDone(String step, CleanupTotals sofar) =>
      (afterChunk ?? debugAfterChunk)?.call(step, sofar);

  /// The private names [op] holds: its staged file and, for a staging
  /// record, its recorded name.
  Set<String> namesOf(Operation op) => {
    if (op.staged != null) area.recorded(op.staged!),
    if (op.kind == 'artifact' && op.data['name'] is String)
      p.join(engine.tree.staging.path, op.data['name'] as String),
  };

  /// Every staging name a manifest record mentions, as bare names: staged
  /// files, recorded names and any name-shaped string in operation data (an
  /// editor completion's plan), plus the copies rows list and the names
  /// waiting in [pendingKey]. A name in this set is never an orphan.
  Set<String> referencedNames({
    Iterable<Operation>? operations,
    Iterable<Entry>? entries,
  }) {
    final names = <String>{};
    void visit(Object? value) {
      if (value is String) {
        final base = p.basename(value);
        if (engineStagingName.hasMatch(base)) names.add(base);
      } else if (value is Map) {
        value.values.forEach(visit);
      } else if (value is List) {
        value.forEach(visit);
      }
    }

    for (final op in operations ?? engine.manifest.operations.values) {
      visit(op.staged);
      visit(op.data);
    }
    for (final entry in entries ?? engine.manifest.entries.values) {
      visit(entry.remoteCopy);
      visit(entry.workingCopy);
      visit(List<String>.of(entry.preservedCopies));
    }
    return names;
  }

  List<String> get pending {
    try {
      return (jsonDecode(engine.manifest.setting(pendingKey) ?? '[]') as List)
          .cast<String>();
    } catch (_) {
      return const [];
    }
  }

  /// A row this rule takes now: terminal, not a top folder (decision #163),
  /// and nothing still moving it.
  bool clearable(Entry entry) =>
      isTerminalStatus(entry.status) &&
      !_moving(entry.path) &&
      !_folderStillHere(entry);

  /// A folder row whose folder is still here (its removal waits for a file
  /// held open) keeps its row until the next pass removes it; one kept only
  /// for excluded files is ignored instead ([IgnoredPaths]).
  bool _folderStillHere(Entry entry) {
    if (entry.kind != ItemKind.directory ||
        engine.ignored.contains(entry.path)) {
      return false;
    }
    try {
      return engine.tree.statItem(entry.path) != null;
    } on Object {
      return true;
    }
  }

  bool _moving(String path) => engine.manifest
      .operationsAt(path)
      .any((Operation o) => _movingKinds.contains(o.kind));

  /// Applies the Cleanup Rule to every clearable terminal row (at most
  /// [limit] rows, subtrees included, when given). Returns the totals;
  /// [removedPaths] receives every row removed.
  CleanupTotals clearTerminal({
    int? limit,
    Map<String, String>? settings,
    void Function(Iterable<String> paths)? removedPaths,
    bool Function(Entry entry)? also,
  }) {
    final totals = CleanupTotals();
    final entries = engine.manifest.entries;
    final roots =
        entries.values
            .where(
              (Entry e) =>
                  (isTerminalStatus(e.status) || (also?.call(e) ?? false)) &&
                  !isTopFolder(e.path) &&
                  !_moving(e.path) &&
                  !_folderStillHere(e),
            )
            .map((Entry e) => e.path)
            .toList()
          ..sort();
    if (roots.isEmpty && settings == null) return totals;
    var rows = <String>{};
    for (final root in roots) {
      if (rows.contains(root)) continue;
      rows.add(root);
      final entry = entries[root]!;
      if (entry.kind != ItemKind.directory) continue;
      // A folder's terminal state covers its subtree: every row below it
      // that is terminal too, or that holds nothing here or in the cloud.
      // A live row below it (an item that came back) keeps its own row.
      for (final child in entries.values) {
        if (!p.posix.isWithin(root, child.path) || isTopFolder(child.path)) {
          continue;
        }
        final gone =
            isTerminalStatus(child.status) ||
            (child.etag == null &&
                !child.expectedPresent &&
                child.conflict == null &&
                !engine.localIdentities.containsKey(child.path));
        if (gone && !_moving(child.path) && !_folderStillHere(child)) {
          rows.add(child.path);
        }
      }
    }
    if (limit != null && rows.length > limit) {
      // A bounded chunk: deepest rows first, so a folder's row goes only
      // with or after everything beneath it, and a crash between chunks
      // leaves the folder terminal for the next one.
      int depth(String path) => '/'.allMatches(path).length;
      rows = (rows.toList()..sort((a, b) {
            final order = depth(b).compareTo(depth(a));
            return order != 0 ? order : a.compareTo(b);
          }))
          .take(limit)
          .toSet();
    }
    // A device-Trash entry an earlier version made keeps its copy and the
    // staging record its Restore relies on until it expires.
    final held = _heldNames();
    final cancelled = <Operation>[
      for (final op in engine.manifest.operations.values)
        if (!_untouchedKinds.contains(op.kind) &&
            !namesOf(op).any((n) => held.contains(p.basename(n))) &&
            rows.contains(
              op.kind == 'artifact'
                  ? (op.data['entryPath'] ?? op.path) as String
                  : op.path,
            ))
          op,
    ];
    final owned = <String>{
      for (final op in cancelled) ...namesOf(op),
      for (final path in rows) ...[
        ?entries[path]!.remoteCopy,
        ?entries[path]!.workingCopy,
        ...entries[path]!.preservedCopies,
      ],
    }.map(area.recorded).toSet();
    // A name another, remaining record still holds (a device-trash copy, a
    // live row's alias) is not this row's to delete.
    final cancelledIds = {for (final op in cancelled) op.id};
    final keep = referencedNames(
      operations: engine.manifest.operations.values.where(
        (Operation o) => !cancelledIds.contains(o.id),
      ),
      entries: entries.values.where((Entry e) => !rows.contains(e.path)),
    );
    final doomed = owned
        .where((name) => !keep.contains(p.basename(name)))
        .toSet();
    for (final op in cancelled) {
      engine.manifest.operations.remove(op.id);
    }
    for (final path in rows) {
      entries.remove(path);
    }
    totals
      ..entries = rows.length
      ..operations = cancelled.length;
    engine.manifest.save(
      settings: {
        if (doomed.isNotEmpty)
          pendingKey: jsonEncode({...pending, ...doomed}.toList()..sort()),
        ...?settings,
      },
    );
    if (rows.isNotEmpty) removedPaths?.call(rows);
    if (doomed.isNotEmpty) totals.add(drainPending());
    return totals;
  }

  /// Names records this rule never cancels still hold (device-Trash entries,
  /// exclusion bookkeeping).
  Set<String> _heldNames() => referencedNames(
    operations: engine.manifest.operations.values.where(
      (Operation o) => _keptKinds.contains(o.kind),
    ),
    entries: const [],
  );

  /// Deletes the private names [staged] now (a check copy once its download
  /// is installed, a replaced file's preserved copy, a discarded editor
  /// copy): every record and reference to them goes first, then the names.
  CleanupTotals discard(Iterable<String> staged) {
    // Never a name live work still holds (an editor session, an upload, an
    // eviction) or a device-Trash entry.
    final held = {
      ..._heldNames(),
      ...referencedNames(
        operations: engine.manifest.operations.values.where(
          (Operation o) => !const {'artifact', 'retained'}.contains(o.kind),
        ),
        entries: const [],
      ),
    };
    final names = {
      for (final name in staged)
        if (!held.contains(p.basename(name))) area.recorded(name),
    };
    if (names.isEmpty) return CleanupTotals();
    final bare = {for (final name in names) p.basename(name)};
    bool mine(String? value) =>
        value != null && bare.contains(p.basename(value));
    engine.manifest.operations.removeWhere(
      (_, Operation o) =>
          (o.kind == 'artifact' || o.kind == 'retained') && mine(o.staged),
    );
    for (final entry in engine.manifest.entries.values) {
      if (entry.preservedCopies.any(mine)) {
        entry.preservedCopies = [
          for (final copy in entry.preservedCopies)
            if (!mine(copy)) copy,
        ];
      }
      if (mine(entry.remoteCopy)) entry.remoteCopy = null;
    }
    engine.manifest.save(
      settings: {
        pendingKey: jsonEncode({...pending, ...names}.toList()..sort()),
      },
    );
    return drainPending();
  }

  /// No row keeps a Recovery copy (spec #62): a `retained` record or a
  /// preserved copy a live row still lists (a replacement or deletion
  /// interrupted by a crash, a copy an earlier version made) goes, unless a
  /// preserve is still being replayed for it.
  CleanupTotals dropRecoveryCopies() {
    bool waits(String path) => _moving(path) || _editing(path);
    // A replacement's file is the live file until the new version is in
    // place (it goes back to its name if the install never happens). Once a
    // pass has established the row at its name (a replacement interrupted
    // after its install), the set-aside copy is obsolete (fix round 2).
    final replacing = {
      for (final op in engine.manifest.operations.values)
        if (op.data['replacing'] == true &&
            op.staged != null &&
            !_established(op.path))
          p.basename(op.staged!),
    };
    final names = <String>{
      for (final op in engine.manifest.operations.values)
        if (op.kind == 'retained' && op.staged != null && !waits(op.path))
          op.staged!,
      for (final entry in engine.manifest.entries.values)
        if (!waits(entry.path)) ...entry.preservedCopies,
    }..removeWhere((name) => replacing.contains(p.basename(name)));
    return discard(names);
  }

  /// The row at [path] is synchronized with the cloud and its file is at its
  /// name: whatever was set aside for a replacement there is obsolete.
  bool _established(String path) {
    final entry = engine.manifest.entries[path];
    if (entry == null ||
        entry.kind != ItemKind.file ||
        entry.etag == null ||
        entry.baselineHash == null ||
        !entry.expectedPresent ||
        entry.status != 'current local' ||
        engine.operation(path, 'upload') != null) {
      return false;
    }
    try {
      return engine.tree.statItem(path)?.kind == ItemKind.file;
    } on FileSystemException {
      return false;
    }
  }

  /// An editor session or its Finish is still in progress on [path]: a copy
  /// its completion set aside (an editor's save racing the Finish) waits
  /// until that work ends.
  bool _editing(String path) => engine.manifest
      .operationsAt(path)
      .any((Operation o) => o.kind == 'working' || o.kind == 'finish-editing');

  /// Unlinks the names on the pending list; a name gone (or never ours)
  /// leaves the list, a deferred one stays for the next pass.
  CleanupTotals drainPending() {
    final totals = CleanupTotals();
    final names = pending;
    if (names.isEmpty) return totals;
    // Durable before anything is unlinked (decision #137 (1)): the rows
    // that owned these names are gone first.
    engine.manifest.commitPoint();
    final keep = referencedNames();
    final left = <String>[];
    final counted = <String>{};
    for (final name in names) {
      if (keep.contains(p.basename(name))) continue;
      final size = area.sizeOf(name);
      final identity = _identity(name);
      switch (area.unlink(name)) {
        case PrivateUnlink.removed:
          totals.names++;
          // Hard-linked names share their bytes; each file counts once.
          if (identity == null || counted.add(identity)) totals.bytes += size;
        case PrivateUnlink.absent:
        case PrivateUnlink.outside:
          break;
        case PrivateUnlink.deferred:
          totals.deferred++;
          left.add(name);
      }
    }
    if (left.length != names.length) {
      if (left.isEmpty) {
        engine.manifest.deleteSetting(pendingKey);
      } else {
        engine.manifest.setSetting(pendingKey, jsonEncode(left));
      }
    }
    return totals;
  }

  String? _identity(String name) {
    final path = area.resolve(name);
    if (path == null) return null;
    try {
      final stat = FileStat.statSync(path);
      return '${stat.changed.microsecondsSinceEpoch}:${stat.size}:${stat.modified.microsecondsSinceEpoch}';
    } on FileSystemException {
      return null;
    }
  }

  /// The once-per-profile purge (spec #62 One-Time Purge), resumable: its
  /// progress and totals are in [purgeKey], committed with each chunk, so a
  /// crash finishes on the next open and a finished purge is never run
  /// again. Steps: (1) the Cleanup Rule on every terminal row; (2) Recovery
  /// copies of live rows (preserved, check, Keep both and remote copies,
  /// orphan and uncertain staging records); (3) every engine-made file in the
  /// private area that no record mentions; (4) conflicts already recorded,
  /// resolved by the rules a pass now applies. Existing device-Trash entries
  /// stay until they expire. Returns null when it had already finished.
  CleanupTotals? purgeOnce() {
    final raw = engine.manifest.setting(purgeKey);
    Map<String, Object?> state;
    try {
      state = raw == null
          ? {'step': 1}
          : Map<String, Object?>.from(jsonDecode(raw) as Map);
    } catch (_) {
      state = {'step': 1};
    }
    if (state['step'] == 'done') return null;
    // A profile with nothing in it (a new one) has nothing to purge.
    final fresh =
        raw == null &&
        engine.manifest.entries.isEmpty &&
        engine.manifest.operations.isEmpty;
    final totals = CleanupTotals.fromJson(state['totals']);
    Map<String, String> progress(Object step) => {
      purgeKey: jsonEncode({'step': step, 'totals': totals.toJson()}),
    };
    // Names an interrupted chunk committed but did not yet unlink.
    totals.add(drainPending());
    var step = state['step'] is int ? state['step'] as int : 1;
    if (step == 1) {
      // A deleted folder an earlier version kept here for its excluded or
      // unremovable files: left alone and never uploaded again until
      // something that syncs appears in it (then it is an ordinary folder).
      for (final entry in engine.manifest.entries.values) {
        if (entry.kind == ItemKind.directory &&
            entry.status.startsWith('deleted') &&
            !isTopFolder(entry.path) &&
            !engine.ignored.contains(entry.path)) {
          try {
            if (engine.tree.statItem(entry.path) != null) {
              engine.ignored.add(entry.path, folder: true);
            }
          } on Object {
            // Unreadable now: the row waits for a pass.
          }
        }
      }
      while (true) {
        final chunk = clearTerminal(
          limit: chunkRows,
          also: (e) =>
              // Rows earlier versions left in a deletion's other spellings.
              e.status.startsWith('deleted') ||
              e.kind == ItemKind.unsupported ||
              e.status == 'unsupported',
        );
        totals.add(chunk);
        if (chunk.entries == 0) break;
        engine.manifest.setSetting(purgeKey, progress(1)[purgeKey]!);
        _chunkDone('terminal', totals);
      }
      step = 2;
      engine.manifest.setSetting(purgeKey, progress(step)[purgeKey]!);
    }
    if (step == 2) {
      totals.add(_purgeRecoveryCopies());
      step = 3;
      engine.manifest.setSetting(purgeKey, progress(step)[purgeKey]!);
      _chunkDone('recovery', totals);
    }
    if (step == 3) {
      totals.add(_sweepOrphans());
      step = 4;
      engine.manifest.setSetting(purgeKey, progress(step)[purgeKey]!);
      _chunkDone('orphans', totals);
    }
    if (step == 4) {
      totals.entries += _resolveRecordedConflicts();
      engine.manifest.setSetting(purgeKey, progress('done')[purgeKey]!);
    }
    if (!fresh) {
      stderr.writeln('anj-cloud: sync-first cleanup finished: $totals removed.');
    }
    return totals;
  }

  /// Staging roles that are never a live row's working state: Recovery
  /// copies (preserved, eviction quarantine, Keep both's snapshots) and the
  /// check copy made before a replacement.
  static const _recoveryRoles = {
    'preserved',
    'eviction-quarantine',
    'conflict-local',
    'conflict-edited-copy',
    'check',
    'discard',
  };

  /// Step 2: Recovery copies of live rows go, with their records: retained
  /// operations, preserved copies, check copies, Keep both's snapshots, a
  /// remote copy no conflict needs any more, and staging records that are
  /// orphaned (no row) or uncertain (never completed, or their file is
  /// gone or replaced) and that no pending work holds.
  CleanupTotals _purgeRecoveryCopies() {
    final entries = engine.manifest.entries;
    final operations = engine.manifest.operations;
    // Staging names pending work holds; never purged here.
    final busy = referencedNames(
      operations: operations.values.where(
        (Operation o) => !const {'artifact', 'retained'}.contains(o.kind),
      ),
      entries: const [],
    );
    final doomed = <String>{};
    final dropped = <String>[];
    for (final op in operations.values.toList()) {
      final owner = op.kind == 'artifact'
          ? (op.data['entryPath'] ?? op.path) as String
          : op.path;
      final names = namesOf(op);
      if (names.any((n) => busy.contains(p.basename(n)))) continue;
      // A row with pending work (an upload, an eviction, an editor session)
      // keeps every record its recovery after a crash may need.
      if (_pendingWork(owner) || _pendingWork(op.path)) continue;
      final entry = entries[owner];
      var drop = false;
      if (op.kind == 'retained') {
        drop = true;
      } else if (op.kind == 'artifact') {
        final role = op.data['role'];
        drop =
            entry == null ||
            _recoveryRoles.contains(role) ||
            // A conflict's cloud copy: the conflict is resolved afresh by
            // the next pass (step 4).
            role == 'conflict' ||
            // An upload snapshot no upload holds any more.
            ((role == 'upload' || role == 'upload-recovery') &&
                entry.etag != null) ||
            op.phase != 'complete' ||
            !_presentAsRecorded(op);
      }
      if (!drop) continue;
      doomed.addAll(names);
      dropped.add(op.id);
    }
    for (final entry in entries.values) {
      doomed.addAll(entry.preservedCopies.map(area.recorded));
      if (entry.preservedCopies.isNotEmpty) entry.preservedCopies = [];
      final copy = entry.remoteCopy;
      // Keep both's leftover, or a conflict's copy: the conflicts it served
      // are resolved by the next pass from fresh copies (step 4).
      if (copy != null) {
        doomed.add(area.recorded(copy));
        entry.remoteCopy = null;
      }
    }
    for (final id in dropped) {
      operations.remove(id);
    }
    final keep = referencedNames();
    final names = doomed
        .where((n) => !keep.contains(p.basename(n)))
        .toSet();
    final totals = CleanupTotals()..operations = dropped.length;
    engine.manifest.save(
      settings: {
        if (names.isNotEmpty)
          pendingKey: jsonEncode({...pending, ...names}.toList()..sort()),
      },
    );
    totals.add(drainPending());
    return totals;
  }

  bool _pendingWork(String path) => engine.manifest
      .operationsAt(path)
      .any((Operation o) => !_passiveKinds.contains(o.kind));

  /// Whether staging record [op]'s file is there and is the file it records.
  bool _presentAsRecorded(Operation op) {
    final name = op.data['name'];
    if (name is! String || op.data['identity'] == null) return false;
    try {
      return engine.artifacts.native.info(engine.tree.stageFd, name).identity ==
          op.data['identity'];
    } on FileSystemException {
      return false;
    }
  }

  /// Step 3: every engine-made file in the private area that no record
  /// mentions (orphaned downloads, snapshots, copies, interrupted installs).
  /// The shared-staging half of the orphan sweep could not run (Android's
  /// shared storage was unreachable): owed to the first pass that reaches it.
  static const sharedSweepKey = 'cleanupSharedSweepOwedV1';

  /// Runs the owed shared-staging sweep once shared staging is reachable.
  CleanupTotals sweepSharedIfOwed() {
    if (engine.manifest.setting(sharedSweepKey) == null) return CleanupTotals();
    return _sweepOrphans(sharedOnly: true);
  }

  CleanupTotals _sweepOrphans({bool sharedOnly = false}) {
    final keep = referencedNames();
    final names = <String>{};
    var sharedRead = false;
    void listIn(String? directory, {bool tagged = false}) {
      if (directory == null) return;
      try {
        for (final item in Directory(directory).listSync(followLinks: false)) {
          final name = p.basename(item.path);
          if (!engineStagingName.hasMatch(name) || keep.contains(name)) {
            continue;
          }
          // Shared staging holds only phone folders' tagged names.
          if (tagged != name.startsWith(sharedStagingTag)) continue;
          names.add(p.join(engine.tree.staging.path, name));
        }
        if (tagged) sharedRead = true;
      } on FileSystemException {
        // Unreadable now: swept by the next purge step run, if any.
      }
    }

    final tree = engine.tree;
    if (!sharedOnly) listIn(tree.native.stagePath(tree.stageFd));
    final phone = tree.phoneFolders;
    if (phone != null && !phone.paused) {
      listIn(phone.sharedStagePath, tagged: true);
    }
    // The names are on the pending list before the debt is cleared (fix
    // round 2): a stop between the two writes leaves one or both, never
    // neither.
    if (names.isNotEmpty) {
      engine.manifest.setSetting(
        pendingKey,
        jsonEncode({...pending, ...names}.toList()..sort()),
      );
    }
    if (phone != null) {
      if (sharedRead) {
        engine.manifest.deleteSetting(sharedSweepKey);
      } else {
        engine.manifest.setSetting(sharedSweepKey, '1');
      }
    }
    if (names.isEmpty) return CleanupTotals();
    return drainPending();
  }

  /// Step 4: a conflict recorded by an earlier version is resolved by the
  /// rules a pass now applies (spec #62 Conflicts Resolve Themselves): the
  /// conflict is cleared and the row is read again by the next pass, which
  /// resolves it (deletion wins, Keep both done automatically, the cloud
  /// item keeps the name on a type clash, View only is restored). Returns
  /// how many rows changed.
  int _resolveRecordedConflicts() {
    var resolved = 0;
    for (final entry in engine.manifest.entries.values) {
      if (entry.conflict == null) continue;
      entry.conflict = null;
      entry.status = engine.operation(entry.path, 'delete') != null
          ? 'delete queued'
          : 'queued';
      entry.refreshRemote = entry.etag != null;
      engine.markDirty(entry.path);
      resolved++;
    }
    if (resolved > 0) engine.manifest.save();
    return resolved;
  }
}

/// Paths this device leaves alone until their content changes (spec #62):
/// a row the user dismissed (its local item and its cloud item, each as it
/// was), and a folder deleted in the cloud that stays here only because it
/// holds excluded files (`.DS_Store`, `Thumbs.db`): it is never shown and
/// never uploaded again until something that syncs appears in it.
class IgnoredPaths {
  IgnoredPaths(this.manifest);
  final Manifest manifest;
  static const key = 'ignoredPathsV1';

  Map<String, Map<String, Object?>> read() {
    try {
      final raw = jsonDecode(manifest.setting(key) ?? '{}') as Map;
      return {
        for (final item in raw.entries)
          item.key as String: Map<String, Object?>.from(item.value as Map),
      };
    } catch (_) {
      return {};
    }
  }

  bool get isEmpty => manifest.setting(key) == null;

  void _write(Map<String, Map<String, Object?>> value) {
    if (value.isEmpty) {
      manifest.deleteSetting(key);
    } else {
      manifest.setSetting(key, jsonEncode(value));
    }
  }

  /// Ignores [path]: a folder while nothing that syncs is inside it, or an
  /// item while its local ([local]) and cloud ([remote]) signatures stay
  /// as given (null: absent).
  void add(String path, {bool folder = false, String? local, String? remote}) {
    _write({
      ...read(),
      path: {'folder': folder, 'local': local, 'remote': remote},
    });
  }

  bool contains(String path) => !isEmpty && read().containsKey(path);

  /// Removes ignored paths from the local view [local] ([raw]: everything
  /// listed, excluded names included); a path whose content changed is no
  /// longer ignored.
  void filterLocal(
    Map<String, LocalItem> local,
    Map<String, LocalItem> raw,
    String Function(LocalItem item) signature,
  ) {
    if (isEmpty) return;
    final all = read();
    var changed = false;
    for (final MapEntry(key: path, value: record) in all.entries.toList()) {
      if (record['folder'] == true) {
        final here = raw[path];
        if (here == null ||
            here.kind != ItemKind.directory ||
            local.keys.any((other) => p.posix.isWithin(path, other))) {
          all.remove(path);
          changed = true;
        } else {
          local.remove(path);
        }
        continue;
      }
      final here = local[path];
      if ((here == null ? null : signature(here)) != record['local']) {
        all.remove(path);
        changed = true;
      } else {
        local.remove(path);
      }
    }
    if (changed) _write(all);
  }

  /// The same for the cloud listing [remote].
  void filterRemote(
    Map<String, RemoteItem> remote,
    String Function(RemoteItem item) signature,
  ) {
    if (isEmpty) return;
    final all = read();
    var changed = false;
    for (final MapEntry(key: path, value: record) in all.entries.toList()) {
      if (record['folder'] == true) {
        // Deleted in the cloud: a folder of that name there again ends it.
        if (remote.containsKey(path)) {
          all.remove(path);
          changed = true;
        }
        continue;
      }
      final there = remote[path];
      if ((there == null ? null : signature(there)) != record['remote']) {
        all.remove(path);
        changed = true;
      } else {
        remote.remove(path);
      }
    }
    if (changed) _write(all);
  }
}
