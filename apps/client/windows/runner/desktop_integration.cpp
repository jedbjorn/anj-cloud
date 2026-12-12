#include "desktop_integration.h"

#include <bcrypt.h>
#include <flutter/method_result_functions.h>
#include <flutter/standard_method_codec.h>
#include <sddl.h>
#include <shellapi.h>

#include <algorithm>
#include <cstdio>
#include <thread>

#include "resource.h"

namespace {

constexpr UINT kTrayMessage = WM_APP + 1;
constexpr UINT kActivateMessage = WM_APP + 2;
constexpr UINT kExitMessage = WM_APP + 3;
constexpr UINT kTrayId = 1;
constexpr UINT kCommandStatus = 1000;
constexpr UINT_PTR kTrayTimer = 0x414E4A;
constexpr UINT kHiddenProbeMs = 3000;
constexpr UINT kVisibleMaintenanceMs = 60000;
constexpr UINT kInitialRetryMs = 250;
constexpr UINT kMaxRetryMs = 8000;

// Only these Dart lifecycle transitions may cross into the local trace.
const char* DartTraceEvent(const flutter::EncodableValue* value) {
  const auto* name = value ? std::get_if<std::string>(value) : nullptr;
  if (!name) return nullptr;
  for (const char* event : {"close_prompt", "close_cancelled", "close_no_handler",
                            "close_prompt_failed", "close_consented", "quit_close",
                            "quit_menu", "quit_tray", "quit_signal", "quit_session",
                            "quit_update", "checkpoint_clean", "checkpoint_incomplete",
                            "update_accepted", "update_cancelled", "update_handoff",
                            "update_handoff_failed"}) {
    if (*name == event) return event;
  }
  return nullptr;
}

std::wstring Wide(const std::string& text) {
  if (text.empty()) return std::wstring();
  int n = MultiByteToWideChar(CP_UTF8, 0, text.c_str(), static_cast<int>(text.size()), nullptr, 0);
  std::wstring out(static_cast<size_t>(n), L'\0');
  MultiByteToWideChar(CP_UTF8, 0, text.c_str(), static_cast<int>(text.size()), &out[0], n);
  return out;
}

const std::string* StringArgument(const flutter::EncodableValue* arguments, const char* key) {
  const auto* map = std::get_if<flutter::EncodableMap>(arguments);
  if (!map) return nullptr;
  auto found = map->find(flutter::EncodableValue(std::string(key)));
  return found == map->end() ? nullptr : std::get_if<std::string>(&found->second);
}

bool BoolArgument(const flutter::EncodableValue* arguments, const char* key) {
  const auto* map = std::get_if<flutter::EncodableMap>(arguments);
  if (!map) return false;
  auto found = map->find(flutter::EncodableValue(std::string(key)));
  const bool* value = found == map->end() ? nullptr : std::get_if<bool>(&found->second);
  return value && *value;
}

// The process user's SID as a string (S-1-5-21-...).
std::wstring UserSid() {
  HANDLE token = nullptr;
  if (!OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &token)) return std::wstring();
  DWORD length = 0;
  GetTokenInformation(token, TokenUser, nullptr, 0, &length);
  std::vector<unsigned char> buffer(length);
  std::wstring out;
  if (length && GetTokenInformation(token, TokenUser, buffer.data(), length, &length)) {
    wchar_t* text = nullptr;
    if (ConvertSidToStringSidW(reinterpret_cast<TOKEN_USER*>(buffer.data())->User.Sid, &text)) {
      out = text;
      LocalFree(text);
    }
  }
  CloseHandle(token);
  return out;
}

// Named pipes are machine-wide: the name carries the user SID and a hash of
// the profile path (case-folded, as Windows compares paths), and the pipe's
// DACL admits only this user.
std::wstring ActivationPipeName(const std::string& profile) {
  std::wstring path = Wide(profile);
  if (!path.empty()) CharLowerBuffW(&path[0], static_cast<DWORD>(path.size()));
  unsigned char digest[32] = {};
  if (BCryptHash(BCRYPT_SHA256_ALG_HANDLE, nullptr, 0,
                 reinterpret_cast<PUCHAR>(&path[0]),
                 static_cast<ULONG>(path.size() * sizeof(wchar_t)), digest,
                 sizeof(digest)) != 0) {
    return std::wstring();
  }
  wchar_t hex[33] = {};
  for (int i = 0; i < 16; i++) swprintf(hex + i * 2, 3, L"%02x", digest[i]);
  std::wstring sid = UserSid();
  if (sid.empty()) return std::wstring();
  return L"\\\\.\\pipe\\anj-cloud-activate-" + sid + L"-" + hex;
}

// The process at the other end of [pipe] runs as this user.
bool SameUser(HANDLE pipe) {
  ULONG pid = 0;
  if (!GetNamedPipeServerProcessId(pipe, &pid)) return false;
  HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
  if (!process) return false;
  HANDLE token = nullptr;
  bool same = false;
  if (OpenProcessToken(process, TOKEN_QUERY, &token)) {
    DWORD length = 0;
    GetTokenInformation(token, TokenUser, nullptr, 0, &length);
    std::vector<unsigned char> buffer(length);
    if (length && GetTokenInformation(token, TokenUser, buffer.data(), length, &length)) {
      wchar_t* text = nullptr;
      if (ConvertSidToStringSidW(reinterpret_cast<TOKEN_USER*>(buffer.data())->User.Sid, &text)) {
        same = UserSid() == text;
        LocalFree(text);
      }
    }
    CloseHandle(token);
  }
  CloseHandle(process);
  if (same) AllowSetForegroundWindow(pid);
  return same;
}

// A second launch: asks the running instance to show its window.
bool ActivateExisting(const std::string& profile) {
  std::wstring name = ActivationPipeName(profile);
  if (name.empty() || !WaitNamedPipeW(name.c_str(), 250)) return false;
  HANDLE pipe = CreateFileW(name.c_str(), GENERIC_WRITE, 0, nullptr, OPEN_EXISTING,
                            SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, nullptr);
  if (pipe == INVALID_HANDLE_VALUE) return false;
  bool ok = false;
  if (SameUser(pipe)) {
    DWORD written = 0;
    ok = WriteFile(pipe, "activate", 8, &written, nullptr) && written == 8;
    FlushFileBuffers(pipe);
  }
  CloseHandle(pipe);
  return ok;
}

// The running instance: one pipe instance, created first (a squatter makes
// this fail rather than receive our launches), serving one client at a time.
HANDLE ClaimActivation(const std::string& profile, HWND window) {
  std::wstring name = ActivationPipeName(profile);
  std::wstring sid = UserSid();
  if (name.empty() || sid.empty()) return nullptr;
  std::wstring sddl = L"D:P(A;;GA;;;" + sid + L")";
  PSECURITY_DESCRIPTOR sd = nullptr;
  if (!ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl.c_str(), SDDL_REVISION_1,
                                                            &sd, nullptr)) {
    return nullptr;
  }
  SECURITY_ATTRIBUTES attributes = {sizeof(attributes), sd, FALSE};
  HANDLE pipe = CreateNamedPipeW(
      name.c_str(), PIPE_ACCESS_INBOUND | FILE_FLAG_FIRST_PIPE_INSTANCE,
      PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS, 1, 0, 64, 0,
      &attributes);
  LocalFree(sd);
  if (pipe == INVALID_HANDLE_VALUE) return nullptr;
  std::thread([pipe, window]() {
    while (true) {
      BOOL connected = ConnectNamedPipe(pipe, nullptr) || GetLastError() == ERROR_PIPE_CONNECTED;
      if (!connected) {
        if (GetLastError() == ERROR_INVALID_HANDLE) return;
        // ERROR_NO_DATA and similar: a client came and went; the instance
        // must be disconnected before it can accept again.
        DisconnectNamedPipe(pipe);
        Sleep(50);
        continue;
      }
      char buffer[16] = {};
      DWORD read = 0;
      if (ReadFile(pipe, buffer, sizeof(buffer), &read, nullptr) && read == 8 &&
          memcmp(buffer, "activate", 8) == 0) {
        PostMessageW(window, kActivateMessage, 0, 0);
      }
      DisconnectNamedPipe(pipe);
    }
  }).detach();
  return pipe;
}

}  // namespace

bool ProcessIsElevated() {
  HANDLE token = nullptr;
  if (!OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &token)) return false;
  TOKEN_ELEVATION elevation = {};
  DWORD length = 0;
  bool elevated = GetTokenInformation(token, TokenElevation, &elevation, sizeof(elevation),
                                      &length) &&
                  elevation.TokenIsElevated;
  CloseHandle(token);
  return elevated;
}

bool ElevationIsPermanent() {
  HANDLE token = nullptr;
  if (!OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &token)) return false;
  TOKEN_ELEVATION_TYPE type = TokenElevationTypeDefault;
  DWORD length = 0;
  bool permanent = GetTokenInformation(token, TokenElevationType, &type, sizeof(type), &length) &&
                   type == TokenElevationTypeDefault;
  CloseHandle(token);
  return permanent;
}

bool HasArgument(const std::vector<std::string>& arguments, const char* name) {
  for (const auto& argument : arguments) {
    if (argument == name) return true;
  }
  return false;
}

DesktopIntegration::DesktopIntegration(flutter::FlutterEngine* engine, HWND window,
                                       bool background, LifecycleTrace& trace)
    : window_(window), trace_(trace), background_(background) {
  const auto& codec = flutter::StandardMethodCodec::GetInstance();
  window_channel_ = std::make_unique<Channel>(engine->messenger(), "cloud.anj/window", &codec);
  tray_channel_ = std::make_unique<Channel>(engine->messenger(), "cloud.anj/tray", &codec);
  window_channel_->SetMethodCallHandler([this](const auto& call, auto result) {
    HandleWindowCall(call, std::move(result));
  });
  tray_channel_->SetMethodCallHandler([this](const auto& call, auto result) {
    HandleTrayCall(call, std::move(result));
  });
  taskbar_created_ = RegisterWindowMessageW(L"TaskbarCreated");
  icon_ = static_cast<HICON>(LoadImageW(GetModuleHandleW(nullptr), MAKEINTRESOURCEW(IDI_APP_ICON),
                                        IMAGE_ICON, GetSystemMetrics(SM_CXSMICON),
                                        GetSystemMetrics(SM_CYSMICON), LR_DEFAULTCOLOR));
}

DesktopIntegration::~DesktopIntegration() {
  StopTray();
  if (icon_) DestroyIcon(icon_);
  window_channel_->SetMethodCallHandler(nullptr);
  tray_channel_->SetMethodCallHandler(nullptr);
}

void DesktopIntegration::ShowWindowForeground() {
  const bool was_hidden = !IsWindowVisible(window_);
  background_ = false;
  hidden_for_tray_ = false;
  ShowWindow(window_, IsIconic(window_) ? SW_RESTORE : SW_SHOW);
  SetForegroundWindow(window_);
  if (was_hidden) trace_.Record("window_shown", window_);
}

void DesktopIntegration::HandleWindowCall(
    const flutter::MethodCall<flutter::EncodableValue>& call,
    std::unique_ptr<flutter::MethodResult<flutter::EncodableValue>> result) {
  const std::string& method = call.method_name();
  if (method == "show") {
    if (!exit_requested_ && !ending_session_) ShowWindowForeground();
    result->Success();
  } else if (method == "hide") {
    // These run together on the window thread: a successful NIM_MODIFY
    // confirms Explorer still recognizes this icon just before we hide.
    bool hidden = false;
    if (tray_added_ && !exit_requested_ && !ending_session_) {
      if (!ModifyTrayIcon()) {
        TrayIconLost();
      } else if (SetTimer(window_, kTrayTimer, kHiddenProbeMs, nullptr)) {
        ShowWindow(window_, SW_HIDE);
        hidden_for_tray_ = hidden = true;
        trace_.Record("hide_close", window_);
      }
    }
    result->Success(flutter::EncodableValue(hidden));
  } else if (method == "exit") {
    exit_requested_ = true;
    trace_.AuthorizeEnd();
    if (!ending_session_) PostMessageW(window_, kExitMessage, 0, 0);
    result->Success();
  } else if (method == "startTrace") {
    if (const auto* profile = StringArgument(call.arguments(), "profile")) {
      trace_.Start(Wide(*profile), window_);
    }
    result->Success();
  } else if (method == "trace") {
    if (const char* event = DartTraceEvent(call.arguments())) {
      if (strcmp(event, "checkpoint_clean") == 0) trace_.CheckpointComplete();
      trace_.Record(event, window_);
    }
    result->Success();
  } else if (method == "activateExisting") {
    const std::string* profile = StringArgument(call.arguments(), "profile");
    result->Success(flutter::EncodableValue(profile && ActivateExisting(*profile)));
  } else if (method == "claimActivation") {
    const std::string* profile = StringArgument(call.arguments(), "profile");
    if (!pipe_ && profile) pipe_ = ClaimActivation(*profile, window_);
    result->Success(flutter::EncodableValue(pipe_ != nullptr));
  } else {
    result->NotImplemented();
  }
}

bool DesktopIntegration::AddTrayIcon() {
  NOTIFYICONDATAW data = {};
  data.cbSize = sizeof(data);
  data.hWnd = window_;
  data.uID = kTrayId;
  data.uFlags = NIF_ICON | NIF_MESSAGE | NIF_TIP | NIF_SHOWTIP;
  data.uCallbackMessage = kTrayMessage;
  data.hIcon = icon_;
  wcsncpy_s(data.szTip, tooltip_.c_str(), _TRUNCATE);
  // Use one stable (window, id) registration even after an uncertain failure.
  Shell_NotifyIconW(NIM_DELETE, &data);
  if (!Shell_NotifyIconW(NIM_ADD, &data)) return false;
  data.uVersion = NOTIFYICON_VERSION_4;
  if (Shell_NotifyIconW(NIM_SETVERSION, &data)) return true;
  Shell_NotifyIconW(NIM_DELETE, &data);
  return false;
}

bool DesktopIntegration::ModifyTrayIcon() {
  NOTIFYICONDATAW data = {};
  data.cbSize = sizeof(data);
  data.hWnd = window_;
  data.uID = kTrayId;
  data.uFlags = NIF_TIP | NIF_SHOWTIP;
  wcsncpy_s(data.szTip, tooltip_.c_str(), _TRUNCATE);
  return Shell_NotifyIconW(NIM_MODIFY, &data) != FALSE;
}

void DesktopIntegration::SetTrayAvailable(bool available) {
  if (tray_added_ == available) return;
  tray_added_ = available;
  if (!available && hidden_for_tray_) {
    hidden_for_tray_ = false;
    background_ = false;
    ShowWindow(window_, SW_SHOWNOACTIVATE);
    trace_.Record("show_tray_lost", window_);
  }
  SendTrayEvent("hostChanged", available, true);
}

bool DesktopIntegration::RegisterTrayIcon() {
  const bool added = AddTrayIcon();
  trace_.Record(added ? "tray_add_ok" : "tray_add_failed", window_);
  if (added) {
    hidden_for_tray_ = background_ && !IsWindowVisible(window_);
    retry_delay_ = kInitialRetryMs;
    SetTimer(window_, kTrayTimer,
             hidden_for_tray_ ? kHiddenProbeMs : kVisibleMaintenanceMs, nullptr);
    SetTrayAvailable(true);
  } else {
    ScheduleRetry();
  }
  return added;
}

void DesktopIntegration::TrayIconLost() {
  trace_.Record("tray_modify_failed", window_);
  SetTrayAvailable(false);
  ScheduleRetry();
}

void DesktopIntegration::ScheduleRetry() {
  if (!tray_wanted_) return;
  if (SetTimer(window_, kTrayTimer, retry_delay_, nullptr)) {
    trace_.Record("tray_retry", window_, retry_delay_);
    retry_delay_ = std::min(retry_delay_ * 2, kMaxRetryMs);
  }
}

void DesktopIntegration::StopTray() {
  KillTimer(window_, kTrayTimer);
  if (!tray_wanted_) return;
  tray_wanted_ = false;
  tray_added_ = false;
  hidden_for_tray_ = false;
  NOTIFYICONDATAW data = {};
  data.cbSize = sizeof(data);
  data.hWnd = window_;
  data.uID = kTrayId;
  Shell_NotifyIconW(NIM_DELETE, &data);
}

void DesktopIntegration::HandleTrayCall(
    const flutter::MethodCall<flutter::EncodableValue>& call,
    std::unique_ptr<flutter::MethodResult<flutter::EncodableValue>> result) {
  const std::string& method = call.method_name();
  if (method == "start") {
    if (const auto* tip = StringArgument(call.arguments(), "tooltip")) tooltip_ = Wide(*tip);
    tray_wanted_ = true;
    if (!tray_added_) RegisterTrayIcon();
    result->Success(flutter::EncodableValue(tray_added_));
  } else if (method == "setState") {
    if (const auto* status = StringArgument(call.arguments(), "status")) {
      status_ = Wide(*status);
      tooltip_ = status_;
    }
    paused_ = BoolArgument(call.arguments(), "paused");
    if (tray_added_ && !ModifyTrayIcon()) TrayIconLost();
    result->Success();
  } else if (method == "close") {
    StopTray();
    result->Success();
  } else {
    result->NotImplemented();
  }
}

void DesktopIntegration::SendTrayEvent(const char* method, bool value, bool has_value) {
  tray_channel_->InvokeMethod(
      method, has_value ? std::make_unique<flutter::EncodableValue>(value) : nullptr);
}

// The same menu as Linux: status, Open, Pause/Resume, Quit.
void DesktopIntegration::ShowTrayMenu() {
  HMENU menu = CreatePopupMenu();
  if (!menu) return;
  AppendMenuW(menu, MF_STRING | MF_GRAYED, kCommandStatus, status_.c_str());
  AppendMenuW(menu, MF_SEPARATOR, 0, nullptr);
  AppendMenuW(menu, MF_STRING, kCommandOpen, L"Open AnJ Cloud");
  AppendMenuW(menu, MF_STRING, kCommandTogglePause, paused_ ? L"Resume sync" : L"Pause sync");
  AppendMenuW(menu, MF_SEPARATOR, 0, nullptr);
  AppendMenuW(menu, MF_STRING, kCommandQuit, L"Quit AnJ Cloud");
  POINT point = {};
  GetCursorPos(&point);
  // Documented requirement for a notification-area menu to close properly.
  SetForegroundWindow(window_);
  menu_open_ = true;
  UINT command = TrackPopupMenuEx(menu, TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY, point.x,
                                  point.y, window_, nullptr);
  menu_open_ = false;
  PostMessageW(window_, WM_NULL, 0, 0);
  DestroyMenu(menu);
  if (exit_requested_) {
    PostMessageW(window_, kExitMessage, 0, 0);
  } else if (command) {
    PostMessageW(window_, WM_COMMAND, command, 0);
  }
}

// Logoff or shutdown: Dart stops sync and closes the tray before this
// returns, because Windows ends the process right after WM_ENDSESSION. The
// lock file handle is closed by the kernel with the process. Windows shows
// the block reason while this waits (at most 15 s).
bool DesktopIntegration::EndSession() {
  ShutdownBlockReasonCreate(window_, L"AnJ Cloud is stopping sync");
  struct Reply {
    bool ready = false;
    bool completed = false;
  };
  auto reply = std::make_shared<Reply>();
  window_channel_->InvokeMethod(
      "endSession", nullptr,
      std::make_unique<flutter::MethodResultFunctions<flutter::EncodableValue>>(
          [reply](const flutter::EncodableValue* value) {
            const auto* completed = value ? std::get_if<bool>(value) : nullptr;
            reply->completed = completed && *completed;
            reply->ready = true;
          },
          [reply](const std::string&, const std::string&, const flutter::EncodableValue*) {
            reply->ready = true;
          },
          [reply]() { reply->ready = true; }));
  const ULONGLONG deadline = GetTickCount64() + 15000;
  while (!reply->ready && GetTickCount64() < deadline) {
    MsgWaitForMultipleObjects(0, nullptr, FALSE, 50, QS_ALLINPUT);
    MSG message;
    while (!reply->ready && GetTickCount64() < deadline &&
           PeekMessageW(&message, nullptr, 0, 0, PM_REMOVE)) {
      if (message.message == WM_QUIT) {
        PostQuitMessage(static_cast<int>(message.wParam));
        reply->ready = true;
        break;
      }
      TranslateMessage(&message);
      DispatchMessageW(&message);
    }
  }
  trace_.Record(reply->completed ? "session_quit_returned" : "session_incomplete", window_);
  StopTray();
  ShutdownBlockReasonDestroy(window_);
  return reply->completed;
}

std::optional<LRESULT> DesktopIntegration::HandleMessage(HWND, UINT message, WPARAM wparam,
                                                         LPARAM lparam) {
  if (taskbar_created_ && message == taskbar_created_) {
    trace_.Record("explorer_recreated", window_);
    if (tray_wanted_) {
      SetTrayAvailable(false);
      retry_delay_ = kInitialRetryMs;
      RegisterTrayIcon();
    }
    return 0;
  }
  switch (message) {
    case WM_TIMER:
      if (wparam != kTrayTimer) break;
      trace_.Maintain();
      if (!tray_wanted_) return 0;
      if (!tray_added_) {
        RegisterTrayIcon();
      } else if (hidden_for_tray_ && !ModifyTrayIcon()) {
        TrayIconLost();
      } else if (!hidden_for_tray_) {
        SetTimer(window_, kTrayTimer, kVisibleMaintenanceMs, nullptr);
      }
      return 0;
    case WM_CLOSE:
      trace_.Record("window_close", window_);
      if (!exit_requested_ && !ending_session_) {
        window_channel_->InvokeMethod("closeRequested", nullptr);
      }
      return 0;
    case kTrayMessage:
      if (!tray_added_ || HIWORD(lparam) != kTrayId) return 0;
      switch (LOWORD(lparam)) {
        case WM_CONTEXTMENU:
          ShowTrayMenu();
          break;
        case NIN_SELECT:
        case NIN_KEYSELECT:
        case WM_LBUTTONDBLCLK:
          trace_.Record("tray_open", window_);
          SendTrayEvent("open");
          break;
      }
      return 0;
    case kActivateMessage:
      trace_.Record("second_launch", window_);
      if (!exit_requested_ && !ending_session_) {
        ShowWindowForeground();
        window_channel_->InvokeMethod("activate", nullptr);
      }
      return 0;
    case WM_COMMAND:
      switch (LOWORD(wparam)) {
        case kCommandOpen:
          trace_.Record("tray_open", window_);
          SendTrayEvent("open");
          return 0;
        case kCommandTogglePause:
          SendTrayEvent("togglePause");
          return 0;
        case kCommandQuit:
          SendTrayEvent("quit");
          return 0;
      }
      break;
    case WM_QUERYENDSESSION:
      // A shutdown query can still be cancelled. Keep sync running.
      trace_.Record("session_query", window_, static_cast<DWORD>(lparam));
      return TRUE;
    case WM_ENDSESSION:
      trace_.Record(wparam ? "session_confirmed" : "session_cancelled", window_,
                    static_cast<DWORD>(lparam));
      if (wparam && !ending_session_) {
        ending_session_ = true;
        if (exit_requested_ || EndSession()) trace_.AuthorizeEnd();
        ending_session_ = false;
        exit_requested_ = true;
        // Restart Manager also sends WM_ENDSESSION, but doesn't kill the app.
        PostMessageW(window_, kExitMessage, 0, 0);
      }
      return 0;
    case kExitMessage:
      if (menu_open_) {
        EndMenu();
      } else if (!ending_session_) {
        DestroyWindow(window_);
      }
      return 0;
  }
  return std::nullopt;
}
