// Uploads up to 250 MB (spec #61): a real Linux sync engine with a disposable
// profile and root against a review gateway. Run by
// deploy/large_upload_fixture.py, which pairs the devices, prepares the
// source files and removes them from the server afterwards.
//
//   dart run tool/large_upload_fixture.dart CONFIG.json
//
// CONFIG: {mode, origin, ca, certificate, key, work (absent), path, source?,
// sha256?, limit?, signal?, timeout_s?}. Modes:
//   upload    copy `source` into the root at `path`; passes until it has a
//             version; the server's bytes hash to `sha256`.
//   download  a second profile: passes until `path` is on this device with
//             `sha256`, kept on the device and shown as synced.
//   toolarge  copy `source` (over the limit) to `path`: the row says it is too
//             large for the server's `limit`, nothing is staged or sent.
//   held      copy `source` to `path` against a lower limit: the row is held
//             as too large; once the file `signal` exists (the operator raised
//             the limit) the next passes upload it with no user action.
// Prints one JSON line last and exits non-zero on the first failed claim.
import 'dart:convert';
import 'dart:io';

import 'package:anj_cloud/core/gateway/dav_api.dart';
import 'package:anj_cloud/core/local/root_tree.dart';
import 'package:anj_cloud/core/state/manifest.dart';
import 'package:anj_cloud/core/state/model.dart';
import 'package:anj_cloud/core/sync/entry_projection.dart';
import 'package:anj_cloud/core/sync/sync_engine.dart';
import 'package:anj_cloud/platform/native/native_root_fs.dart';
import 'package:crypto/crypto.dart';

Future<void> main(List<String> args) async {
  final config =
      jsonDecode(File(args.single).readAsStringSync()) as Map<String, dynamic>;
  final mode = config['mode'] as String;
  final path = config['path'] as String;
  final work = Directory(config['work'] as String);
  if (work.existsSync()) throw StateError('Fixture work path must be absent.');
  work.createSync(recursive: true);
  final deadline = Duration(seconds: (config['timeout_s'] as int?) ?? 900);
  final context = SecurityContext(withTrustedRoots: false)
    ..setTrustedCertificates(config['ca'] as String)
    ..useCertificateChain(config['certificate'] as String)
    ..usePrivateKey(config['key'] as String);
  final cloud = DavCloud(Uri.parse(config['origin'] as String), context);
  final clock = Stopwatch()..start();

  final claims = <String, Object?>{};
  late SyncEngine engine;
  void finish(Map<String, Object?> result, int code) {
    stdout.writeln(jsonEncode(result));
    engine.close();
    exit(code);
  }

  void claim(String name, bool passed, [Object? detail]) {
    claims[name] = detail ?? passed;
    if (!passed) finish({'failed': name, 'claims': claims}, 1);
  }

  final tree = RootTree.setup(
    (Directory('${work.path}/files')..createSync()).path,
    'large-upload-$mode',
    NativeRootFs(),
  );
  final store = Manifest(Directory('${work.path}/profile'));
  engine = SyncEngine(store, tree, cloud);
  File local(String relative) => File('${tree.root.path}/$relative');
  Future<String> fileHash(File file) async =>
      (await sha256.bind(file.openRead()).first).toString();
  Future<String> serverHash() async {
    final copy = File('${work.path}/server-copy');
    try {
      await cloud.download(path, copy, etag: store.entries[path]!.etag!);
      return await fileHash(copy);
    } finally {
      if (copy.existsSync()) copy.deleteSync();
    }
  }

  Future<Map<String, Object?>> row() async =>
      projectEntry(engine, store.entries[path]!);
  Future<void> passes(bool Function() done, String what) async {
    final started = clock.elapsed;
    while (!done() && clock.elapsed - started < deadline) {
      await engine.tick();
      if (!done()) await Future<void>.delayed(const Duration(seconds: 1));
    }
    claim(what, done(), {
      'done': done(),
      'seconds': (clock.elapsed - started).inMilliseconds / 1000,
    });
  }

  Future<void> place() async {
    final target = local(path)..parent.createSync(recursive: true);
    await File(config['source'] as String).copy(target.path);
  }

  bool uploaded() =>
      store.entries[path]?.etag != null &&
      store.entries[path]!.status == 'current local';

  switch (mode) {
    case 'upload':
      await place();
      await passes(uploaded, 'the file uploads');
      final status = (await row())['status'];
      // 'current local' is the synced row (Library badge "Synced").
      claim('the row shows it synced', status == 'current local', {
        'status': status,
      });
      claim(
        'the cloud holds identical bytes',
        await serverHash() == config['sha256'],
        config['sha256'],
      );
    case 'download':
      await engine.tick();
      final folder = path.contains('/')
          ? path.substring(0, path.lastIndexOf('/'))
          : null;
      if (folder != null && store.entries[folder] != null) {
        engine.setRetention(folder, Retention.local);
      }
      await passes(
        () =>
            local(path).existsSync() &&
            store.entries[path]?.status == 'current local',
        'the file downloads',
      );
      claim(
        'identical hash on this device',
        await fileHash(local(path)) == config['sha256'],
        config['sha256'],
      );
      final status = (await row())['status'];
      // 'current local' is the synced row (Library badge "Synced").
      claim('the row shows it synced', status == 'current local', {
        'status': status,
      });
    case 'toolarge':
      await place();
      final expected = tooLargeMessage(config['limit'] as int);
      await passes(
        () => store.entries[path]?.status == expected,
        'the row says too large for the server',
      );
      claim('row text', true, expected);
      claim(
        'never staged or sent',
        store.operations.values.every((op) => op.kind != 'upload') &&
            store.entries[path]?.etag == null,
      );
      final projected = await row();
      claim('the row shows the refusal', projected['status'] == expected, {
        'status': projected['status'],
      });
    case 'held':
      await place();
      final expected = tooLargeMessage(config['limit'] as int);
      await passes(
        () => store.entries[path]?.status == expected,
        'held as too large under the lower limit',
      );
      claim('held row text', true, expected);
      final signal = File(config['signal'] as String);
      // Keep syncing, as the client does, until the operator has raised it.
      stdout.writeln(jsonEncode({'ready': true}));
      // The signal holds the wall-clock milliseconds of the console's answer.
      final waiting = clock.elapsed;
      int? uploadedAt;
      while (!signal.existsSync() && clock.elapsed - waiting < deadline) {
        await engine.tick();
        if (uploaded()) uploadedAt ??= DateTime.now().millisecondsSinceEpoch;
        await Future<void>.delayed(const Duration(seconds: 1));
      }
      claim('the limit was raised', signal.existsSync());
      await passes(uploaded, 'the held file uploads with no user action');
      uploadedAt ??= DateTime.now().millisecondsSinceEpoch;
      final raisedAt = int.parse(signal.readAsStringSync().trim());
      claim('uploaded only after the raise', uploadedAt >= raisedAt, {
        'seconds after the raise': (uploadedAt - raisedAt) / 1000,
      });
      claim(
        'the cloud holds identical bytes',
        await serverHash() == config['sha256'],
        config['sha256'],
      );
      claim('the client learned the new limit', cloud.uploadLimit != null, {
        'uploadLimit': cloud.uploadLimit,
      });
    default:
      throw ArgumentError('Unknown mode $mode');
  }
  finish({'claims': claims}, 0);
}
