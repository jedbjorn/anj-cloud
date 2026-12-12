import 'dart:convert';
import 'dart:io';

import 'package:anj_cloud/core/sync/desktop_timing.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  test('desktop timing joins a process and expires older records', () async {
    final profile = Directory.systemTemp.createTempSync('anj-timing-');
    addTearDown(() => profile.deleteSync(recursive: true));
    final ui = DesktopTiming(profile, build: '12', source: 'ui');
    ui.record('firstScreen');
    final worker = DesktopTiming(
      profile,
      session: ui.session,
      build: ui.build,
      source: 'worker',
      elapsedBeforeStart: ui.elapsed,
    );
    worker.record('localVerification', {'bytes': 8192, 'micros': 20});

    final older = DesktopTiming(
      profile,
      build: '11',
      source: 'ui',
      clock: () => DateTime.now().subtract(const Duration(days: 8)),
    );
    older.record('firstScreen');
    final logDirectory = Directory('${profile.path}/sync-timing');
    final oldFile = logDirectory.listSync().whereType<File>().singleWhere(
      (file) => file.path.contains(older.session),
    );
    oldFile.setLastModifiedSync(
      DateTime.now().subtract(const Duration(days: 8)),
    );
    final report = await DesktopTiming.export(profile);
    final records = LineSplitter.split(report)
        .map((line) => jsonDecode(line) as Map)
        .toList();
    expect(records.map((record) => record['session']).toSet(), {ui.session});
    expect(records.map((record) => record['pid']).toSet(), {pid});
    expect(
      records.map((record) => record['event']),
      unorderedEquals(['firstScreen', 'localVerification']),
    );
    expect(report, isNot(contains(profile.path)));
    expect(oldFile.existsSync(), isFalse);
  });

  test('an unwritable timing destination still runs the recorder', () {
    final profile = Directory.systemTemp.createTempSync('anj-timing-');
    addTearDown(() => profile.deleteSync(recursive: true));
    File('${profile.path}/sync-timing').writeAsStringSync('unavailable');
    final timing = DesktopTiming(profile, build: '12', source: 'ui');
    expect(() => timing.record('firstScreen'), returnsNormally);
  });
}
