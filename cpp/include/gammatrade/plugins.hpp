#pragma once

#include "gammatrade/extensions.hpp"
#include "gammatrade/plugin.h"

#include <memory>
#include <string>
#include <vector>

namespace gammatrade::core {

struct EngineConfig;

// These take over the plugin and destroy it at the end
std::unique_ptr<RiskRule> wrap(const GtRiskRule &rule);
std::unique_ptr<ExecutionModel> wrap(const GtExecutionModel &model, const EngineConfig &config);

// The plugins of a compiled library. It is never unloaded, because its code may still be in use.
// Throws std::runtime_error if the file isn't a plugin for this version.
std::vector<GtPluginInfo> load_library(const std::string &path);

// Creates "name" or "name:limit=3,other=0.5" from the plugins of a library
std::unique_ptr<RiskRule> create_risk_rule(const std::vector<GtPluginInfo> &plugins,
                                           const std::string &spec);

void to_c(const Order &order, GtOrder &out);

}  // namespace gammatrade::core
