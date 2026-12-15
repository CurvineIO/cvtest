"""Tool module registry: one `modules/<tool>/module.json` per test tool.

A module is one test tool (ltp, nextest, perf, ...). The registry declares what
the tool needs; the orchestrator never hardcodes tool knowledge. Unknown keys
are ignored so a module can gain fields before the code that reads them.
"""

import json
import os
import re

SCHEMA_VERSION = 1
KINDS = ("suite", "test", "perf")
MODULE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
SUITE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}:[a-z0-9][a-z0-9._-]{0,63}$")
PARAM_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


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
    _require(isinstance(build, list) and build
             and all(isinstance(item, str) and item for item in build),
             "%s: build must be a non-empty list of strings" % path)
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


def suite_budget(module, suite):
    return module.get("suite_budgets", {}).get(suite, module["budget"])
