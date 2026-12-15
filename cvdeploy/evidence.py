"""Evidence text shaping and LTP log parsing shared by the lane writers.

Public reports only publish text matching SAFE_CHARS and the forbidden
URL/path/hash/address filters below. Writers shape the text here, so the report
chain never has to truncate, escape or half-sanitize raw output.
"""

import os
import re

SAFE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .,:()_/-"
)
FORBIDDEN = (
    re.compile(r"://"),
    re.compile(r"sha256:"),
    re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"),
    re.compile(r"(?:^|[\s(\[])/(?!/)[A-Za-z0-9._-]+(?:/|\b)"),
    re.compile(r"\b[0-9a-f]{7,}\b", re.IGNORECASE),
)
STAT_RE = re.compile(r"tag=([^\s]+).*?stat=(\d+)")
TAG_RE = re.compile(r"^tag=(\S+)")
# LTP exit status is a bit set: TFAIL 1, TBROK 2, TWARN 4, TCONF 32 test
# bodies OR their warnings in, so 36 is a TCONF with a warning, not a failure.
FAIL_BITS = 1 | 2
SKIP_BIT = 32
# tst_kconfig TBROKs when it can read neither /proc/config.gz nor
# /boot/config-$(uname -r). That is a hole in the host, not a result about
# curvine, so the case counts as a skip the way TCONF does.
KCONFIG_MISSING = (
    "Couldn't locate kernel config",
    "Cannot parse kernel .config",
)
# runltp reports a test binary the image does not ship as a failed stat.
MISSING_BINARY_RE = re.compile(r"execvp of '([^']+)'")
OUTPUT_START = "<<<test_output>>>"
OUTPUT_END = "<<<test_end>>>"
TEST_START = "<<<test_start>>>"
# runltp prints these between the tag line and the test output; they carry the
# absolute path of the test binary, so they never describe a failure.
LTP_HEADER_RE = re.compile(r"^(?:cmdline|contacts|analysis|confid|generation|tags)=")
PANIC_PREFIX_RE = re.compile(r"^.*?\bpanicked at\s+\S+?:\s*", re.IGNORECASE)
# LTP also prints "file.c:123: TFAIL: ..." with a bare colon after the line,
# which must go too or the noise check sees ": TINFO" instead of TINFO.
LOCATION_RE = re.compile(r"^[A-Za-z0-9_.\-]+\.(?:c|h|rs|py):\d+(?::\d+)?\.?:?\s*")
# A crate path inside a message (curvine-master/src/master.rs:159) is not an
# absolute path, so no FORBIDDEN rule catches it; it still maps the checkout.
SOURCE_PATH_RE = re.compile(
    r"\b[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+\.\w+:\d+(?::\d+)?")
# A source path removed from `Error( (path) )` leaves a space-only group, while
# `mmap()` has no whitespace inside and must survive.
EMPTY_SPACED_PARENS_RE = re.compile(r"\(\s+\)")
TRAILING_TIDY_RE = re.compile(r"[\s,;:]+$")
TRAILING_STOPWORD_RE = re.compile(
    r"(?:\s+(?:a|an|the|and|or|of|to|in|for|on|at|by|with|is|are|that|will))+$",
    re.IGNORECASE,
)
METRIC_RE = re.compile(r"\b(?:tag|stime|dur|exit|stat|core|cu|cs|conf|pid)=")
# LTP prints TINFO/TPASS lines that mention timeout or failed while describing
# setup; they explain nothing about the failure.
NOISE_RE = re.compile(
    r"^(?:left|right|note|location|version|stack backtrace|running \d+ tests?"
    r"|system-out|system-err|----|failure message|TINFO\b|TPASS\b)",
    re.IGNORECASE,
)
HINT_RE = re.compile(
    r"TFAIL|TBROK|TWARN|TERR|panick|assert|fail|error|denied|refused|timeout|mismatch",
    re.IGNORECASE,
)
# A Rust test panic can append daemon log tails; their WARN/ERROR lines are
# context, not the reason, and a timestamped line is unpublishable anyway.
DAEMON_TAIL_RE = re.compile(r"^daemon\s+\d+\s+log tail:")
# nextest appends its console echo ("<system-out>", "test <name> ... FAILED",
# "failures:", "test result:") to a panic body; those lines repeat the
# verdict, not a cause. The tag arrives unescaped from the junit failure body.
TEST_ECHO_RE = re.compile(
    r"^(?:<?system-(?:out|err)>?|test\s+\S.*\.\.\.\s+(?:FAILED|ok|ignored)\b"
    r"|failures:\s*$|test result:)")
MIN_KEY_ERROR = 8
# The agent that attributes failures sees the alternates the rule skipped, so
# a log with several plausible sentences is not reduced to one guess.
MAX_CONTEXT = 5


def _drop_unbalanced(text):
    """Cut back to the last balanced clause.

    A log line cut at the length limit, or stripped of the source path inside a
    parenthesised argument, ends with an opening bracket that reads as damage.
    """
    text = TRAILING_TIDY_RE.sub("", text)
    while text.count("(") > text.count(")"):
        cut = text.rfind("(")
        text = TRAILING_TIDY_RE.sub("", text[:cut])
    return text


def safe_text(value, limit=80):
    """Return publishable text, or an empty string when nothing survives."""
    text = "".join(char if char in SAFE_CHARS else " " for char in str(value or ""))
    text = " ".join(text.split())
    if not text or any(pattern.search(text) for pattern in FORBIDDEN):
        return ""
    if len(text) > limit:
        cut = text.rfind(" ", limit // 2, limit)
        text = text[:cut] if cut > 0 else text[:limit]
        # A cut that lands on "the" reads as a broken sentence in the report.
        text = TRAILING_STOPWORD_RE.sub("", _drop_unbalanced(text))
    return text


def failure_context(value, limit=80, maximum=MAX_CONTEXT):
    """Return (key_error, ranked candidates) for a failure log.

    Every line goes through the same stripping and whitelist key_error uses.
    Hint-bearing lines (panic, assert, TFAIL, refused, ...) rank first, the
    rest keep log order; the head is what the report publishes. Writing the
    whole list to the suite directory lets an analysis agent see the lines
    the rule skipped instead of trusting one guess. A daemon log tail (or
    nextest's console echo of the verdict) ends the scan: everything below
    it repeats the outcome or is context the report must not quote.
    """
    hints, rest, seen = [], [], set()
    for raw in str(value or "").splitlines():
        if DAEMON_TAIL_RE.match(raw.strip()) or TEST_ECHO_RE.match(raw.strip()):
            break
        line = SOURCE_PATH_RE.sub(" ", METRIC_RE.sub(" ",
            PANIC_PREFIX_RE.sub(" ", LOCATION_RE.sub("", raw))))
        while True:
            stripped = EMPTY_SPACED_PARENS_RE.sub("", line)
            if stripped == line:
                break
            line = stripped
        line = _drop_unbalanced(line)
        if NOISE_RE.match(line.strip()):
            continue
        candidate = safe_text(line, limit)
        if not candidate or len(candidate) < MIN_KEY_ERROR or candidate in seen:
            continue
        seen.add(candidate)
        (hints if HINT_RE.search(raw) else rest).append(candidate)
    ranked = (hints + rest)[:maximum]
    return (ranked[0] if ranked else ""), ranked


def key_error(value, limit=80):
    """Return the sentence that explains a failure, or an empty string.

    runltp puts the reason in its own output block and prefixes it with the
    source file; a Rust panic prefixes it with the thread name, the pid and a
    workspace path. Those prefixes are exactly what a public report may not
    quote, so the reason is read out of the line rather than passed through as
    a whole log record.
    """
    return failure_context(value, limit, 1)[0]


def slug(value):
    text = re.sub(r"[^a-z0-9._-]+", "-", str(value or "").lower()).strip("-._")
    return text or "suite"


def ltp_exclusions(cvtest_root):
    """Return the LTP tags removed by suites/ltp/exclusions/*.txt."""
    tags = set()
    directory = os.path.join(str(cvtest_root), "suites", "ltp", "exclusions")
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return tags
    for name in names:
        if not name.endswith(".txt"):
            continue
        try:
            with open(os.path.join(directory, name), "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    tags.add(line.split()[0])
        except OSError:
            continue
    return tags


def parse_ltp_cases(log_path, return_code, fallback):
    """Parse runltp's log into {tag: (status, detail)}.

    runltp writes the test's own exit status into stat: the TFAIL and TBROK
    bits fail, TCONF (alone or with a warning) skips, and a warning alone
    passes. A TBROK from tst_kconfig that could not read the kernel config and
    an execvp of a binary the image does not ship are skips too. Only the last
    startup= block counts so a repeated tag keeps its latest result. The
    detail is the test's own output block when the log carries one: the
    summary line only holds counters, and the reason for a failure is printed
    inside the block.
    """
    cases = {}
    try:
        with open(str(log_path), "r", encoding="utf-8", errors="ignore") as handle:
            lines = handle.read().splitlines()
    except OSError:
        lines = []
    start = 0
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].strip().startswith("startup="):
            start = index + 1
            break
    tag = None
    output = []
    for line in lines[start:]:
        text = line.strip()
        if text.startswith(TEST_START) or text.startswith(OUTPUT_END):
            tag, output = None, []
            continue
        if text == OUTPUT_START:
            output = []
            continue
        match = STAT_RE.search(line)
        if match:
            stat = int(match.group(2))
            detail = "\n".join(output).strip() or text
            if stat & FAIL_BITS:
                if any(marker in detail for marker in KCONFIG_MISSING):
                    status = "SKIPPED"
                else:
                    status = "FAILED"
            elif stat & SKIP_BIT:
                status = "SKIPPED"
            else:
                # 0, or TWARN only: LTP counts a warning as a pass.
                status = "PASSED"
            cases[match.group(1)] = (status, detail)
            output = []
            continue
        tag_match = TAG_RE.match(line)
        if tag_match:
            tag, output = tag_match.group(1), []
            continue
        if tag is None or LTP_HEADER_RE.match(text):
            continue
        output.append(text)
    # An image without the test binary fails at execvp; that is a gap in the
    # image, not a result, so it skips like a TCONF.
    for name in MISSING_BINARY_RE.findall("\n".join(lines)):
        status, detail = cases.get(name, ("FAILED", ""))
        if status == "FAILED":
            cases[name] = ("SKIPPED", detail or "test binary missing from the image")
    if not cases:
        cases[fallback] = ("PASSED" if return_code == 0 else "FAILED", "no test cases in log")
    return cases
