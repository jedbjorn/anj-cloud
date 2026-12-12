#ifndef RUNNER_FLUTTER_WINDOW_H_
#define RUNNER_FLUTTER_WINDOW_H_

#include <flutter/dart_project.h>
#include <flutter/flutter_view_controller.h>

#include <memory>

#include "desktop_integration.h"
#include "win32_window.h"

// A window that does nothing but host a Flutter view.
class FlutterWindow : public Win32Window {
 public:
  // Creates a new FlutterWindow hosting a Flutter view running |project|.
  // [background]: a login start (--background) stays hidden until Dart
  // shows it (spec #32 W3, as the Linux runner).
  FlutterWindow(const flutter::DartProject& project, bool background);
  virtual ~FlutterWindow();
  void FinishLifecycleTrace() { trace_.Finish(); }

 protected:
  // Win32Window:
  bool OnCreate() override;
  void OnDestroy() override;
  LRESULT MessageHandler(HWND window, UINT const message, WPARAM const wparam,
                         LPARAM const lparam) noexcept override;

 private:
  // The project to run.
  flutter::DartProject project_;

  // The Flutter instance hosted by this window.
  std::unique_ptr<flutter::FlutterViewController> flutter_controller_;

  // Window, tray and activation channels, and session end.
  LifecycleTrace trace_;
  std::unique_ptr<DesktopIntegration> desktop_;

  bool background_;
};

#endif  // RUNNER_FLUTTER_WINDOW_H_
