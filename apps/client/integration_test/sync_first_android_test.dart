// Spec #62 row 7 on the host emulator: deleted means gone with the Android
// boundary (app-sandbox libanj_rootfs, the phone folders mapped into shared
// storage, installs that rename). Run by tool/android/emu_sync_first.sh,
// which installs the QA build, grants All files access, reaches the review
// stack with adb reverse, puts the paired devices' config in the app's files
// and starts the app twice:
//
//   first start   row 1 against the review stack (device A maps the phone
//                 folders; device B is a second engine in app storage), then
//                 row 2: a profile seeded with phone-folder staging names, and
//                 the candidate opening it; the process kills itself
//                 (SIGKILL) after the purge's first committed chunk.
//   second start  row 2 again: the purge finishes, the end state is checked,
//                 and a second open changes nothing.
//
// Lines `F29 <claim> <detail>` and `F29-RESULT <json>` go to logcat.
import 'dart:convert';
import 'dart:io';

import 'package:anj_cloud/core/gateway/certificate_renewal.dart';
import 'package:anj_cloud/core/gateway/dav_api.dart';
import 'package:anj_cloud/core/local/root_tree.dart';
import 'package:anj_cloud/core/ports/phone_folders.dart';
import 'package:anj_cloud/core/state/manifest.dart';
import 'package:anj_cloud/core/sync/sync_activity.dart';
import 'package:anj_cloud/core/sync/sync_cleanup.dart';
import 'package:anj_cloud/core/sync/sync_engine.dart';
import 'package:anj_cloud/core/sync/sync_schedule.dart';
import 'package:anj_cloud/platform/android/android_root_fs.dart';
import 'package:crypto/crypto.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';
import 'package:path/path.dart' as p;

import '../tool/sync_first_seed.dart' as seeded;

const pkg = 'cloud.anj.anj_cloud.qa';
const base = '/storage/emulated/0';
const layout = PhoneFolderLayout(
  base: base,
  staging: '$base/Android/media/$pkg/anj-staging',
  paused: false,
);

/// The app's files directory, canonical (the boundary refuses a root path
/// through the /data/user/0 symlink).
final files = Directory('/data/data/$pkg/files/f29');

void log(String line) {
  // ignore: avoid_print
  print('F29 $line');
}

String sha(List<int> bytes) => sha256.convert(bytes).toString();

/// Every file in the three phone folders, by hash (Movies is Videos).
Map<String, String> phoneFolderContent({Set<String> except = const {}}) {
  final result = <String, String>{};
  for (final top in ['Music', 'Movies', 'Documents']) {
    final folder = Directory('$base/$top');
    if (!folder.existsSync()) continue;
    for (final item in folder.listSync(recursive: true, followLinks: false)) {
      if (item is! File) continue;
      final relative = p.relative(item.path, from: base);
      if (except.any((prefix) => relative.startsWith(prefix))) continue;
      result[relative] = sha(item.readAsBytesSync());
    }
  }
  return result;
}

void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();
  PhoneFolderLayout.active = layout;
  final marker = File('${files.path}/phase');
  final phase = marker.existsSync() ? marker.readAsStringSync() : 'first';
  final seedWork = Directory('${files.path}/seeded');
  final config = File('${files.path}/config.json').existsSync()
      ? jsonDecode(File('${files.path}/config.json').readAsStringSync())
            as Map<String, dynamic>
      : const <String, dynamic>{};
  final nonce = config['nonce'] as String? ?? 'local';
  log('phase $phase');

  if (phase == 'first') {
    test('row 1: a deleted folder and a file moved out of the root are gone '
        'in one pass, phone folders untouched', () async {
      final folder = config['folder'] as String;
      // The user's own files in the phone folders, which nothing may touch.
      for (final top in ['Music', 'Movies', 'Documents']) {
        File('$base/$top/anj-f29-keep-$nonce/own file.bin')
          ..parent.createSync(recursive: true)
          ..writeAsStringSync('the user\'s own bytes in $top\n' * 40);
      }
      SecurityContext context(String name) {
        final keys = config[name] as Map<String, dynamic>;
        return SecurityContext(withTrustedRoots: false)
          ..setTrustedCertificatesBytes(utf8.encode(config['ca'] as String))
          ..useCertificateChainBytes(utf8.encode(keys['certificate'] as String))
          ..usePrivateKeyBytes(utf8.encode(keys['key'] as String));
      }

      SyncEngine engine(String name, {required bool phone}) {
        final dav = DavCloud(
          Uri.parse(config['origin'] as String),
          context(name),
          folderDeletionQualified: true,
        );
        final work = Directory('${files.path}/$name')
          ..createSync(recursive: true);
        final tree = RootTree.setup(
          work.path,
          'f29-$name',
          phone ? AndroidPhoneRootFs(layout) : AndroidRootFs(),
          profileDir: (Directory('${work.path}/profile')..createSync()).path,
        );
        final store = Manifest(Directory('${work.path}/profile'))
          ..setSetting('retention', 'local');
        return SyncEngine(
          store,
          tree,
          ActivityCloud(PausableCloud(RenewableCloud(dav)), SyncActivity()),
        )..deviceName = 'emulator $name';
      }

      SyncEngine.debugTopDeleteSettleAll = Duration.zero;
      final a = engine('a', phone: true);
      final b = engine('b', phone: false);
      try {
        await a.tick();
        await b.tick();
        await a.tick();
        // Everything in the phone folders once the first sync settled; the
        // run below must leave it all as it is.
        final before = phoneFolderContent(except: {'Documents/$folder'});
        log('row1 phone folders hold ${before.length} files before the run');
        String onA(String path) => seeded.onDisk(a.tree, path);
        final tree = '$folder/Tree';
        const count = 200;
        for (var i = 0; i < count; i++) {
          File(onA('$tree/sub ${i % 10}/file $i.txt'))
            ..parent.createSync(recursive: true)
            ..writeAsStringSync('row 7 file $i\n' * 4);
        }
        final moved = '$folder/moved out.txt';
        File(onA(moved)).writeAsStringSync('moved out bytes\n' * 64);
        final movedHash = sha(File(onA(moved)).readAsBytesSync());
        for (var i = 0; i < 4; i++) {
          await a.tick();
        }
        for (var i = 0; i < 2; i++) {
          await b.tick();
        }
        final onB = Directory(seeded.onDisk(b.tree, tree))
            .listSync(recursive: true)
            .whereType<File>()
            .length;
        log('row1 device B has $onB of $count');
        expect(onB, count);
        // Device B deletes the folder; this device's user moves a synced file
        // out of the root into Download (the same shared volume).
        b.applyBulk('delete', [
          {
            'path': tree,
            'kind': 'directory',
            'selectionVersion': b.selectionVersion(b.manifest.entries[tree]!),
          },
        ]);
        await b.tick();
        final outside = File('$base/Download/anj-f29-moved-$nonce.txt');
        File(onA(moved)).renameSync(outside.path);
        await a.tick();
        bool trace(String path) =>
            a.manifest.entries.keys.any(
              (k) => k == path || p.isWithin(path, k),
            ) ||
            a.manifest.operations.values.any(
              (o) =>
                  o.kind != 'trash' &&
                  (o.path == path ||
                      p.isWithin(path, o.path) ||
                      o.data['entryPath'] == path),
            );
        final staged = seeded.stagingNames(a.tree);
        log(
          'row1 rows=${trace(tree)}/${trace(moved)} staging=${staged.length} '
          'pending=${a.cleanup.pending.length}',
        );
        expect(trace(tree), isFalse);
        expect(trace(moved), isFalse);
        expect(Directory(onA(tree)).existsSync(), isFalse);
        // Every engine-made name left in private staging belongs to a
        // remaining record (other, live files): none of these items' names
        // is left, and nothing is orphaned.
        final referenced = a.cleanup.referencedNames();
        final orphans = [
          for (final name in staged)
            if (engineStagingName.hasMatch(name) && !referenced.contains(name))
              name,
        ];
        log('row1 orphans=${orphans.length}');
        expect(orphans, isEmpty, reason: 'no private staging name remains');
        expect(sha(outside.readAsBytesSync()), movedHash);
        outside.deleteSync();
        final after = phoneFolderContent(except: {'Documents/$folder'});
        log('row1 phone folders before=${before.length} after=${after.length}');
        expect(after, before);
        // The server Trash restores the folder.
        final trash = await a.trashApi!.listTrash();
        final item = trash!.items.firstWhere((i) => i.path == tree);
        await a.trashRestore(serverId: item.id);
        await a.tick();
        await a.tick();
        final back = Directory(onA(tree))
            .listSync(recursive: true)
            .whereType<File>()
            .length;
        log('row1 restored $back of $count');
        expect(back, count);
        log('row1 PASS');
      } finally {
        a.close();
        b.close();
        SyncEngine.debugTopDeleteSettleAll = null;
      }
    }, timeout: const Timeout(Duration(minutes: 20)));

    test('row 2: a profile seeded with phone-folder staging names; the '
        'candidate is killed mid-purge', () {
      final result = seeded.seed(
        seedWork,
        phone: true,
        native: AndroidPhoneRootFs(layout),
        tag: nonce,
      );
      log(
        'row2 seeded terminal=${result['terminalRows']} '
        'downloads=${result['downloadArtifacts']} '
        'staging=${result['stagingFiles']} '
        'live=${(result['live'] as Map).length}',
      );
      marker.writeAsStringSync('killed');
      SyncCleanup.debugAfterChunk = (step, sofar) {
        log('row2 chunk $step ${sofar.entries}: SIGKILL');
        Process.killPid(pid, ProcessSignal.sigkill);
        sleep(const Duration(seconds: 30));
      };
      seeded.open(seedWork, native: AndroidPhoneRootFs(layout));
      fail('the purge finished before it could be killed');
    }, timeout: const Timeout(Duration(minutes: 10)));
  } else {
    test('row 2: reopened after the kill, the purge finishes; a second open '
        'changes nothing', () async {
      final interrupted = Manifest(Directory('${seedWork.path}/profile'));
      final mid = interrupted.setting(SyncCleanup.purgeKey);
      interrupted.close();
      log('row2 state after the kill: $mid');
      expect(mid, isNotNull);
      expect(jsonDecode(mid!)['step'], isNot('done'));
      final verdict = await seeded.verify(
        seedWork,
        native: () => AndroidPhoneRootFs(layout),
      );
      // ignore: avoid_print
      print('F29-RESULT ${jsonEncode(verdict)}');
      expect(verdict['failed'], isNull, reason: jsonEncode(verdict));
      marker.writeAsStringSync('done');
    }, timeout: const Timeout(Duration(minutes: 10)));
  }
}
