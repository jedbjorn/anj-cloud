import 'dart:convert';
import 'dart:io';

import 'package:path/path.dart' as p;

import '../local/root_tree.dart';

/// Local aggregate diagnostics for one process. The UI and worker write
/// separate files so neither waits for the other to report an event.
class DesktopTiming {
  DesktopTiming(
    Directory profile, {
    String? session,
    required this.build,
    required this.source,
    this.elapsedBeforeStart = Duration.zero,
    DateTime Function()? clock,
  }) : session = session ?? uniqueId(),
       _dir = _directory(profile),
       _clock = clock ?? DateTime.now;

  final String session;
  final String build;
  final String source;
  final Directory _dir;
  final Duration elapsedBeforeStart;
  final DateTime Function() _clock;
  final Stopwatch _watch = Stopwatch()..start();
  DateTime? _lastPrune;

  Duration get elapsed => elapsedBeforeStart + _watch.elapsed;

  static const _retention = Duration(days: 7);
  static const _limitBytes = 256 * 1024;
  static const _limitFiles = 24;
  static final _filename = RegExp(r'^\d{8}-[a-f0-9]{32}-(ui|worker)\.jsonl$');

  static Directory _directory(Directory profile) =>
      Directory(p.join(profile.path, 'sync-timing'));

  /// Use the installed bundle receipt, including for portable desktop builds.
  static String installedBuild() {
    try {
      final bin = File(Platform.resolvedExecutable).parent;
      final directory = Platform.isMacOS
          ? p.join(bin.parent.path, 'Resources')
          : bin.path;
      final receipt = File(p.join(directory, 'bundle-receipt.json'));
      if (receipt.lengthSync() <= 1024 * 1024) {
        final data = jsonDecode(receipt.readAsStringSync()) as Map;
        final code = data['version_code'];
        if (code is int && code > 0) return '$code';
        final commit = data['source_head'];
        if (commit is String && RegExp(r'^[a-f0-9]{40}$').hasMatch(commit)) {
          return commit;
        }
      }
    } on Object {
      // A development run or an incomplete receipt has no installed version.
    }
    return 'development';
  }

  /// Callers supply fixed event names and aggregate values only.
  void record(String event, [Map<String, Object> values = const {}]) {
    try {
      _dir.createSync(recursive: true);
      final now = _clock().toUtc();
      final day = now.toIso8601String().substring(0, 10).replaceAll('-', '');
      final file = File(p.join(_dir.path, '$day-$session-$source.jsonl'));
      final line = jsonEncode({
        'wall': now.toIso8601String(),
        'elapsedMicros': elapsed.inMicroseconds,
        'build': build,
        'pid': pid,
        'platform': Platform.operatingSystem,
        'session': session,
        'source': source,
        'event': event,
        ...values,
      });
      var mode = FileMode.append;
      final type = FileSystemEntity.typeSync(file.path, followLinks: false);
      if (type != FileSystemEntityType.notFound) {
        if (type != FileSystemEntityType.file) return;
        if (file.lengthSync() + line.length + 1 > _limitBytes) {
          mode = FileMode.write;
        }
      }
      file.writeAsStringSync('$line\n', mode: mode);
      final last = _lastPrune;
      if (last == null ||
          now.difference(last).abs() >= const Duration(minutes: 30)) {
        _prune(_dir, now);
        _lastPrune = now;
      }
    } on Object {
      // The app still starts and synchronizes when diagnostics cannot write.
    }
  }

  static List<File> _prune(Directory directory, DateTime now) {
    final files = <({File file, DateTime modified})>[];
    if (!directory.existsSync()) return [];
    for (final entity in directory.listSync(followLinks: false)) {
      if (entity is! File || !_filename.hasMatch(p.basename(entity.path))) {
        continue;
      }
      try {
        final modified = entity.lastModifiedSync();
        if (now.difference(modified) >= _retention) {
          entity.deleteSync();
        } else {
          files.add((file: entity, modified: modified));
        }
      } on FileSystemException {
        // Another writer may be pruning.
      }
    }
    files.sort((a, b) => b.modified.compareTo(a.modified));
    final kept = <File>[];
    for (final entry in files) {
      if (kept.length < _limitFiles) {
        kept.add(entry.file);
      } else {
        try {
          entry.file.deleteSync();
        } on FileSystemException {
          // Other files are still available to export.
        }
      }
    }
    return kept;
  }

  /// Return records only when the user requests export from the desktop menu.
  static Future<String> export(Directory profile) async {
    final now = DateTime.now().toUtc();
    final data = StringBuffer();
    for (final file in _prune(_directory(profile), now).reversed) {
      try {
        if (await file.length() > _limitBytes) continue;
        final lines = await file.readAsLines();
        for (final line in lines) {
          try {
            final record = jsonDecode(line) as Map;
            final wall = DateTime.parse(record['wall'] as String);
            if (now.difference(wall) < _retention) data.writeln(line);
          } on FormatException {
            // A process may have stopped halfway through writing a line.
          } on TypeError {
            // Only complete records have a wall timestamp.
          }
        }
      } on FileSystemException {
        // A session ending or pruning does not invalidate other sessions.
      }
    }
    return data.toString();
  }
}
