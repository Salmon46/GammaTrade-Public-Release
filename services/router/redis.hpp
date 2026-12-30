#pragma once

#include <hiredis/hiredis.h>

#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <vector>

namespace gammatrade::router {

struct RedisError : std::runtime_error {
  using std::runtime_error::runtime_error;
};

struct StreamEntry {
  std::string stream;
  std::string id;
  std::string data;  // the field called "data"
};

// One blocking connection. Throws RedisError when it breaks.
class Redis {
public:
  using Command = std::vector<std::string>;

  Redis(const std::string &host, int port);

  std::optional<std::string> get(const Command &command);
  std::vector<std::string> list(const Command &command);
  void run(const Command &command) { call(command); }
  // Runs all commands or none of them
  void transaction(const std::vector<Command> &commands);

  void create_group(const std::string &stream, const std::string &group);
  // New entries of all streams, waiting up to a second. With `unfinished`, the ones that were
  // read before but never acknowledged.
  std::vector<StreamEntry> read_group(const std::vector<std::string> &streams, const std::string &group,
                                      bool unfinished);

private:
  struct Free {
    void operator()(redisContext *context) const { redisFree(context); }
    void operator()(redisReply *reply) const { freeReplyObject(reply); }
  };
  using Reply = std::unique_ptr<redisReply, Free>;

  Reply call(const Command &command, bool allow_error = false);

  std::unique_ptr<redisContext, Free> context_;
};

}  // namespace gammatrade::router
