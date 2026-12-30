#include "redis.hpp"

namespace gammatrade::router {

Redis::Redis(const std::string &host, int port)
    : context_(redisConnectWithTimeout(host.c_str(), port, timeval{3, 0})) {
  if (!context_ || context_->err) {
    throw RedisError(context_ ? context_->errstr : "out of memory");
  }
  // Longer than read_group() waits
  redisSetTimeout(context_.get(), timeval{5, 0});
}

Redis::Reply Redis::call(const Command &command, bool allow_error) {
  std::vector<const char *> parts;
  std::vector<size_t> sizes;
  for (const std::string &part : command) {
    parts.push_back(part.data());
    sizes.push_back(part.size());
  }
  Reply reply(static_cast<redisReply *>(
      redisCommandArgv(context_.get(), static_cast<int>(parts.size()), parts.data(), sizes.data())));
  if (!reply) {
    throw RedisError(context_->errstr);
  }
  if (reply->type == REDIS_REPLY_ERROR && !allow_error) {
    throw RedisError(reply->str);
  }
  return reply;
}

std::optional<std::string> Redis::get(const Command &command) {
  const Reply reply = call(command);
  if (reply->type != REDIS_REPLY_STRING) {
    return std::nullopt;
  }
  return std::string(reply->str, reply->len);
}

std::vector<std::string> Redis::list(const Command &command) {
  const Reply reply = call(command);
  std::vector<std::string> out;
  for (size_t i = 0; reply->type == REDIS_REPLY_ARRAY && i < reply->elements; ++i) {
    out.emplace_back(reply->element[i]->str, reply->element[i]->len);
  }
  return out;
}

void Redis::transaction(const std::vector<Command> &commands) {
  call({"MULTI"});
  for (const Command &command : commands) {
    call(command);
  }
  if (call({"EXEC"})->type != REDIS_REPLY_ARRAY) {
    throw RedisError("a transaction was refused");
  }
}

void Redis::create_group(const std::string &stream, const std::string &group) {
  const Reply reply = call({"XGROUP", "CREATE", stream, group, "$", "MKSTREAM"}, true);
  if (reply->type == REDIS_REPLY_ERROR && std::string(reply->str).rfind("BUSYGROUP", 0) != 0) {
    throw RedisError(reply->str);
  }
}

std::vector<StreamEntry> Redis::read_group(const std::vector<std::string> &streams, const std::string &group,
                                           bool unfinished) {
  Command command{"XREADGROUP", "GROUP", group, "1", "COUNT", "100"};
  if (!unfinished) {
    command.insert(command.end(), {"BLOCK", "1000"});
  }
  command.push_back("STREAMS");
  command.insert(command.end(), streams.begin(), streams.end());
  command.insert(command.end(), streams.size(), unfinished ? "0" : ">");

  std::vector<StreamEntry> entries;
  const Reply reply = call(command);
  if (reply->type != REDIS_REPLY_ARRAY) {
    return entries;  // nothing new
  }
  // [[stream, [[id, [field, value, ...]], ...]], ...]
  for (size_t s = 0; s < reply->elements; ++s) {
    const redisReply *stream = reply->element[s];
    const redisReply *items = stream->element[1];
    for (size_t i = 0; i < items->elements; ++i) {
      const redisReply *item = items->element[i];
      const redisReply *fields = item->element[1];
      StreamEntry entry{{stream->element[0]->str, stream->element[0]->len},
                        {item->element[0]->str, item->element[0]->len},
                        {}};
      // An entry that was trimmed away has no fields left
      for (size_t f = 0; fields->type == REDIS_REPLY_ARRAY && f + 1 < fields->elements; f += 2) {
        if (std::string(fields->element[f]->str) == "data") {
          entry.data.assign(fields->element[f + 1]->str, fields->element[f + 1]->len);
        }
      }
      entries.push_back(std::move(entry));
    }
  }
  return entries;
}

}  // namespace gammatrade::router
