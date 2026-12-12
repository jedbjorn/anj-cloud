#include "lifecycle_trace.h"

#include <bcrypt.h>

#include <cstdio>

namespace {
constexpr ULONGLONG kUnixEpoch = 116444736000000000ULL;
constexpr ULONGLONG kDayMs = 86400000;
constexpr ULONGLONG kDays = 7;
constexpr DWORD kSegmentBytes = 64 * 1024;

constexpr unsigned kBuild = ANJ_RELEASE_CODE;

ULONGLONG UnixMillis(FILETIME time) {
  ULARGE_INTEGER ticks = {};
  ticks.LowPart = time.dwLowDateTime;
  ticks.HighPart = time.dwHighDateTime;
  return ticks.QuadPart >= kUnixEpoch ? (ticks.QuadPart - kUnixEpoch) / 10000
                                      : 0;
}

ULONGLONG WallMillis() {
  FILETIME time = {};
  GetSystemTimeAsFileTime(&time);
  return UnixMillis(time);
}

std::wstring Slot(const std::wstring &directory, ULONGLONG day) {
  return directory + L"\\" + std::to_wstring(day % kDays);
}

void Prune(const std::wstring &segment, ULONGLONG day) {
  WIN32_FILE_ATTRIBUTE_DATA data = {};
  if (!GetFileAttributesExW(segment.c_str(), GetFileExInfoStandard, &data))
    return;
  const auto written = UnixMillis(data.ftLastWriteTime) / kDayMs;
  if (written + kDays <= day)
    DeleteFileW(segment.c_str());
}
} // namespace

void LifecycleTrace::Start(const std::wstring &profile, HWND window) {
  unsigned char random[16] = {};
  if (!directory_.empty() || profile.empty() ||
      BCryptGenRandom(nullptr, random, static_cast<ULONG>(sizeof(random)),
                      BCRYPT_USE_SYSTEM_PREFERRED_RNG) != 0) {
    return;
  }
  directory_ = profile + L"\\windows-lifecycle";
  if (!CreateDirectoryW(directory_.c_str(), nullptr) &&
      GetLastError() != ERROR_ALREADY_EXISTS) {
    directory_.clear();
    return;
  }
  char hex[33] = {};
  for (size_t i = 0; i < sizeof(random); ++i)
    snprintf(hex + i * 2, 3, "%02x", random[i]);
  session_ = hex;
  Record("start", window);
}

void LifecycleTrace::Maintain() {
  if (directory_.empty())
    return;
  const auto day = WallMillis() / kDayMs;
  if (day == pruned_day_)
    return;
  for (ULONGLONG i = 0; i < kDays; ++i) {
    const auto slot = Slot(directory_, i);
    Prune(slot + L".jsonl", day);
    Prune(slot + L".previous.jsonl", day);
  }
  pruned_day_ = day;
}

void LifecycleTrace::Record(const char *event, HWND window, DWORD detail) {
  if (directory_.empty())
    return;
  Maintain();
  const auto wall = WallMillis();
  char line[384] = {};
  const int count = snprintf(
      line, sizeof(line),
      "{\"event\":\"%s\",\"build\":%u,\"session\":\"%s\",\"pid\":%lu,"
      "\"wall_ms\":%llu,\"elapsed_ms\":%llu,\"sequence\":%u,\"visible\":%s,"
      "\"detail\":%lu}\n",
      event, kBuild, session_.c_str(), GetCurrentProcessId(), wall,
      GetTickCount64() - started_, ++sequence_,
      window && IsWindowVisible(window) ? "true" : "false", detail);
  if (count < 0 || count >= static_cast<int>(sizeof(line)))
    return;
  const auto slot = Slot(directory_, wall / kDayMs);
  const auto current = slot + L".jsonl";
  WIN32_FILE_ATTRIBUTE_DATA data = {};
  if (GetFileAttributesExW(current.c_str(), GetFileExInfoStandard, &data) &&
      (data.nFileSizeHigh ||
       data.nFileSizeLow > kSegmentBytes - static_cast<DWORD>(count))) {
    const auto previous = slot + L".previous.jsonl";
    if (!MoveFileExW(current.c_str(), previous.c_str(),
                     MOVEFILE_REPLACE_EXISTING))
      return;
  }
  const HANDLE file = CreateFileW(current.c_str(), FILE_APPEND_DATA,
                                  FILE_SHARE_READ | FILE_SHARE_DELETE, nullptr,
                                  OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
  if (file == INVALID_HANDLE_VALUE)
    return;
  DWORD written = 0;
  WriteFile(file, line, static_cast<DWORD>(count), &written, nullptr);
  CloseHandle(file);
}

void LifecycleTrace::WindowDestroyed(HWND window) {
  destroyed_ = true;
  Record("window_destroyed", window);
}

void LifecycleTrace::Finish() {
  if (authorized_end_ && destroyed_)
    Record(checkpoint_complete_ ? "clean_end" : "end_incomplete", nullptr);
}
