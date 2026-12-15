import importlib.util
import os
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "evidence", os.path.join(ROOT, "cvdeploy", "evidence.py")
)
evidence = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(evidence)


class SafeTextTest(unittest.TestCase):
    def test_operators_become_spaces(self):
        self.assertEqual(evidence.safe_text("errno=5 during open"), "errno 5 during open")

    def test_paths_urls_addresses_and_hashes_are_dropped(self):
        for raw in (
            "open /workspace/target/x failed",
            "see https://example.invalid/run",
            "peer 10.0.0.7 reset",
            "sha256:abcd",
            "commit deadbeef1",
        ):
            self.assertEqual(evidence.safe_text(raw), "", raw)

    def test_a_mount_under_an_unlisted_root_is_still_a_path(self):
        # The lane invents mount names, so a path cannot be recognised by its
        # first segment alone, and runltp prints it inside a call.
        for raw in ("chown(/nvme1/acl01XYZ) failed", "open /curvine-data/x failed"):
            self.assertEqual(evidence.safe_text(raw), "", raw)

    def test_a_unit_slash_is_not_a_path(self):
        self.assertEqual(evidence.safe_text("throughput under 10 GiB/s"),
                         "throughput under 10 GiB/s")

    def test_truncation_never_leaves_a_dangling_clause(self):
        text = evidence.safe_text(
            "journal replay mismatch on the snapshot marker (restored twelve entries "
            "before the follower aborted the recovery", 80)
        self.assertLessEqual(len(text), 80)
        self.assertNotIn("(", text)
        self.assertFalse(text.endswith(" the"))

    def test_long_text_is_truncated_at_a_word(self):
        text = evidence.safe_text("alpha beta " * 20, 40)
        self.assertLessEqual(len(text), 40)
        self.assertFalse(text.endswith(" "))

    def test_empty_input_is_empty(self):
        self.assertEqual(evidence.safe_text(None), "")
        self.assertEqual(evidence.safe_text("   "), "")


class LtpParseTest(unittest.TestCase):
    def parse(self, text, return_code=0):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "run.log")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
            return evidence.parse_ltp_cases(path, return_code, "suite")

    def test_stat_codes(self):
        cases = self.parse(
            "startup='now'\n"
            "tag=a stat=0 core=no\n"
            "tag=b stat=32 core=no\n"
            "tag=c stat=2 core=no\n"
        )
        self.assertEqual(cases["a"][0], "PASSED")
        self.assertEqual(cases["b"][0], "SKIPPED")
        self.assertEqual(cases["c"][0], "FAILED")

    def test_last_startup_block_wins(self):
        cases = self.parse(
            "startup='old'\ntag=a stat=1 core=no\n"
            "startup='new'\ntag=a stat=0 core=no\n"
        )
        self.assertEqual(cases["a"][0], "PASSED")

    def test_empty_log_uses_return_code(self):
        self.assertEqual(self.parse("", 0)["suite"][0], "PASSED")
        self.assertEqual(self.parse("", 1)["suite"][0], "FAILED")

    def test_the_output_block_is_the_detail(self):
        cases = self.parse(
            "startup='now'\n"
            "<<<test_start>>>\n"
            "tag=mmap06 stime=1796695120\n"
            'cmdline="/opt/ltp/testcases/bin/mmap06"\n'
            "analysis=exit\n"
            "<<<test_output>>>\n"
            "mmap06       1  TINFO  :  Using /mnt/curvine/ltp-ABC as tmpdir\n"
            "mmap06       1  TFAIL  :  mmap06.c:120: mmap() failed, errno 12\n"
            "tag=mmap06 stime=1796695120 dur=0 exit=exited stat=1 core=no cu=5 cs=12\n"
            "<<<test_end>>>\n"
        )
        self.assertEqual(cases["mmap06"][0], "FAILED")
        self.assertIn("mmap() failed, errno 12", cases["mmap06"][1])
        self.assertNotIn("/opt/ltp", cases["mmap06"][1])

    def test_tconf_is_a_skip_with_its_own_reason(self):
        cases = self.parse(
            "startup='now'\n<<<test_start>>>\ntag=growfiles01 stime=1\n"
            "<<<test_output>>>\n"
            "growfiles01  1  TCONF  :  growfiles.c:1700: Filesystem does not support XFS\n"
            "tag=growfiles01 stime=1 dur=0 exit=exited stat=32 core=no cu=1 cs=1\n"
            "<<<test_end>>>\n"
        )
        self.assertEqual(cases["growfiles01"][0], "SKIPPED")

    def test_kconfig_tbork_is_a_skip_not_a_failure(self):
        cases = self.parse(
            "startup='now'\n<<<test_start>>>\ntag=acct01 stime=1\n"
            "<<<test_output>>>\n"
            "tst_kconfig.c:71: TINFO: Couldn't locate kernel config!\n"
            "tst_kconfig.c:207: TBROK: Cannot parse kernel .config\n"
            "tag=acct01 stime=1 dur=0 exit=exited stat=2 core=no cu=0 cs=0\n"
            "<<<test_end>>>\n"
        )
        self.assertEqual(cases["acct01"][0], "SKIPPED")
        self.assertIn("kernel .config", cases["acct01"][1])

    def test_tconf_with_warning_is_a_skip_and_warning_alone_passes(self):
        cases = self.parse(
            "startup='now'\n"
            "tag=tconf_warn stat=36 core=no\n"
            "tag=warn_only stat=4 core=no\n"
            "tag=brok stat=2 core=no\n"
        )
        self.assertEqual(cases["tconf_warn"][0], "SKIPPED")
        self.assertEqual(cases["warn_only"][0], "PASSED")
        self.assertEqual(cases["brok"][0], "FAILED")

    def test_missing_test_binary_is_a_skip(self):
        cases = self.parse(
            "startup='now'\n<<<test_start>>>\ntag=listmount04 stime=1\n"
            "<<<test_output>>>\n"
            "tag=listmount04 stime=1 dur=0 exit=exited stat=2 core=no cu=0 cs=0\n"
            "<<<execution_status>>>\n"
            "initiation_status=\"pan: execvp of 'listmount04' (tag listmount04) "
            "failed.  errno:2  No such file or directory\"\n"
            "<<<test_end>>>\n"
        )
        self.assertEqual(cases["listmount04"][0], "SKIPPED")


class KeyErrorTest(unittest.TestCase):
    def test_ltp_reason_is_kept(self):
        self.assertEqual(
            evidence.key_error("mmap06 1 TFAIL : mmap06.c:120: mmap() failed, errno 12"),
            "mmap06 1 TFAIL : mmap06.c:120: mmap() failed, errno 12")

    def test_rust_panic_keeps_the_assertion(self):
        raw = ("thread 'round_trip' (33867) panicked at "
               "crates/common/curvine-proto/tests/proto_pipeline_test.rs:73:5:\n"
               "assertion `left == right` failed\n"
               '  left: "192.168.1.2"\n'
               ' right: "192.0.2.2"\n')
        self.assertEqual(evidence.key_error(raw), "assertion left right failed")

    def test_a_source_path_inside_the_message_is_removed(self):
        self.assertEqual(
            evidence.key_error("Error: NotLeaderMaster( (curvine-master/src/master/x.rs:159)"),
            "Error: NotLeaderMaster")

    def test_a_summary_line_is_not_a_reason(self):
        self.assertEqual(evidence.key_error(
            "tag=access01 stime=1796695120 dur=0 exit=exited stat=1 core=no cu=1 cs=1"), "")

    def test_ltp_setup_noise_does_not_stand_in_for_the_failure(self):
        raw = ("tst_test.c:1842: TINFO: Overall timeout per run is 0h 02m 00s\n"
               "ioctl_pidfd05.c:46: TFAIL: ioctl(pidfd, PIDFD_GET_INFO_SHORT, "
               "info_invalid) expected EINVAL: ENOTTY (25)")
        self.assertTrue(evidence.key_error(raw).startswith("TFAIL"))

    def test_a_daemon_log_tail_never_becomes_the_reason(self):
        raw = ("thread 'failover' (1) panicked at t.rs:258:9:\n"
               "the failover never rejected a write\n"
               "note: run with `RUST_BACKTRACE=1` environment variable\n"
               "daemon 2 log tail:\n"
               "2026/12/13 18:56:15.327 WARN fs_context.rs:499 client session "
               "heartbeat: ERROR: failed to determine\n")
        self.assertEqual(evidence.key_error(raw),
                         "the failover never rejected a write")

    def test_candidates_keep_the_lines_the_rule_skipped(self):
        raw = ("thread 'failover' (1) panicked at t.rs:258:9:\n"
               "the failover never rejected a write\n"
               "writers finished before the kill\n"
               "daemon 2 log tail:\n"
               "2026/12/13 18:56:15.327 WARN client session heartbeat failed\n")
        error, context = evidence.failure_context(raw)
        self.assertEqual(error, "the failover never rejected a write")
        self.assertEqual(context, [
            "the failover never rejected a write",
            "writers finished before the kill",
        ])
        self.assertEqual(evidence.key_error(raw), context[0])

    def test_the_nextest_echo_ends_the_scan(self):
        raw = ("thread 'x' (1) panicked at t.rs:1:1:\n"
               "assertion failed\n"
               "note: run with RUST_BACKTRACE=1\n"
               "                <system-out>\n"
               "running 1 test\n"
               "test test_x ... FAILED\n"
               "failures:\n"
               "    test_x\n"
               "test result: FAILED. 0 passed 1 failed\n"
               "                <system-err>\n")
        error, context = evidence.failure_context(raw)
        self.assertEqual(error, "assertion failed")
        self.assertEqual(context, ["assertion failed"])

    def test_candidates_are_capped_and_deduplicated(self):
        raw = "\n".join(["assertion failed %d" % i for i in range(9)])
        _, context = evidence.failure_context(raw, maximum=3)
        self.assertEqual(len(context), 3)
        self.assertEqual(context[0], "assertion failed 0")


class ExclusionsTest(unittest.TestCase):
    def test_repo_exclusions_are_tag_sets(self):
        tags = evidence.ltp_exclusions(ROOT)
        self.assertIn("gf01", tags)
        self.assertNotIn("#", "".join(tags))

    def test_host_gaps_cover_the_ipv6_and_pidfd_cases_only(self):
        tags = evidence.ltp_exclusions(ROOT)
        for tag in ("landlock08", "recvmsg02", "ioctl_pidfd05", "ioctl_pidfd06"):
            self.assertIn(tag, tags)
        # setxattr03 is a real FUSE capability gap and must stay visible.
        self.assertNotIn("setxattr03", tags)


if __name__ == "__main__":
    unittest.main()
