import 'dart:async';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';

import '../../core/ports/desktop_session.dart';
import 'windows_lifecycle_export.dart';

/// Windows [WindowControl] over the runner's `cloud.anj/window` channel
/// (windows/runner/desktop_integration.cpp): show (restored and brought
/// forward), hide (Close to the tray, #40), and exit. The same channel
/// carries the runner's two events: `activate` (a second launch, through the
/// activation pipe) and `endSession` (logoff or shutdown).
class WindowsWindow implements NativeLifecycleWindow {
  WindowsWindow({
    this.fallback = const Duration(seconds: 5),
    this.sessionEndLimit = const Duration(seconds: 12),
    BinaryMessenger? messenger,
  }) : channel = MethodChannel(
         'cloud.anj/window',
         const StandardMethodCodec(),
         messenger,
       ) {
    channel.setMethodCallHandler(_handle);
  }

  final MethodChannel channel;
  final Duration fallback;

  /// How long session end may take before Windows is let go (the runner
  /// waits at most 15 s).
  final Duration sessionEndLimit;

  /// A later launch of this profile asked for the window.
  void Function()? onActivate;

  /// Native WM_CLOSE is vetoed even while Dart is still starting.
  @override
  void Function()? onCloseRequested;

  /// Logoff or shutdown joins the lifecycle's cooperative Quit.
  @override
  Future<void> Function()? onSessionEnd;

  bool _ending = false;
  @override
  bool get endingSession => _ending;

  Future<Object?> _handle(MethodCall call) async {
    switch (call.method) {
      case 'activate':
        onActivate?.call();
        return null;
      case 'closeRequested':
        onCloseRequested?.call();
        return null;
      case 'endSession':
        _ending = true;
        final quit = onSessionEnd;
        if (quit == null) return false;
        try {
          await quit().timeout(sessionEndLimit);
          return true;
        } on Object {
          return false;
        }
    }
    throw MissingPluginException(call.method);
  }

  @override
  Future<void> show() => channel.invokeMethod<void>('show');

  @override
  Future<void> hide() async {
    await hideToTray();
  }

  @override
  Future<bool> hideToTray() async =>
      await channel.invokeMethod<bool>('hide') ?? false;

  @override
  Future<void> exit() async {
    // The runner returns from WM_ENDSESSION and destroys the window after
    // _handle replies. An explicit Quit asks the runner to do it directly.
    if (_ending) return;
    Timer(fallback, () => exitProcess(0));
    try {
      await channel.invokeMethod<void>('exit');
    } on Object {
      // The timer is the last resort for an unavailable runner channel.
    }
  }

  @override
  Future<void> startTrace(Directory profile) async {
    try {
      await channel.invokeMethod<void>('startTrace', {'profile': profile.path});
    } on Object {
      // An unavailable diagnostic channel leaves the client usable.
    }
  }

  @override
  void record(String event) => unawaited(_record(event));

  Future<void> _record(String event) async {
    try {
      await channel.invokeMethod<void>('trace', event);
    } on Object {
      // Recording is best effort, including during teardown.
    }
  }

  @override
  Future<void> exportTrace(Directory profile, String destination) =>
      WindowsLifecycleExport(profile).save(destination);

  /// Asks the instance already running [profile] to show its window.
  Future<bool> activateExisting(String profile) async =>
      await channel.invokeMethod<bool>('activateExisting', {
        'profile': profile,
      }) ??
      false;

  /// Serves later launches of [profile] (the per-user activation pipe).
  Future<bool> claimActivation(String profile) async =>
      await channel.invokeMethod<bool>('claimActivation', {
        'profile': profile,
      }) ??
      false;
}

@visibleForTesting
void Function(int) exitProcess = exit;
