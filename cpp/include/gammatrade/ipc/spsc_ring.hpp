#pragma once

// Lock-free SPSC ring buffer and shared-memory channel for local C++ processes.
// Head and tail indices sit on separate 64-byte cache lines to avoid false sharing.

#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <stdexcept>
#include <string>
#include <type_traits>

#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#else
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

namespace gammatrade::ipc {

inline constexpr size_t CACHE_LINE_SIZE = 64;

template <typename T, size_t Capacity>
class SpscRing {
  static_assert(Capacity >= 2 && (Capacity & (Capacity - 1)) == 0,
                "SpscRing capacity must be a power of 2 >= 2");
  static_assert(std::is_trivially_copyable_v<T>, "SpscRing element type must be trivially copyable");

public:
  SpscRing() noexcept = default;
  SpscRing(const SpscRing &) = delete;
  SpscRing &operator=(const SpscRing &) = delete;

  bool try_push(const T &item) noexcept {
    const size_t head = head_.load(std::memory_order_relaxed);
    const size_t next = (head + 1) & kMask;
    if (next == cached_tail_) {
      cached_tail_ = tail_.load(std::memory_order_acquire);
      if (next == cached_tail_) {
        return false;
      }
    }
    slots_[head] = item;
    head_.store(next, std::memory_order_release);
    return true;
  }

  bool try_pop(T &out) noexcept {
    const size_t tail = tail_.load(std::memory_order_relaxed);
    if (tail == cached_head_) {
      cached_head_ = head_.load(std::memory_order_acquire);
      if (tail == cached_head_) {
        return false;
      }
    }
    out = slots_[tail];
    tail_.store((tail + 1) & kMask, std::memory_order_release);
    return true;
  }

  size_t approx_size() const noexcept {
    const size_t h = head_.load(std::memory_order_acquire);
    const size_t t = tail_.load(std::memory_order_acquire);
    return (h - t) & kMask;
  }

  static constexpr size_t capacity() noexcept { return Capacity - 1; }

private:
  static constexpr size_t kMask = Capacity - 1;

  alignas(CACHE_LINE_SIZE) std::atomic<size_t> head_{0};
  size_t cached_tail_{0};

  alignas(CACHE_LINE_SIZE) std::atomic<size_t> tail_{0};
  size_t cached_head_{0};

  alignas(CACHE_LINE_SIZE) std::array<T, Capacity> slots_{};
};

template <typename T, size_t Capacity>
struct ShmRingLayout {
  static_assert(Capacity >= 2 && (Capacity & (Capacity - 1)) == 0,
                "ShmRingLayout capacity must be a power of 2 >= 2");
  static_assert(std::is_trivially_copyable_v<T>, "ShmRingLayout payload must be trivially copyable");
  static constexpr uint64_t kMagic = 0x475453484D303031ULL;  // "GTSHM001"

  uint64_t magic;
  uint64_t capacity;
  uint64_t item_size;

  alignas(CACHE_LINE_SIZE) std::atomic<uint64_t> head;
  alignas(CACHE_LINE_SIZE) std::atomic<uint64_t> tail;
  alignas(CACHE_LINE_SIZE) std::array<T, Capacity> slots;
};

// Cross-process shared-memory SPSC transport (Win32 FileMapping / POSIX shm_open).
template <typename T, size_t Capacity>
class ShmSpscChannel {
public:
  using Layout = ShmRingLayout<T, Capacity>;

  ShmSpscChannel(const std::string &name, bool create) : name_(name), creator_(create) {
    if (name.empty()) {
      throw std::invalid_argument("shared memory channel name cannot be empty");
    }
#if defined(_WIN32)
    const std::string map_name = "Local\\" + name;
    const DWORD size_hi = static_cast<DWORD>((sizeof(Layout) >> 32) & 0xFFFFFFFFULL);
    const DWORD size_lo = static_cast<DWORD>(sizeof(Layout) & 0xFFFFFFFFULL);
    if (create) {
      handle_ = CreateFileMappingA(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE, size_hi, size_lo,
                                   map_name.c_str());
    } else {
      handle_ = OpenFileMappingA(FILE_MAP_ALL_ACCESS, FALSE, map_name.c_str());
    }
    if (handle_ == nullptr) {
      throw std::runtime_error("failed to open Windows shared memory mapping: " + map_name);
    }
    void *ptr = MapViewOfFile(handle_, FILE_MAP_ALL_ACCESS, 0, 0, sizeof(Layout));
    if (ptr == nullptr) {
      CloseHandle(handle_);
      handle_ = nullptr;
      throw std::runtime_error("failed to map Windows shared memory view: " + map_name);
    }
    layout_ = static_cast<Layout *>(ptr);
#else
    const std::string posix_name = (name[0] == '/') ? name : ("/" + name);
    const int flags = create ? (O_CREAT | O_RDWR) : O_RDWR;
    fd_ = shm_open(posix_name.c_str(), flags, 0666);
    if (fd_ < 0) {
      throw std::runtime_error("shm_open failed for: " + posix_name);
    }
    if (create && ftruncate(fd_, static_cast<off_t>(sizeof(Layout))) != 0) {
      ::close(fd_);
      fd_ = -1;
      throw std::runtime_error("ftruncate failed for: " + posix_name);
    }
    void *ptr = mmap(nullptr, sizeof(Layout), PROT_READ | PROT_WRITE, MAP_SHARED, fd_, 0);
    if (ptr == MAP_FAILED) {
      ::close(fd_);
      fd_ = -1;
      throw std::runtime_error("mmap failed for: " + posix_name);
    }
    layout_ = static_cast<Layout *>(ptr);
#endif
    if (create) {
      layout_->magic = Layout::kMagic;
      layout_->capacity = Capacity;
      layout_->item_size = sizeof(T);
      layout_->head.store(0, std::memory_order_relaxed);
      layout_->tail.store(0, std::memory_order_release);
    } else if (layout_->magic != Layout::kMagic || layout_->capacity != Capacity ||
               layout_->item_size != sizeof(T)) {
      close();
      throw std::runtime_error("shared memory header mismatch on channel: " + name);
    }
  }

  ~ShmSpscChannel() { close(); }
  ShmSpscChannel(const ShmSpscChannel &) = delete;
  ShmSpscChannel &operator=(const ShmSpscChannel &) = delete;

  bool try_push(const T &item) noexcept {
    const uint64_t head = layout_->head.load(std::memory_order_relaxed);
    const uint64_t next = (head + 1) & kMask;
    if (next == layout_->tail.load(std::memory_order_acquire)) {
      return false;
    }
    layout_->slots[static_cast<size_t>(head)] = item;
    layout_->head.store(next, std::memory_order_release);
    return true;
  }

  bool try_pop(T &out) noexcept {
    const uint64_t tail = layout_->tail.load(std::memory_order_relaxed);
    if (tail == layout_->head.load(std::memory_order_acquire)) {
      return false;
    }
    out = layout_->slots[static_cast<size_t>(tail)];
    layout_->tail.store((tail + 1) & kMask, std::memory_order_release);
    return true;
  }

  void close() noexcept {
    if (layout_ != nullptr) {
#if defined(_WIN32)
      UnmapViewOfFile(layout_);
      if (handle_ != nullptr) {
        CloseHandle(handle_);
        handle_ = nullptr;
      }
#else
      munmap(layout_, sizeof(Layout));
      if (fd_ >= 0) {
        ::close(fd_);
        fd_ = -1;
      }
      if (creator_) {
        const std::string posix_name = (name_[0] == '/') ? name_ : ("/" + name_);
        shm_unlink(posix_name.c_str());
      }
#endif
      layout_ = nullptr;
    }
  }

private:
  static constexpr uint64_t kMask = Capacity - 1;
  std::string name_;
  bool creator_;
  Layout *layout_ = nullptr;
#if defined(_WIN32)
  HANDLE handle_ = nullptr;
#else
  int fd_ = -1;
#endif
};

}  // namespace gammatrade::ipc
