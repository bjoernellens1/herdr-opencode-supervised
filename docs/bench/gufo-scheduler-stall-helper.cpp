// Private Gufo 0.41.0 Qwen4 scheduler-stall witness. It submits no HIP work
// while held and leaves the original GPU call and Gufo watchdog unchanged.
#include <dlfcn.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstdint>
#include <string_view>
#include <thread>

namespace {
constexpr char kMarkerDir[] = "/hos-loss/markers";
constexpr char kCaller[] =
    "_ZNK4gufo6models8qwen4exp4rocm8Executor11ForwardBodyE";
constexpr std::uintptr_t kControlUploadReturnPc = 0x1e88d02;
constexpr std::size_t kControlUploadBytes = 40;
constexpr int kHostToDevice = 1;

struct Phase {
  const char* arm;
  const char* held;
  const char* release;
  const char* released;
  const char* expired;
  std::atomic<bool> used{false};
};

Phase phases[] = {
    {"control.arm", "control.held", "control.release", "control.released",
     "control.expired"},
    {"stall.arm", "stall.held", "stall.release", "stall.released",
     "stall.expired"},
};

bool IsPinnedUpload(void* caller, std::size_t bytes, int kind) {
  Dl_info info{};
  if (kind != kHostToDevice || bytes != kControlUploadBytes ||
      ::dladdr(caller, &info) == 0 || !info.dli_fbase || !info.dli_sname)
    return false;
  const auto pc = reinterpret_cast<std::uintptr_t>(caller);
  const auto base = reinterpret_cast<std::uintptr_t>(info.dli_fbase);
  return pc >= base && pc - base == kControlUploadReturnPc &&
         std::string_view(info.dli_sname).starts_with(kCaller);
}

bool OwnedMarker(int directory, const char* name) {
  struct stat st {};
  return ::fstatat(directory, name, &st, AT_SYMLINK_NOFOLLOW) == 0 &&
         S_ISREG(st.st_mode) && st.st_uid == ::geteuid() &&
         (st.st_mode & 0777) == 0600;
}

bool Record(int directory, const char* name) {
  const int file = ::openat(directory, name,
                           O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW,
                           0600);
  if (file < 0)
    return false;
  struct timespec now {};
  const bool timed = ::clock_gettime(CLOCK_MONOTONIC, &now) == 0;
  const auto ns = static_cast<long long>(now.tv_sec) * 1000000000 + now.tv_nsec;
  const bool written = timed && ::dprintf(file, "%ld %ld %lld %lx\n",
      static_cast<long>(::getpid()), ::syscall(SYS_gettid), ns,
      static_cast<unsigned long>(kControlUploadReturnPc)) > 0;
  ::close(file);
  return written;
}

void HoldUpload() {
  const auto* path = std::getenv("GUFO_TEST_DEVICE_LOSS_DIR");
  if (!path || std::string_view(path) != kMarkerDir)
    return;
  const int directory =
      ::open(kMarkerDir, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
  if (directory < 0)
    return;
  struct stat info {};
  if (::fstat(directory, &info) != 0 || info.st_uid != ::geteuid() ||
      (info.st_mode & 0777) != 0700) {
    ::close(directory);
    return;
  }
  for (auto& phase : phases) {
    if (!OwnedMarker(directory, phase.arm) ||
        OwnedMarker(directory, phase.release) ||
        phase.used.exchange(true) || !Record(directory, phase.held))
      continue;
    const auto deadline = std::chrono::steady_clock::now() +
                          std::chrono::seconds(120);
    while (!OwnedMarker(directory, phase.release) &&
           std::chrono::steady_clock::now() < deadline)
      std::this_thread::sleep_for(std::chrono::milliseconds(20));
    const bool released = OwnedMarker(directory, phase.release);
    Record(directory, released ? phase.released : phase.expired);
    break;
  }
  ::close(directory);
}
}  // namespace

extern "C" int hipMemcpyAsync(void* dst, const void* src, std::size_t bytes,
                              int kind, void* stream) {
  using HipCopy = int (*)(void*, const void*, std::size_t, int, void*);
  static const auto real =
      reinterpret_cast<HipCopy>(::dlsym(RTLD_NEXT, "hipMemcpyAsync"));
  if (!real)
    ::_exit(126);
  void* caller = __builtin_extract_return_addr(__builtin_return_address(0));
  if (IsPinnedUpload(caller, bytes, kind))
    HoldUpload();
  return real(dst, src, bytes, kind, stream);
}
