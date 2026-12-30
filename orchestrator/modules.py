"""Tool module registry: one `modules/<tool>/module.json` per test tool.

A module is one test tool (ltp, nextest, perf, ...). The registry declares what
the tool needs; the orchestrator never hardcodes tool knowledge. Unknown keys
are ignored so a module can gain fields before the code that reads them.
"""

import json
import os
import re

SCHEMA_VERSION = 1
KINDS = ("suite", "test", "perf", "chaos")
MODULE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
SUITE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}:[a-z0-9][a-z0-9._-]{0,63}$")
PARAM_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
SCENARIO_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
FEATURE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,127}$")


class ContractError(Exception):
    pass


def _require(condition, message):
    if not condition:
        raise ContractError(message)


def load_module(path):
    """Load and validate one module.json; the module id must match its dir."""
    path = str(path)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractError("%s: %s" % (path, exc))
    _require(isinstance(data, dict), "%s: module.json must be an object" % path)
    _require(data.get("schema_version") == SCHEMA_VERSION,
             "%s: schema_version must be %d" % (path, SCHEMA_VERSION))
    name = os.path.basename(os.path.dirname(path))
    _require(data.get("module") == name,
             "%s: module must be %r (its directory name)" % (path, name))
    _require(isinstance(name, str) and MODULE_RE.match(name),
             "%s: invalid module id" % path)
    _require(data.get("kind") in KINDS,
             "%s: kind must be one of %s" % (path, ", ".join(KINDS)))
    _require(isinstance(data.get("runner"), str) and data["runner"],
             "%s: runner must be a non-empty string" % path)
    _require(isinstance(data.get("deploy"), bool),
             "%s: deploy must be a boolean" % path)
    build = data.get("build")
    _require(isinstance(build, list)
             and all(isinstance(item, str) and item for item in build)
             and (build or data["kind"] == "test"),
             "%s: build must be a list of strings, non-empty unless the module is a test" % path)
    _require(isinstance(data.get("budget"), int) and not isinstance(data["budget"], bool)
             and data["budget"] > 0,
             "%s: budget must be a positive integer" % path)
    _require(isinstance(data.get("max_parallel"), int)
             and not isinstance(data["max_parallel"], bool)
             and data["max_parallel"] > 0,
             "%s: max_parallel must be a positive integer" % path)
    params = data.get("params", {})
    _require(isinstance(params, dict), "%s: params must be an object" % path)
    for key, value in params.items():
        _require(isinstance(key, str) and PARAM_KEY_RE.match(key),
                 "%s: invalid params key %r" % (path, key))
        # Strings only: params end up as container environment values, and a
        # nested or typed value would be silently stringified at the edge.
        _require(isinstance(value, str) and value,
                 "%s: params[%r] must be a non-empty string" % (path, key))
    if data["kind"] == "suite":
        suites = data.get("suites")
        _require(isinstance(suites, list) and suites,
                 "%s: a suite module needs a non-empty suites list" % path)
        for suite in suites:
            _require(isinstance(suite, str) and SUITE_RE.match(suite),
                     "%s: invalid suite id %r" % (path, suite))
            _require(suite.startswith(name + ":"),
                     "%s: suite %r must start with %r" % (path, suite, name + ":"))
        budgets = data.get("suite_budgets", {})
        _require(isinstance(budgets, dict),
                 "%s: suite_budgets must be an object" % path)
        extras = data.get("extra_suites", [])
        _require(isinstance(extras, list),
                 "%s: extra_suites must be a list" % path)
        for suite in extras:
            _require(isinstance(suite, str) and SUITE_RE.match(suite),
                     "%s: invalid extra suite id %r" % (path, suite))
            _require(suite.startswith(name + ":"),
                     "%s: extra suite %r must start with %r" % (path, suite, name + ":"))
            _require(suite not in suites,
                     "%s: extra suite %r duplicates the default list" % (path, suite))
        for suite, seconds in budgets.items():
            _require(suite in suites or suite in extras,
                     "%s: suite_budgets names unknown suite %r" % (path, suite))
            _require(isinstance(seconds, int) and not isinstance(seconds, bool)
                     and seconds > 0,
                     "%s: suite_budgets[%r] must be a positive integer" % (path, suite))
    if data["kind"] == "chaos":
        scenarios = data.get("scenarios")
        _require(isinstance(scenarios, list) and scenarios,
                 "%s: a chaos module needs a non-empty scenarios list" % path)
        for scenario in scenarios:
            _require(isinstance(scenario, str) and SCENARIO_RE.match(scenario),
                     "%s: invalid scenario %r" % (path, scenario))
        _require(len(set(scenarios)) == len(scenarios),
                 "%s: scenarios must not repeat" % path)
        budgets = data.get("scenario_budgets", {})
        _require(isinstance(budgets, dict),
                 "%s: scenario_budgets must be an object" % path)
        for scenario, seconds in budgets.items():
            _require(scenario in scenarios,
                     "%s: scenario_budgets names unknown scenario %r" % (path, scenario))
            _require(isinstance(seconds, int) and not isinstance(seconds, bool)
                     and seconds > 0,
                     "%s: scenario_budgets[%r] must be a positive integer" % (path, scenario))
    features = data.get("build_features")
    if features is not None:
        _require(isinstance(features, list) and features,
                 "%s: build_features must be a non-empty list" % path)
        for feature in features:
            _require(isinstance(feature, str) and FEATURE_RE.match(feature),
                     "%s: invalid build feature %r" % (path, feature))
        _require(len(set(features)) == len(features),
                 "%s: build_features must not repeat" % path)
    return data


def load_registry(root):
    """Load every modules/<tool>/module.json under root into {module: data}."""
    base = os.path.join(str(root), "modules")
    try:
        names = sorted(os.listdir(base))
    except OSError as exc:
        raise ContractError("cannot read module registry %s: %s" % (base, exc))
    registry = {}
    for name in names:
        path = os.path.join(base, name, "module.json")
        if not os.path.isfile(path):
            continue
        data = load_module(path)
        registry[data["module"]] = data
    _require(registry, "no modules found under %s" % base)
    return registry


def select(registry, names):
    """Return the named modules in a stable order, rejecting unknown ids."""
    ordered = []
    for name in sorted(set(names)):
        _require(name in registry, "unknown module %r" % name)
        ordered.append(name)
    _require(ordered, "at least one module is required")
    return ordered


def declared_suites(module):
    """Default plus extra suites; extras run only when requested explicitly."""
    return list(module.get("suites") or []) + list(module.get("extra_suites") or [])


def needs_build(module):
    """A module needs the shared build job when it asks for targets or features."""
    return bool(module.get("build")) or bool(module.get("build_features"))


def select_suites(registry, names, suites):
    """Per-module suites to plan, rejecting suites outside the module list."""
    requested = list(dict.fromkeys(suites or []))
    for suite in requested:
        _require(SUITE_RE.match(suite), "invalid suite id %r" % suite)
        tool = suite.partition(":")[0]
        _require(tool in names,
                 "suite %r needs --module %s" % (suite, tool))
        _require(suite in declared_suites(registry[tool]),
                 "suite %r is not declared by module %r" % (suite, tool))
    chosen = {}
    for name in names:
        module = registry[name]
        if module["kind"] != "suite":
            continue
        if requested:
            chosen[name] = [suite for suite in declared_suites(module)
                            if suite in requested]
        else:
            chosen[name] = list(module["suites"])
        _require(chosen[name], "module %r selected no suites" % name)
    return chosen


def declared_scenarios(module):
    return list(module.get("scenarios") or [])


def select_scenarios(registry, names, scenarios):
    """Per-module chaos scenarios to plan, rejecting undeclared ids."""
    requested = list(dict.fromkeys(scenarios or []))
    for scenario in requested:
        qualified = isinstance(scenario, str) and ":" in scenario
        if qualified:
            tool, _, local = scenario.partition(":")
            valid = bool(MODULE_RE.match(tool) and SCENARIO_RE.match(local))
        else:
            valid = isinstance(scenario, str) and bool(SCENARIO_RE.match(scenario))
        _require(valid, "invalid scenario id %r" % scenario)
    chosen = {}
    for name in names:
        module = registry[name]
        if module["kind"] != "chaos":
            continue
        declared = declared_scenarios(module)
        if requested:
            wanted = []
            for scenario in requested:
                if scenario in declared:
                    wanted.append(scenario)
            # Accept both bare names and the fully qualified chaos:<name> form.
            for item in requested:
                if item.startswith(name + ":") and item.partition(":")[2] in declared:
                    local = item.partition(":")[2]
                    if local not in wanted:
                        wanted.append(local)
            chosen[name] = [item for item in declared if item in wanted]
        else:
            chosen[name] = declared
        _require(chosen[name], "module %r selected no scenarios" % name)
    return chosen


def scenario_budget(module, scenario):
    return module.get("scenario_budgets", {}).get(scenario, module["budget"])


def suite_budget(module, suite):
    return module.get("suite_budgets", {}).get(suite, module["budget"])
