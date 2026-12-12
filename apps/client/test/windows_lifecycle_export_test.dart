import 'dart:convert';
import 'dart:io';

import 'package:anj_cloud/platform/windows/windows_lifecycle_export.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  test('valid retained records preserve order and unknown endings', () async {
    final profile = Directory.systemTemp.createTempSync('anj-win-trace-');
    addTearDown(() => profile.deleteSync(recursive: true));
    final ring = Directory('${profile.path}/windows-lifecycle')..createSync();
    final wall = DateTime.now().toUtc().millisecondsSinceEpoch;
    final previous = 'a' * 32;
    final current = 'b' * 32;
    Map<String, Object> event(String name, String session, int sequence) => {
      'event': name,
      'build': 27,
      'session': session,
      'pid': 42,
      'wall_ms': wall - 1000 + sequence,
      'elapsed_ms': sequence,
      'sequence': sequence,
      'visible': true,
      'detail': 0,
    };
    File('${ring.path}/0.previous.jsonl').writeAsStringSync(
      [
        event('window_destroyed', previous, 3),
        {...event('start', previous, 1), 'account': 'TEST-PRIVATE-VALUE'},
        event('start', current, 6),
      ].map(jsonEncode).join('\n'),
    );
    File('${ring.path}/0.jsonl').writeAsStringSync(
      [
        event('clean_end', previous, 4),
        {
          ...event('start', current, 7),
          'wall_ms': wall - const Duration(days: 8).inMilliseconds,
        },
        {...event('start', current, 8), 'build': 'TEST-PRIVATE-VALUE'},
        event('TEST-PRIVATE-VALUE', current, 9),
      ].map(jsonEncode).join('\n'),
    );
    final destination = File('${profile.path}/export.json');
    await WindowsLifecycleExport(profile).save(destination.path);
    final exported = destination.readAsStringSync();
    expect(exported, isNot(contains('TEST-PRIVATE-VALUE')));
    final sessions = (jsonDecode(exported) as Map)['sessions'] as List;
    expect(sessions.map((s) => (s as Map)['outcome']), ['clean', 'unknown']);
    expect((sessions.first['events'] as List).map((e) => (e as Map)['event']), [
      'start',
      'window_destroyed',
      'clean_end',
    ]);
    expect(sessions.last['events'], hasLength(1));
  });
}
