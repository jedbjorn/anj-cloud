import 'dart:convert';
import 'dart:io';

import 'package:path/path.dart' as p;

/// Exports only the runner's fixed lifecycle schema from its bounded ring.
/// A retained session without a recorded end has an unknown outcome.
class WindowsLifecycleExport {
  WindowsLifecycleExport(this.profile);

  final Directory profile;

  static const _days = 7;
  static const _segmentBytes = 64 * 1024;
  static final _session = RegExp(r'^[0-9a-f]{32}$');
  static const _events = {
    'start',
    'window_shown',
    'window_close',
    'window_destroyed',
    'hide_close',
    'show_tray_lost',
    'tray_open',
    'second_launch',
    'tray_add_ok',
    'tray_add_failed',
    'tray_modify_failed',
    'tray_retry',
    'explorer_recreated',
    'session_query',
    'session_confirmed',
    'session_cancelled',
    'session_quit_returned',
    'session_incomplete',
    'clean_end',
    'end_incomplete',
    'close_prompt',
    'close_cancelled',
    'close_no_handler',
    'close_prompt_failed',
    'close_consented',
    'quit_close',
    'quit_menu',
    'quit_tray',
    'quit_signal',
    'quit_session',
    'quit_update',
    'checkpoint_clean',
    'checkpoint_incomplete',
    'update_accepted',
    'update_cancelled',
    'update_handoff',
    'update_handoff_failed',
  };

  Future<void> save(String path) async {
    final now = DateTime.now().toUtc();
    final lower = now
        .subtract(const Duration(days: _days))
        .millisecondsSinceEpoch;
    final upper = now.millisecondsSinceEpoch;
    final sessions = <String, List<Map<String, Object>>>{};
    for (var slot = 0; slot < _days; slot++) {
      for (final suffix in ['.previous.jsonl', '.jsonl']) {
        final file = File(
          p.join(profile.path, 'windows-lifecycle', '$slot$suffix'),
        );
        final records = await _read(file);
        for (final line in const LineSplitter().convert(records)) {
          final event = _parse(line, lower, upper);
          if (event == null) continue;
          final session = event['session']! as String;
          sessions.putIfAbsent(session, () => []).add(event);
        }
      }
    }
    for (final events in sessions.values) {
      events.sort(
        (left, right) =>
            (left['sequence']! as int).compareTo(right['sequence']! as int),
      );
    }
    final ordered = sessions.entries.toList()
      ..sort(
        (left, right) => (left.value.first['wall_ms']! as int).compareTo(
          right.value.first['wall_ms']! as int,
        ),
      );
    await File(path).writeAsString(
      const JsonEncoder.withIndent('  ').convert({
        'schema': 1,
        'sessions': [
          for (final session in ordered)
            {
              'session': session.key,
              'outcome': switch (session.value.last['event']) {
                'clean_end' => 'clean',
                'end_incomplete' => 'incomplete_checkpoint',
                _ => 'unknown',
              },
              'events': session.value,
            },
        ],
      }),
    );
  }

  static Future<String> _read(File file) async {
    try {
      final reader = await file.open();
      try {
        return utf8.decode(
          await reader.read(_segmentBytes),
          allowMalformed: true,
        );
      } finally {
        await reader.close();
      }
    } on FileSystemException {
      // A file can be absent, rotated during export, or locally unreadable.
      return '';
    }
  }

  static Map<String, Object>? _parse(String line, int lower, int upper) {
    if (line.length > 384) return null;
    final Object? decoded;
    try {
      decoded = jsonDecode(line);
    } on FormatException {
      return null;
    }
    if (decoded is! Map<String, dynamic>) return null;
    if (decoded
        case {
          'event': final String event,
          'build': final int build,
          'session': final String session,
          'pid': final int pid,
          'wall_ms': final int wall,
          'elapsed_ms': final int elapsed,
          'sequence': final int sequence,
          'visible': final bool visible,
          'detail': final int detail,
        }
        when _events.contains(event) &&
            build > 0 &&
            build <= 2100000000 &&
            _session.hasMatch(session) &&
            pid > 0 &&
            pid <= 0xffffffff &&
            wall >= lower &&
            wall <= upper &&
            elapsed >= 0 &&
            sequence > 0 &&
            detail >= 0 &&
            detail <= 0xffffffff) {
      return {
        'event': event,
        'build': build,
        'session': session,
        'pid': pid,
        'wall_ms': wall,
        'elapsed_ms': elapsed,
        'sequence': sequence,
        'visible': visible,
        'detail': detail,
      };
    }
    return null;
  }
}
