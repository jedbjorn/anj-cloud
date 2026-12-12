#ifndef RUNNER_LIFECYCLE_TRACE_H_
#define RUNNER_LIFECYCLE_TRACE_H_

#include <windows.h>

#include <string>

// One writer on the runner's window thread. Open only after Dart has taken
// the profile lifetime lock. Events carry fixed names and numeric metadata.
class LifecycleTrace {
public:
  void Start(const std::wstring &profile, HWND window);
  void Record(const char *event, HWND window, DWORD detail = 0);
  void Maintain();
  void AuthorizeEnd() { authorized_end_ = true; }
  void CheckpointComplete() { checkpoint_complete_ = true; }
  void WindowDestroyed(HWND window);
  void Finish();

private:
  std::wstring directory_;
  std::string session_;
  ULONGLONG started_ = GetTickCount64();
  ULONGLONG pruned_day_ = 0;
  unsigned sequence_ = 0;
  bool authorized_end_ = false;
  bool destroyed_ = false;
  bool checkpoint_complete_ = false;
};

#endif // RUNNER_LIFECYCLE_TRACE_H_
