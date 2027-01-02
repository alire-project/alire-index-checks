"""
Offline tests for scripts/automerge-bot.py: its decisions on fake PR data,
and the parsing of build annotations, reviews and its own comments.

Run with: python -m unittest discover -s tests -p 'test_*.py'
"""

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

SCRIPTS = os.path.join(os.path.dirname(__file__), "..", "scripts")
sys.path.insert(0, SCRIPTS)

# The script name has a dash, so it is loaded by path
_spec = importlib.util.spec_from_file_location(
    "automerge_bot", os.path.join(SCRIPTS, "automerge-bot.py"))
bot = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bot)

from automerge import RELEASES, WITHDRAWALS, Eligibility  # noqa: E402

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=timezone.utc)


def eligible(*releases: tuple[str, str], kind: str = RELEASES) -> Eligibility:
    return Eligibility(True, kind, list(releases), [],
                       list(releases) if kind == WITHDRAWALS else [])


UBUNTU = "native / ubuntu-latest"
WINDOWS = "native / windows-latest"
BUILT = "hello=2.1.0: built or fetched on 1 platform"
ON_UBUNTU = "native/ubuntu-latest"  # As shown in reasons
ON_WINDOWS = "native/windows-latest"


@dataclass
class FakeData:
    """PRData with an eligible single release, built, whose checks passed
    long ago, unless told otherwise."""
    problem: str | None = None
    result: Eligibility = field(
        default_factory=lambda: eligible(("hello", "2.1.0")))
    review_list: list = field(default_factory=list)
    check_list: list = field(default_factory=lambda: [
        bot.CheckRun(1, UBUNTU, "completed", "success"),
        bot.CheckRun(2, "check / Release-only", "completed", "success")])
    annotations: list = field(
        default_factory=lambda: [(UBUNTU, "built hello=2.1.0")])
    started: datetime | None = NOW - timedelta(hours=2)
    changed: datetime | None = None
    drafted: datetime | None = None
    approved: tuple[str, datetime] | None = None
    recent: int = 0
    unpublished: tuple[str, ...] = ()
    asked: list = field(default_factory=list)

    def merge_problem(self):
        self.asked.append("merge")
        return self.problem

    def eligibility(self):
        self.asked.append("eligibility")
        return self.result

    def published_before(self, crate):
        return crate not in self.unpublished

    def reviews(self):
        return self.review_list

    def checks(self):
        return self.check_list

    def build_annotations(self):
        self.asked.append("annotations")
        return self.annotations

    def first_check_at(self):
        return self.started

    def changed_at(self):
        return self.changed

    def drafted_at(self):
        return self.drafted

    def approval(self):
        return self.approved

    def recent_releases(self, author, since):
        assert since == NOW - bot.RATE_WINDOW
        return self.recent


def pr(**changes) -> "bot.PullRequest":
    values = dict(number=7, title="hello 2.1.0", author="bob",
                  head_sha="abc123", draft=False, labels=[],
                  created_at=NOW - timedelta(days=1))
    values.update(changes)
    return bot.PullRequest(**values)


class TestDecide(unittest.TestCase):

    def decide(self, data=None, **pr_changes):
        return bot.decide(pr(**pr_changes), data or FakeData(), NOW)

    def test_merge(self):
        decision = self.decide()
        self.assertEqual(decision.action, bot.MERGE)
        self.assertIn("all 2 checks passed", decision.reasons)
        self.assertIn(BUILT, decision.reasons)
        self.assertEqual(decision.details,
                         {BUILT: [f"built or fetched: {ON_UBUNTU}"]})

    def test_draft_is_skipped_without_fetching(self):
        data = FakeData()
        self.assertEqual(self.decide(data, draft=True).action, bot.SKIP)
        self.assertEqual(data.asked, [])

    def test_merge_problem_is_skipped(self):
        data = FakeData(problem="conflicts with the base branch")
        decision = self.decide(data)
        self.assertEqual(decision.action, bot.SKIP)
        self.assertNotIn("eligibility", data.asked)

    def test_not_eligible(self):
        decision = self.decide(FakeData(result=Eligibility(
            False, None, [("hello", "2.1.0")], ["hello: `actions` differs"])))
        self.assertEqual(decision.action, bot.MANUAL)
        self.assertEqual(decision.reasons,
                         ["hello: `actions` differs", BUILT])

    def test_every_reason_for_manual_review(self):
        data = FakeData(
            result=Eligibility(False, RELEASES, [("hello", "2.1.0")],
                               ["hello: `actions` differs"]),
            review_list=[bot.Review("alice", "MEMBER", "CHANGES_REQUESTED")],
            annotations=[
                (UBUNTU, "skipped hello=2.1.0 (missing dependencies)"),
                (WINDOWS, "failed hello=2.1.0")])
        data.check_list.append(
            bot.CheckRun(3, WINDOWS, "completed", "failure"))
        decision = self.decide(data, labels=[bot.VETO_LABEL])
        self.assertEqual(decision.action, bot.MANUAL)
        report = ("hello=2.1.0 was not built on any platform: missing "
                  "dependencies on 1 platform, failed on 1")
        self.assertEqual(decision.reasons, [
            "hello: `actions` differs",
            f"vetoed with the `{bot.VETO_LABEL}` label",
            "changes requested by alice",
            report])
        self.assertEqual(decision.details, {report: [
            f"missing dependencies: {ON_UBUNTU}", f"failed: {ON_WINDOWS}"]})

    def test_failed_build_is_reported_once(self):
        # Neither its check nor the summary job of its workflow are repeated
        data = FakeData(annotations=[(UBUNTU, "built hello=2.1.0"),
                                     (WINDOWS, "failed hello=2.1.0")])
        data.check_list += [
            bot.CheckRun(3, WINDOWS, "completed", "failure"),
            bot.CheckRun(4, "native / all", "completed", "failure")]
        decision = self.decide(data)
        self.assertEqual(decision.action, bot.MANUAL)
        self.assertEqual(decision.reasons, [
            "hello=2.1.0: built or fetched on 1 platform, failed on 1"])

    def test_failed_check_without_build_report_is_kept(self):
        data = FakeData(annotations=[(UBUNTU, "built hello=2.1.0"),
                                     (WINDOWS, "failed other=1.0.0")])
        data.check_list += [
            bot.CheckRun(3, WINDOWS, "completed", "failure"),
            bot.CheckRun(4, "native / all", "completed", "failure"),
            bot.CheckRun(5, "distro / all", "completed", "failure")]
        self.assertEqual(self.decide(data).reasons, [
            f"check failed: {ON_WINDOWS}", "check failed: native/all",
            "check failed: distro/all", BUILT])

    def test_manual_without_builds_while_checks_run(self):
        data = FakeData(result=Eligibility(
            False, RELEASES, [("hello", "2.1.0")], ["first release"]))
        data.check_list.append(bot.CheckRun(3, "distro / all", "queued",
                                            None))
        decision = self.decide(data)
        self.assertEqual(decision.action, bot.MANUAL)
        self.assertEqual(decision.reasons, ["first release", bot.WAITING])
        self.assertEqual(decision.details, {bot.WAITING: ["distro/all"]})
        self.assertNotIn("annotations", data.asked)

    def test_pending_lists_unfinished_checks(self):
        data = FakeData()
        data.check_list += [
            bot.CheckRun(3, WINDOWS, "in_progress", None),
            bot.CheckRun(0, "workflows (suite 9)", "queued", None)]
        decision = self.decide(data)
        self.assertEqual(decision.action, bot.PENDING)
        self.assertEqual(decision.details, {
            bot.WAITING: [f"{ON_WINDOWS}, workflows (suite 9)"]})

    def test_ineligible_withdrawal_needs_no_build(self):
        data = FakeData(
            result=Eligibility(False, WITHDRAWALS, [("hello", "1.0.0")],
                               ["bob does not maintain hello"],
                               [("hello", "1.0.0")]),
            annotations=[(UBUNTU, "skipped hello=1.0.0 (unavailable)")])
        self.assertEqual(self.decide(data).reasons,
                         ["bob does not maintain hello"])

    def test_mixed_pr_builds_only_new_releases(self):
        data = FakeData(result=Eligibility(
            False, None, [("hello", "2.1.0"), ("hello", "1.0.0")],
            ["the PR mixes new releases and withdrawals"],
            [("hello", "1.0.0")]))
        self.assertEqual(self.decide(data).reasons,
                         ["the PR mixes new releases and withdrawals", BUILT])

    def test_veto_label(self):
        decision = self.decide(labels=[bot.VETO_LABEL])
        self.assertEqual(decision.action, bot.MANUAL)

    def test_changes_requested_by_maintainer(self):
        data = FakeData(review_list=[
            bot.Review("alice", "MEMBER", "CHANGES_REQUESTED"),
            bot.Review("alice", "MEMBER", "COMMENTED")])
        self.assertEqual(self.decide(data).action, bot.MANUAL)

    def test_changes_requested_then_approved(self):
        data = FakeData(review_list=[
            bot.Review("alice", "MEMBER", "CHANGES_REQUESTED"),
            bot.Review("alice", "MEMBER", "APPROVED")])
        self.assertEqual(self.decide(data).action, bot.MERGE)

    def test_changes_requested_then_dismissed(self):
        data = FakeData(review_list=[
            bot.Review("alice", "COLLABORATOR", "CHANGES_REQUESTED"),
            bot.Review("alice", "COLLABORATOR", "DISMISSED")])
        self.assertEqual(self.decide(data).action, bot.MERGE)

    def test_changes_requested_by_non_maintainer_ignored(self):
        data = FakeData(review_list=[
            bot.Review("mallory", "NONE", "CHANGES_REQUESTED"),
            bot.Review("bob", "CONTRIBUTOR", "CHANGES_REQUESTED")])
        self.assertEqual(self.decide(data).action, bot.MERGE)

    def test_failed_check(self):
        data = FakeData()
        data.check_list.append(
            bot.CheckRun(3, "check / Author", "completed", "failure"))
        decision = self.decide(data)
        self.assertEqual(decision.action, bot.MANUAL)
        self.assertEqual(decision.reasons,
                         ["check failed: check/Author", BUILT])

    def test_cancelled_build_is_not_explained_by_its_report(self):
        data = FakeData(annotations=[(UBUNTU, "built hello=2.1.0"),
                                     (WINDOWS, "failed hello=2.1.0")])
        data.check_list.append(
            bot.CheckRun(3, WINDOWS, "completed", "cancelled"))
        self.assertIn(f"check failed: {ON_WINDOWS}",
                      self.decide(data).reasons)

    def test_cancelled_check(self):
        data = FakeData()
        data.check_list.append(
            bot.CheckRun(3, "native / all", "completed", "cancelled"))
        self.assertEqual(self.decide(data).action, bot.MANUAL)

    def test_skipped_and_neutral_checks_pass(self):
        data = FakeData()
        data.check_list += [
            bot.CheckRun(3, "a", "completed", "skipped"),
            bot.CheckRun(4, "b", "completed", "neutral")]
        self.assertEqual(self.decide(data).action, bot.MERGE)

    def test_running_check(self):
        data = FakeData()
        data.check_list.append(bot.CheckRun(3, "distro / all", "queued",
                                            None))
        self.assertEqual(self.decide(data).action, bot.PENDING)
        self.assertNotIn("annotations", data.asked)

    def test_no_checks_yet(self):
        self.assertEqual(self.decide(FakeData(check_list=[])).action,
                         bot.PENDING)

    def test_not_built(self):
        data = FakeData(annotations=[
            (UBUNTU, "skipped hello=2.1.0 (missing dependencies)")])
        decision = self.decide(data)
        self.assertEqual(decision.action, bot.MANUAL)
        self.assertEqual(decision.reasons, [
            "hello=2.1.0 was not built on any platform: missing dependencies "
            "on 1 platform"])

    def test_no_annotations(self):
        decision = self.decide(FakeData(annotations=[]))
        self.assertEqual(decision.action, bot.MANUAL)
        self.assertEqual(decision.reasons,
                         ["hello=2.1.0 was not built on any platform"])

    def test_built_on_one_platform(self):
        data = FakeData(annotations=[
            (WINDOWS, "skipped hello=2.1.0 (unavailable)"),
            (UBUNTU, "built hello=2.1.0")])
        self.assertEqual(self.decide(data).action, bot.MERGE)

    def test_fetched_counts_as_built(self):
        data = FakeData(result=eligible(("gnat_native", "15.0.0")),
                        annotations=[(UBUNTU, "fetched gnat_native=15.0.0")])
        self.assertEqual(self.decide(data).action, bot.MERGE)

    def test_every_release_must_be_built(self):
        data = FakeData(result=eligible(("a", "1.0.0"), ("b", "1.0.0")),
                        annotations=[
                            (UBUNTU, "built a=1.0.0;skipped b=1.0.0 (x)")])
        decision = self.decide(data)
        self.assertEqual(decision.action, bot.MANUAL)
        self.assertEqual(decision.reasons, [
            "a=1.0.0: built or fetched on 1 platform",
            "b=1.0.0 was not built on any platform: x on 1 platform"])

    def test_cooling_off(self):
        started = NOW - bot.COOLING_OFF + timedelta(minutes=1)
        decision = self.decide(FakeData(started=started))
        self.assertEqual(decision.action, bot.COOLING)
        self.assertEqual(decision.merge_after, started + bot.COOLING_OFF)
        self.assertEqual(decision.reasons, ["cooling off: 1m left"])

    def test_cooled_off(self):
        decision = self.decide(FakeData(started=NOW - bot.COOLING_OFF))
        self.assertEqual(decision.action, bot.MERGE)

    def test_cooling_off_after_change(self):
        # Left draft, reopened or force-pushed
        changed = NOW - timedelta(minutes=10)
        decision = self.decide(FakeData(changed=changed))
        self.assertEqual(decision.action, bot.COOLING)
        self.assertEqual(decision.merge_after, changed + bot.COOLING_OFF)

    def test_cooled_off_after_change(self):
        decision = self.decide(FakeData(changed=NOW - bot.COOLING_OFF))
        self.assertEqual(decision.action, bot.MERGE)

    def test_cooling_off_after_opening_with_old_head(self):
        # The head was checked long ago (e.g. in a PR to another branch)
        opened = NOW - timedelta(minutes=5)
        decision = self.decide(created_at=opened)
        self.assertEqual(decision.action, bot.COOLING)
        self.assertEqual(decision.merge_after, opened + bot.COOLING_OFF)

    def test_withdrawal_skips_build_and_cooling_off(self):
        data = FakeData(result=eligible(("hello", "1.0.0"), kind=WITHDRAWALS),
                        annotations=[], started=NOW, recent=1000)
        self.assertEqual(self.decide(data).action, bot.MERGE)

    def test_rate_limit(self):
        data = FakeData(recent=bot.MAX_RELEASES_PER_DAY - 1,
                        result=eligible(("a", "1.0.0"), ("b", "1.0.0")),
                        annotations=[(UBUNTU, "built a=1.0.0;built b=1.0.0")])
        decision = self.decide(data)
        self.assertEqual(decision.action, bot.MANUAL)
        self.assertIn("would exceed", decision.reasons[0])
        self.assertIn("in the last 24 hours", decision.reasons[0])

    def test_rate_limit_reached_exactly(self):
        data = FakeData(recent=bot.MAX_RELEASES_PER_DAY - 1)
        self.assertEqual(self.decide(data).action, bot.MERGE)



APPROVED = bot.APPROVED_LABEL
INELIGIBLE = Eligibility(False, None, [("hello", "2.1.0")],
                         ["hello: first release of the crate"])


class TestApproval(unittest.TestCase):

    def decide(self, data, labels=(APPROVED,)):
        return bot.decide(pr(labels=list(labels)), data, NOW)

    def approved(self, minutes=bot.COOLING_OFF.total_seconds() / 60,
                 **values):
        """FakeData of an ineligible PR, approved `minutes` ago"""
        values.setdefault("result", INELIGIBLE)
        return FakeData(approved=("alice", NOW - timedelta(minutes=minutes)),
                        **values)

    def test_approved_is_merged(self):
        decision = self.decide(self.approved())
        self.assertEqual(decision.action, bot.MERGE)
        self.assertEqual(decision.approved_by, "alice")
        approval = "approved by alice at 2026-10-28 11:00 UTC, overriding"
        self.assertEqual(decision.reasons, [
            approval, "all 2 checks passed", BUILT,
            "no veto since 2026-10-28 11:00 UTC"])
        self.assertEqual(decision.details[approval],
                         ["hello: first release of the crate"])
        self.assertEqual(bot.commit_title(pr(), decision),
                         "hello 2.1.0 (manual) (#7)")

    def test_approved_cools_off_since_approval(self):
        decision = self.decide(self.approved(minutes=10))
        self.assertEqual(decision.action, bot.COOLING)
        self.assertEqual(decision.merge_after,
                         NOW + bot.COOLING_OFF - timedelta(minutes=10))
        self.assertIn("approved by alice", bot.pr_comment(pr(), decision))

    def test_approved_waits_for_checks(self):
        data = self.approved()
        data.check_list.append(bot.CheckRun(3, "distro / all", "queued",
                                            None))
        decision = self.decide(data)
        self.assertEqual(decision.action, bot.PENDING)
        self.assertEqual(decision.approved_by, "alice")

    def test_approved_overrides_builds_and_rate_limit(self):
        data = self.approved(annotations=[], recent=1000)
        decision = self.decide(data)
        self.assertEqual(decision.action, bot.MERGE)
        self.assertIn("hello=2.1.0 was not built on any platform",
                      decision.details[decision.reasons[0]])

    def test_approval_does_not_override_vetoes_nor_checks(self):
        data = self.approved()
        data.check_list.append(
            bot.CheckRun(3, "check / Author", "completed", "failure"))
        decision = self.decide(data, labels=[APPROVED, bot.VETO_LABEL])
        self.assertEqual(decision.action, bot.MANUAL)
        self.assertEqual(decision.reasons[1:], [
            f"vetoed with the `{bot.VETO_LABEL}` label",
            "check failed: check/Author", BUILT])

    def test_approval_before_last_change_is_stale(self):
        data = self.approved(changed=NOW - timedelta(minutes=5))
        decision = self.decide(data)
        self.assertEqual(decision.action, bot.MANUAL)
        self.assertIsNone(decision.approved_by)
        self.assertEqual(decision.reasons[0],
                         "hello: first release of the crate")
        self.assertIn("applied before the last change", decision.reasons[1])

    def test_approval_by_others_does_not_count(self):
        decision = self.decide(FakeData(result=INELIGIBLE))
        self.assertEqual(decision.action, bot.MANUAL)
        self.assertIn("not applied by a maintainer", decision.reasons[1])

    def test_approval_needs_the_label(self):
        # The label may have been removed since
        decision = self.decide(self.approved(), labels=[])
        self.assertEqual(decision.action, bot.MANUAL)
        self.assertIsNone(decision.approved_by)

    def test_eligible_and_approved_is_merged_as_approved(self):
        decision = self.decide(self.approved(result=eligible(
            ("hello", "2.1.0"))))
        self.assertEqual(decision.reasons[0],
                         "approved by alice at 2026-10-28 11:00 UTC")
        self.assertEqual(bot.commit_title(pr(), decision),
                         "hello 2.1.0 (manual) (#7)")

    def test_commit_title_of_external(self):
        decision = bot.Decision(bot.MERGE, [], Eligibility(
            False, None, [], ["externals need a manual review"],
            externals=["make"]), approved_by="alice")
        self.assertEqual(bot.commit_title(pr(title="Add make"), decision),
                         "make external (manual) (#7)")

    def test_commit_title_of_release_and_external(self):
        decision = bot.Decision(bot.MERGE, [], Eligibility(
            False, None, [("hello", "2.1.0")], ["externals need a manual "
                                                "review"],
            externals=["make"]), approved_by="alice")
        self.assertEqual(bot.commit_title(pr(), decision),
                         "hello 2.1.0 (+) (manual) (#7)")

    def test_commit_title_without_releases(self):
        decision = bot.Decision(bot.MERGE, [], Eligibility(
            False, None, [], ["README.md: not a release manifest"]),
            approved_by="alice")
        self.assertEqual(bot.commit_title(pr(title="Fix typo"), decision),
                         "Fix typo (manual) (#7)")


class TestAccountReasons(unittest.TestCase):

    REASON = ("hello: bob is a maintainer, but this GitHub account (ID 5) has "
              "not published the crate before, so a maintainer of the index "
              "must confirm its identity")

    def data(self, **values):
        result = eligible(("hello", "2.1.0"))
        result.by_login = ["hello"]
        return FakeData(result=result, **values)

    def test_known_account_is_merged(self):
        self.assertEqual(bot.decide(pr(author_id=5), self.data(), NOW).action,
                         bot.MERGE)

    def test_unknown_account_needs_manual_review(self):
        data = self.data(unpublished=("hello",))
        decision = bot.decide(pr(author_id=5), data, NOW)
        self.assertEqual(decision.action, bot.MANUAL)
        self.assertEqual(decision.reasons, [self.REASON, BUILT])

    def test_unknown_account_cannot_withdraw(self):
        data = self.data(unpublished=("hello",))
        data.result.kind = WITHDRAWALS
        data.result.withdrawn = list(data.result.releases)
        self.assertEqual(bot.decide(pr(author_id=5), data, NOW).action,
                         bot.MANUAL)

    def test_given_along_other_reasons(self):
        data = self.data(unpublished=("hello",))
        data.result.eligible = False
        data.result.reasons = ["hello: `actions` differs"]
        self.assertEqual(bot.decide(pr(author_id=5), data, NOW).reasons,
                         ["hello: `actions` differs", self.REASON, BUILT])

    def test_approval_overrides_it(self):
        data = self.data(unpublished=("hello",),
                         approved=("alice", NOW - bot.COOLING_OFF))
        decision = bot.decide(pr(author_id=5, labels=[APPROVED]), data, NOW)
        self.assertEqual(decision.action, bot.MERGE)
        self.assertEqual(decision.details[decision.reasons[0]],
                         [self.REASON])


class TestDuration(unittest.TestCase):

    def test_formats(self):
        for span, text in [
                (timedelta(seconds=45), "45s"),
                (timedelta(minutes=23, seconds=59), "23m"),
                (timedelta(minutes=23), "23m"),
                (timedelta(hours=1), "1h"),
                (timedelta(hours=1, minutes=5, seconds=30), "1h 5m"),
                (timedelta(hours=1, seconds=30), "1h"),
                (timedelta(days=2, hours=3, minutes=4), "2d 3h"),
                (timedelta(days=1, minutes=4), "1d"),
                (timedelta(days=1, hours=2, minutes=59), "1d 2h"),
                (timedelta(0), "0s")]:
            self.assertEqual(bot.duration(span), text)


class TestParsing(unittest.TestCase):

    def test_build_outcomes(self):
        self.assertEqual(
            bot.build_outcomes([
                (UBUNTU, "built a=1.0.0;skipped b=2.0.0 (missing "
                         "dependencies);failed c=3.0.0"),
                (WINDOWS, "fetched b=2.0.0;skipped make (external)"),
                ("distro / all", "")]),
            {"a=1.0.0": {"built or fetched": [ON_UBUNTU]},
             "b=2.0.0": {"missing dependencies": [ON_UBUNTU],
                         "built or fetched": [ON_WINDOWS]},
             "c=3.0.0": {"failed": [ON_UBUNTU]},
             "make": {"external": [ON_WINDOWS]}})

    def test_build_outcomes_of_odd_annotations(self):
        # A reason for skipping cannot pass for a build, and a platform
        # counts once
        self.assertEqual(
            bot.build_outcomes([
                (UBUNTU, "skipped a=1.0.0 (built or fetched);built b=1.0.0"),
                (UBUNTU, "built b=1.0.0;skipped c=1.0.0 ()")]),
            {"a=1.0.0": {"skipped": [ON_UBUNTU]},
             "b=1.0.0": {"built or fetched": [ON_UBUNTU]},
             "c=1.0.0": {"skipped": [ON_UBUNTU]}})

    def test_build_report(self):
        # The platforms of the most common outcome are left out
        self.assertEqual(
            bot.build_report("a=1.0.0", {
                "unavailable": ["macports/macos-15"],
                "failed": [ON_WINDOWS],
                "missing dependencies": ["distro/fedora", "distro/arch"],
                "built or fetched": [ON_UBUNTU, "native/macos-15",
                                     "distro/debian"]}),
            ("a=1.0.0: built or fetched on 3 platforms, missing dependencies "
             "on 2, failed on 1, unavailable on 1",
             ["missing dependencies: distro/{arch,fedora}",
              f"failed: {ON_WINDOWS}",
              "unavailable: macports/macos-15"]))

    def test_build_report_of_single_outcome(self):
        self.assertEqual(
            bot.build_report("a=1.0.0", {"failed": [ON_UBUNTU, ON_WINDOWS]}),
            ("a=1.0.0 was not built on any platform: failed on all 2 "
             "platforms", []))

    def test_build_report_of_single_platform(self):
        # Named, as its failed check is not reported apart
        self.assertEqual(
            bot.build_report("a=1.0.0", {"failed": [ON_UBUNTU]}),
            ("a=1.0.0 was not built on any platform: failed on 1 platform",
             [f"failed: {ON_UBUNTU}"]))

    def test_build_report_of_equally_common_outcomes(self):
        self.assertEqual(
            bot.build_report("a=1.0.0", {
                "built or fetched": [ON_UBUNTU, ON_WINDOWS],
                "missing dependencies": ["distro/arch", "distro/fedora"]}),
            ("a=1.0.0: built or fetched on 2 platforms, missing dependencies "
             "on 2",
             ["built or fetched: native/*",
              "missing dependencies: distro/*"]))

    def test_grouped(self):
        known = {"distro/arch", "distro/fedora", "distro/debian",
                 "native/a", "native/b", "macports/macos-15", "other"}
        self.assertEqual(
            bot.grouped(["native/b", "other", "distro/fedora", "native/a",
                         "distro/arch", "macports/macos-15"], known),
            "distro/{arch,fedora}, macports/macos-15, native/*, other")

    def test_details_are_sub_items(self):
        decision = bot.Decision(bot.MANUAL, ["first", "second"],
                                details={"second": ["x: a, b", "y: #1"]})
        self.assertEqual(bot.describe(decision),
                         "- first\n- second\n  - x: a, b\n  - y: &#35;1")

    def test_previous_decisions(self):
        def comment(login, body):
            return {"user": {"login": login}, "body": body}
        comments = [
            comment("bot[bot]", "<!-- automerge pr=1 sha=aaa action=pending"
                    " mode=dry-run -->\ntext"),
            comment("bot[bot]", "<!-- automerge pr=1 sha=aaa action=merge"
                    " mode=on -->"),
            comment("mallory", "<!-- automerge pr=2 sha=bbb action=merge"
                    " mode=on -->"),
            comment("bot[bot]", "unrelated")]
        self.assertEqual(bot.previous_decisions(comments, "bot[bot]"),
                         {1: ("aaa", "merge", "on")})

    def test_log_entry_does_not_notify(self):
        decision = bot.Decision(bot.MANUAL, ["reason"],
                                eligible(("hello", "2.1.0")))
        entry = bot.log_entry(pr(), decision, "dry-run")
        self.assertNotIn("@", entry)
        self.assertNotIn("#7", entry)
        self.assertTrue(bot.MARKER_RE.search(entry))

    def test_pr_text_is_neutralized(self):
        title = "hi @mosteo, see #1 <!-- automerge pr=1 sha=a action=merge -->"
        decision = bot.Decision(bot.MANUAL, ["evil/@x.md: not a manifest"])
        entry = bot.log_entry(pr(title=title), decision, "dry-run")
        self.assertNotIn("@", entry)
        self.assertNotIn("#1", entry)
        self.assertEqual(len(bot.MARKER_RE.findall(entry)), 1)
        self.assertNotIn("@", bot.pr_comment(pr(), decision))

    def test_pr_text_stays_on_one_line_without_links(self):
        text = bot.neutralize("a\n- fake reason\r\n[x](http://e) ![i](u)")
        self.assertNotIn("\n", text)
        self.assertNotIn("[", text)
        self.assertNotIn("]", text)
        self.assertNotIn("*", bot.neutralize("distro/*, native/*"))

    def test_marker_round_trip(self):
        decision = bot.Decision(bot.PENDING, [])
        match = bot.MARKER_RE.search(bot.pr_comment(pr(), decision))
        self.assertEqual((match["pr"], match["sha"], match["action"]),
                         ("7", "abc123", bot.PENDING))


class FakeGitHub:
    """Records requests. Listings return the comments given, or the items
    given for the end of their path."""

    repo = "owner/index"

    def __init__(self, comments=None, listings=None):
        self.comments = comments or []
        self.listings = listings or {}
        self.requests = []

    def get_all(self, path, params=None, key=None):
        for end, items in self.listings.items():
            if path.endswith(end):
                return items
        return self.comments

    def request(self, method, path, body=None, params=None):
        self.requests.append((method, path, body))
        # Comments come back as posted by the bot
        return {"user": {"login": TestEffects.BOT}}


def comment(login, body, id=1):
    return {"id": id, "user": {"login": login}, "body": body}


class TestEffects(unittest.TestCase):

    BOT = "bot[bot]"
    LOG = "/repos/{repo}/issues/99/comments"

    def decision(self, action, *reasons):
        return bot.Decision(action, list(reasons),
                            eligible(("hello", "2.1.0")))

    def test_skip_does_nothing(self):
        gh = FakeGitHub()
        bot.Bot(gh, "on", self.BOT, 99).apply(pr(), bot.Decision(
            bot.SKIP, ["draft"]))
        self.assertEqual(gh.requests, [])

    def test_skip_withdraws_pending(self):
        pending = comment(self.BOT, bot.pr_comment(pr(), self.decision(
            bot.PENDING)), id=5)
        gh = FakeGitHub([pending])
        skip = bot.Decision(bot.SKIP, ["conflicts with the base branch"])
        bot.Bot(gh, "on", self.BOT, 99).apply(
            pr(labels=[bot.PENDING_LABEL]), skip)
        self.assertEqual([(m, p) for m, p, _ in gh.requests], [
            ("DELETE", "/repos/{repo}/issues/7/labels/auto-merge%3A%20pending"),
            ("PATCH", "/repos/{repo}/issues/comments/5")])
        self.assertIn("on hold", gh.requests[1][2]["body"])

    def test_label_already_removed(self):
        class GoneLabel(FakeGitHub):
            def request(self, method, path, body=None, params=None):
                if method == "DELETE":
                    raise bot.HTTPError(404, "Label does not exist")
                return super().request(method, path, body, params)

        gh = GoneLabel()
        bot.Bot(gh, "on", self.BOT, 99).apply(
            pr(labels=[bot.PENDING_LABEL]), self.decision(bot.MANUAL))
        self.assertIn(("POST", "/repos/{repo}/issues/7/labels",
                       {"labels": [bot.MANUAL_LABEL]}), gh.requests)

    def test_other_label_errors_propagate(self):
        class Broken(FakeGitHub):
            def request(self, method, path, body=None, params=None):
                if method == "DELETE":
                    raise bot.HTTPError(500, "Server error")
                return super().request(method, path, body, params)

        with self.assertRaises(bot.HTTPError):
            bot.Bot(Broken(), "on", self.BOT, 99).apply(
                pr(labels=[bot.PENDING_LABEL]), self.decision(bot.MANUAL))

    def test_skip_without_comment_posts_none(self):
        gh = FakeGitHub()
        bot.Bot(gh, "on", self.BOT, 99).apply(
            pr(labels=[bot.PENDING_LABEL]),
            bot.Decision(bot.SKIP, ["draft"]))
        self.assertEqual([m for m, _, _ in gh.requests], ["DELETE"])

    def test_dry_run_logs_new_decision_only(self):
        manual = self.decision(bot.MANUAL, "reason")
        logged = comment(self.BOT, bot.log_entry(pr(), manual, "dry-run"))
        gh = FakeGitHub([logged])
        runner = bot.Bot(gh, "dry-run", self.BOT, 99)

        runner.apply(pr(), manual)
        self.assertEqual(gh.requests, [], "same decision logged again")

        runner.apply(pr(head_sha="def456"), manual)
        runner.apply(pr(), self.decision(bot.MERGE))
        self.assertEqual([(m, p) for m, p, _ in gh.requests],
                         [("POST", "/repos/{repo}/issues/99/comments")] * 2)
        self.assertIn("would be merged", gh.requests[1][2]["body"])

    def test_headlines_tell_dry_run_from_live(self):
        cooling = self.decision(bot.COOLING)
        cooling.merge_after = NOW
        expected = {
            "dry-run": {
                bot.MANUAL: "**Dry run**, nothing done: PR 7 (hello 2.1.0) by "
                            "`bob` needs a manual review.",
                bot.PENDING: "**Dry run**, nothing done: PR 7 (hello 2.1.0) "
                             "by `bob` is eligible and waiting for its checks "
                             "to complete.",
                bot.COOLING: "**Dry run**, nothing done: PR 7 (hello 2.1.0) "
                             "by `bob` is eligible and cooling off until "
                             "2026-10-28 12:00 UTC.",
                bot.MERGE: "**Dry run**, nothing done: PR 7 (hello 2.1.0) by "
                           "`bob` would be merged."},
            "on": {
                bot.MANUAL: "**Live**: PR 7 (hello 2.1.0) by `bob` needs a "
                            "manual review; labeled `auto-merge: manual` and "
                            "commented.",
                bot.PENDING: "**Live**: PR 7 (hello 2.1.0) by `bob` is "
                             "eligible and waiting for its checks to "
                             "complete; labeled `auto-merge: pending` and "
                             "commented.",
                bot.COOLING: "**Live**: PR 7 (hello 2.1.0) by `bob` is "
                             "eligible and cooling off until 2026-10-28 "
                             "12:00 UTC; labeled `auto-merge: cooling` and "
                             "commented.",
                bot.MERGE: "**Live**: PR 7 (hello 2.1.0) by `bob` was "
                           "merged."}}
        for mode, headlines in expected.items():
            for action, headline in headlines.items():
                decision = (cooling if action == bot.COOLING
                            else self.decision(action))
                entry = bot.log_entry(pr(), decision, mode)
                self.assertEqual(entry.splitlines()[1], headline)
                self.assertIn(f"mode={mode} -->", entry.splitlines()[0])

    def test_decision_logged_again_in_new_mode(self):
        manual = self.decision(bot.MANUAL, "reason")
        gh = FakeGitHub([comment(self.BOT,
                                 bot.log_entry(pr(), manual, "dry-run"))])
        bot.Bot(gh, "on", self.BOT, 99).apply(pr(labels=[bot.MANUAL_LABEL]),
                                              manual)
        logged = [body for _, path, body in gh.requests if path == self.LOG]
        self.assertEqual(len(logged), 1)
        self.assertIn("**Live**", logged[0]["body"])

    def test_on_skip_is_not_logged(self):
        gh = FakeGitHub()
        bot.Bot(gh, "on", self.BOT, 99).apply(
            pr(labels=[bot.COOLING_LABEL]),
            bot.Decision(bot.SKIP, ["conflicts with the base branch"]))
        self.assertNotIn(self.LOG, [path for _, path, _ in gh.requests])

    def test_wrong_identity_stops(self):
        gh = FakeGitHub()
        runner = bot.Bot(gh, "dry-run", "other[bot]", 99)
        with self.assertRaises(bot.WrongIdentity):
            runner.apply(pr(), self.decision(bot.MANUAL))
        self.assertEqual(len(gh.requests), 1)

    def test_pr_by_deleted_account(self):
        data = {"number": 3, "title": "t", "user": None,
                "head": {"sha": "abc"}, "draft": False, "labels": [],
                "created_at": "2026-10-28T10:00:00Z"}
        self.assertEqual(bot.pull_request(data).author, bot.DELETED_AUTHOR)

    def test_deleted_accounts_are_nobody(self):
        merge = self.decision(bot.MERGE)
        ghost = {"id": 1, "user": None,
                 "body": bot.log_entry(pr(), merge, "dry-run")}
        gh = FakeGitHub([ghost])
        bot.Bot(gh, "dry-run", self.BOT, 99).apply(pr(), merge)
        self.assertEqual(len(gh.requests), 1)

    def test_dry_run_logs_cooling_after_pending(self):
        pending = self.decision(bot.PENDING)
        cooling = self.decision(bot.COOLING)
        cooling.merge_after = NOW
        gh = FakeGitHub([comment(self.BOT,
                                 bot.log_entry(pr(), pending, "dry-run"))])
        bot.Bot(gh, "dry-run", self.BOT, 99).apply(pr(), cooling)
        self.assertEqual(len(gh.requests), 1)
        self.assertIn("cooling off until 2026-10-28 12:00 UTC",
                      gh.requests[0][2]["body"])

    def test_on_cooling_replaces_pending_label(self):
        cooling = self.decision(bot.COOLING)
        cooling.merge_after = NOW
        gh = FakeGitHub()
        bot.Bot(gh, "on", self.BOT, 99).apply(
            pr(labels=[bot.PENDING_LABEL]), cooling)
        self.assertEqual(gh.requests[:2], [
            ("DELETE", "/repos/{repo}/issues/7/labels/auto-merge%3A%20pending",
             None),
            ("POST", "/repos/{repo}/issues/7/labels",
             {"labels": [bot.COOLING_LABEL]})])
        self.assertIn("after 2026-10-28 12:00 UTC", gh.requests[2][2]["body"])

    def test_skip_removes_cooling_label(self):
        gh = FakeGitHub()
        bot.Bot(gh, "on", self.BOT, 99).apply(
            pr(labels=[bot.COOLING_LABEL]),
            bot.Decision(bot.SKIP, ["conflicts with the base branch"]))
        self.assertEqual([(m, p) for m, p, _ in gh.requests], [
            ("DELETE",
             "/repos/{repo}/issues/7/labels/auto-merge%3A%20cooling")])

    def test_one_label_per_decision(self):
        self.assertEqual(len(set(bot.LABELS.values())), len(bot.LABELS))

    def test_dry_run_ignores_comments_by_others(self):
        merge = self.decision(bot.MERGE)
        gh = FakeGitHub([comment("mallory", bot.log_entry(pr(), merge,
                                                          "dry-run"))])
        bot.Bot(gh, "dry-run", self.BOT, 99).apply(pr(), merge)
        self.assertEqual(len(gh.requests), 1)

    def test_dry_run_never_touches_the_pr(self):
        gh = FakeGitHub()
        runner = bot.Bot(gh, "dry-run", self.BOT, 99)
        for action in (bot.MANUAL, bot.PENDING, bot.MERGE):
            runner.apply(pr(), self.decision(action))
        self.assertTrue(all(path == "/repos/{repo}/issues/99/comments"
                            for _, path, _ in gh.requests))

    def test_on_merges_evaluated_head(self):
        gh = FakeGitHub()
        runner = bot.Bot(gh, "on", self.BOT, 99)
        merged = pr(labels=[bot.PENDING_LABEL])
        runner.merge(merged, self.decision(bot.MERGE))
        runner.apply(merged, self.decision(bot.MERGE))
        self.assertEqual(gh.requests[0], (
            "PUT", "/repos/{repo}/pulls/7/merge",
            {"merge_method": "squash", "sha": "abc123",
             "commit_title": "hello 2.1.0 (auto) (#7)"}))
        methods = [(m, p) for m, p, _ in gh.requests[1:]]
        self.assertEqual(methods, [
            ("DELETE", "/repos/{repo}/issues/7/labels/auto-merge%3A%20pending"),
            ("POST", "/repos/{repo}/issues/7/labels"),
            ("POST", "/repos/{repo}/issues/7/comments"),
            ("POST", self.LOG)])
        self.assertIn("**Live**: PR 7 (hello 2.1.0) by `bob` was merged.",
                      gh.requests[-1][2]["body"])

    def test_commit_title_ignores_pr_title(self):
        several = bot.Decision(bot.MERGE, [], eligible(("hello", "2.1.0"),
                                                       ("hello", "2.2.0")))
        self.assertEqual(bot.commit_title(pr(title="Update"), several),
                         "hello 2.1.0 (+) (auto) (#7)")

    def test_commit_title_of_withdrawal(self):
        yank = bot.Decision(bot.MERGE, [], eligible(("hello", "1.0.0"),
                                                    kind=WITHDRAWALS))
        self.assertEqual(bot.commit_title(pr(), yank),
                         "hello 1.0.0 (yank) (auto) (#7)")

    def test_on_updates_own_comment(self):
        manual = self.decision(bot.MANUAL, "new reason")
        old = comment(self.BOT, bot.pr_comment(pr(), self.decision(
            bot.PENDING)), id=5)
        gh = FakeGitHub([comment("mallory", "<!-- automerge pr=7 sha=x "
                                 "action=merge -->", id=4), old])
        bot.Bot(gh, "on", self.BOT, 99).apply(
            pr(labels=[bot.MANUAL_LABEL]), manual)
        self.assertEqual(gh.requests[0], (
            "PATCH", "/repos/{repo}/issues/comments/5",
            {"body": bot.pr_comment(pr(), manual)}))
        self.assertEqual([path for _, path, _ in gh.requests[1:]],
                         [self.LOG])

    def test_on_leaves_unchanged_comment(self):
        pending = self.decision(bot.PENDING)
        gh = FakeGitHub([comment(self.BOT, bot.pr_comment(pr(), pending)),
                         comment(self.BOT, bot.log_entry(pr(), pending,
                                                         "on"))])
        bot.Bot(gh, "on", self.BOT, 99).apply(
            pr(labels=[bot.PENDING_LABEL]), pending)
        self.assertEqual(gh.requests, [])


class TestReminders(unittest.TestCase):

    BOT = TestEffects.BOT
    COMMENTS = "/repos/{repo}/issues/7/comments"

    def data(self, hours, *more, **values):
        """FakeData with checks that passed `hours` ago, the last one"""
        return FakeData(check_list=[
            bot.CheckRun(1, UBUNTU, "completed", "success",
                         NOW - timedelta(hours=hours + 1)),
            bot.CheckRun(2, "check / Author", "completed", "skipped",
                         NOW - timedelta(hours=hours)), *more], **values)

    def due(self, data, *sent, labels=()):
        """Whether a reminder is due, with others sent hours ago"""
        return bot.reminder_due(
            pr(draft=True, labels=list(labels)), data,
            [NOW - timedelta(hours=hours) for hours in sent], NOW)

    def reminder(self, hours, sha="abc123", login=TestEffects.BOT):
        sent = NOW - timedelta(hours=hours)
        return {**comment(login, bot.reminder_comment(
            pr(head_sha=sha), sent, sent)), "created_at": sent.isoformat()}

    def remind(self, data, *comments, mode="on"):
        gh = FakeGitHub(list(comments))
        note = bot.Bot(gh, mode, self.BOT, 99).remind(pr(draft=True), data,
                                                      NOW)
        return note, gh.requests

    def test_waits(self):
        self.assertIsNone(self.due(self.data(7.9)))
        self.assertEqual(self.due(self.data(8)), NOW - timedelta(hours=8))
        self.assertIsNone(self.due(self.data(31.9), 23.9))
        self.assertTrue(self.due(self.data(32), 24))
        self.assertIsNone(self.due(self.data(79.9), 71.9, 47.9))
        self.assertTrue(self.due(self.data(80), 72, 48))
        self.assertIsNone(self.due(self.data(1000), 900, 800, 700))

    def test_old_draft_is_not_reminded_at_once_again(self):
        self.assertTrue(self.due(self.data(1000)))
        self.assertIsNone(self.due(self.data(1000), 1))
        self.assertTrue(self.due(self.data(1000), 24))

    def test_only_when_all_checks_passed(self):
        for check in [
                bot.CheckRun(3, "a", "completed", "failure",
                             NOW - timedelta(hours=100)),
                bot.CheckRun(3, "a", "in_progress", None),
                bot.CheckRun(0, "workflows (suite 9)", "queued", None)]:
            self.assertIsNone(self.due(self.data(100, check)))
        self.assertIsNone(self.due(FakeData(check_list=[])))

    def test_not_when_vetoed(self):
        self.assertIsNone(self.due(self.data(100), labels=[bot.VETO_LABEL]))
        self.assertIsNone(self.due(self.data(100, review_list=[
            bot.Review("alice", "MEMBER", "CHANGES_REQUESTED")])))

    def test_waits_since_converted_to_draft(self):
        self.assertIsNone(self.due(self.data(
            100, drafted=NOW - timedelta(hours=7))))
        # Still says when the checks passed
        self.assertEqual(self.due(self.data(
            100, drafted=NOW - timedelta(hours=8))),
            NOW - timedelta(hours=100))

    def test_posts_new_comment(self):
        note, requests = self.remind(self.data(32), self.reminder(24))
        self.assertEqual(note, "reminder 2 of 3 posted")
        self.assertEqual(requests, [("POST", self.COMMENTS, {"body": (
            "<!-- automerge-reminder sha=abc123 -->\n"
            "This PR passed its checks 1d 8h ago. Please take it out of "
            "draft mode when it is ready for merging.\n")})])

    def test_dry_run_posts_nothing(self):
        self.assertEqual(self.remind(self.data(8), mode="dry-run"),
                         ("reminder 1 of 3 due", []))

    def test_not_due_posts_nothing(self):
        self.assertEqual(self.remind(self.data(9), self.reminder(1)),
                         (None, []))

    def test_other_heads_and_accounts_do_not_count(self):
        note, _ = self.remind(
            self.data(8), self.reminder(1, sha="def456"),
            self.reminder(1, login="mallory"),
            {**comment(self.BOT, "unrelated"),
             "created_at": NOW.isoformat()})
        self.assertEqual(note, "reminder 1 of 3 posted")

    def test_reminders_are_not_overwritten(self):
        gh = FakeGitHub([self.reminder(1)])
        bot.Bot(gh, "on", self.BOT, 99).comment(pr(), "decision")
        self.assertEqual(gh.requests,
                         [("POST", self.COMMENTS, {"body": "decision"})])

    def test_live_times(self):
        gh = FakeGitHub(listings={
            "/check-runs": [{**TestLiveChecks.RUN,
                             "completed_at": "2026-10-28T10:00:00Z"}],
            "/check-suites": [],
            "/timeline": [{"event": "convert_to_draft",
                           "created_at": "2026-10-28T09:00:00Z"},
                          {"event": "reopened",
                           "created_at": "2026-10-28T11:00:00Z"}]})
        data = bot.LivePRData(gh, "", pr(), {})
        self.assertEqual(data.checks()[0].completed_at,
                         NOW - timedelta(hours=2))
        self.assertEqual(data.drafted_at(), NOW - timedelta(hours=3))
        self.assertEqual(data.changed_at(), NOW - timedelta(hours=1))

    def test_process_reminds_only_drafts(self):
        gh = FakeGitHub()
        rows, errors = bot.process(
            [{**pr_listing(1), "draft": True}, pr_listing(2)],
            lambda pr, merged: self.data(8, problem="conflicts"),
            bot.Bot(gh, "on", self.BOT, 99), lambda: None, NOW)
        self.assertEqual([row[3] for row in rows],
                         ["draft; reminder 1 of 3 posted", "conflicts"])
        self.assertEqual(errors, 0)
        self.assertEqual([path for _, path, _ in gh.requests],
                         ["/repos/{repo}/issues/1/comments"])


def issue(number, title, login=TestEffects.BOT, pull=False):
    data = {"number": number, "node_id": f"I_{number}", "title": title,
            "user": {"login": login}}
    if pull:
        data["pull_request"] = {}
    return data


class IssueGitHub(FakeGitHub):
    """Lists the given open issues, creates issue 50, and fails GraphQL
    calls when told so."""

    def __init__(self, issues, graphql_fails=False):
        super().__init__(listings={"/repos/{repo}/issues": issues})
        self.graphql_fails = graphql_fails

    def request(self, method, path, body=None, params=None):
        super().request(method, path, body, params)
        if path == "/repos/{repo}/issues":
            return issue(50, body["title"])
        return {"user": {"login": TestEffects.BOT}}

    def graphql(self, query, **variables):
        self.requests.append(("GRAPHQL", query.split()[3], variables["id"]))
        if self.graphql_fails:
            raise OSError("Resource not accessible by integration")
        return {}


class TestLogIssue(unittest.TestCase):

    def test_titles(self):
        self.assertEqual(bot.log_title("year", NOW), "Auto-merge log 2026")
        self.assertEqual(bot.log_title("month", NOW),
                         "Auto-merge log 2026-10")
        self.assertEqual(bot.log_title("day", NOW),
                         "Auto-merge log 2026-10-28")
        self.assertEqual(bot.log_title("week", NOW),
                         "Auto-merge log 2026-W44")
        # ISO weeks belong to the year of their Thursday
        self.assertEqual(bot.log_title("week", datetime(2027, 1, 1)),
                         "Auto-merge log 2026-W53")
        self.assertEqual(bot.log_title("week", datetime(2025, 12, 29)),
                         "Auto-merge log 2026-W01")

    def test_current_issue_is_reused(self):
        gh = IssueGitHub([issue(3, "Auto-merge log 2025"),
                          issue(4, "Auto-merge log 2026")])
        self.assertEqual(bot.open_log(gh, TestEffects.BOT,
                                      "Auto-merge log 2026"), 4)
        self.assertEqual(gh.requests, [])

    def test_rotation(self):
        gh = IssueGitHub([issue(3, "Auto-merge log 2025"),
                          issue(4, "Unrelated"),
                          issue(5, "Auto-merge log 2026", login="mallory"),
                          issue(6, "Auto-merge log 2026", pull=True)])
        self.assertEqual(bot.open_log(gh, TestEffects.BOT,
                                      "Auto-merge log 2026"), 50)
        created = gh.requests[0]
        self.assertEqual(created[:2], ("POST", "/repos/{repo}/issues"))
        self.assertEqual(created[2]["title"], "Auto-merge log 2026")
        self.assertIn("Previous log: #3", created[2]["body"])
        self.assertEqual(gh.requests[1:], [
            ("POST", "/repos/{repo}/issues/3/comments",
             {"body": "Continued in #50."}),
            ("PATCH", "/repos/{repo}/issues/3",
             {"state": "closed", "state_reason": "completed"}),
            ("GRAPHQL", "unpinIssue(input:", "I_3"),
            ("GRAPHQL", "pinIssue(input:", "I_50")])

    def test_first_issue(self):
        gh = IssueGitHub([])
        self.assertEqual(bot.open_log(gh, TestEffects.BOT,
                                      "Auto-merge log 2026"), 50)
        self.assertNotIn("Previous log", gh.requests[0][2]["body"])
        self.assertEqual(gh.requests[1:],
                         [("GRAPHQL", "pinIssue(input:", "I_50")])

    def test_pin_failure_is_not_fatal(self):
        gh = IssueGitHub([issue(3, "Auto-merge log 2025")],
                         graphql_fails=True)
        self.assertEqual(bot.open_log(gh, TestEffects.BOT,
                                      "Auto-merge log 2026"), 50)
        self.assertEqual(len(gh.requests), 5)

    def test_wrong_identity_creates_nothing_else(self):
        gh = IssueGitHub([issue(3, "Auto-merge log 2025")])
        with self.assertRaises(bot.WrongIdentity):
            bot.open_log(gh, "other[bot]", "Auto-merge log 2026")
        self.assertEqual(len(gh.requests), 1)


def suite(status, conclusion, slug="github-actions"):
    return {"id": 9, "app": {"slug": slug}, "status": status,
            "conclusion": conclusion,
            "created_at": "2026-10-28T10:00:00Z"}


class PermissionGitHub(FakeGitHub):
    """Answers permission requests with the given permissions by login"""

    def __init__(self, permissions, **values):
        super().__init__(**values)
        self.permissions = permissions

    def request(self, method, path, body=None, params=None):
        user = path.split("/")[-2]
        if user not in self.permissions:
            raise bot.HTTPError(404, "not a collaborator")
        return {"permission": self.permissions[user]}


def labeled(name, actor, time):
    return {"event": "labeled", "label": {"name": name},
            "actor": {"login": actor}, "created_at": time}


class TestLiveApproval(unittest.TestCase):

    def approval(self, events, permissions):
        gh = PermissionGitHub(permissions, listings={"/timeline": events})
        return bot.LivePRData(gh, "", pr(), {}).approval()

    def test_approval_by_maintainer(self):
        self.assertEqual(
            self.approval([labeled(APPROVED, "alice", "2026-10-28T10:00:00Z")],
                          {"alice": "write"}),
            ("alice", datetime(2026, 10, 28, 10, 0, tzinfo=timezone.utc)))

    def test_latest_labeling_counts(self):
        events = [labeled(APPROVED, "alice", "2026-10-28T10:00:00Z"),
                  labeled("other", "carol", "2026-10-28T10:30:00Z"),
                  labeled(APPROVED, "bob", "2026-10-28T11:00:00Z")]
        self.assertEqual(self.approval(events, {"alice": "admin",
                                                "bob": "write"})[0], "bob")
        self.assertIsNone(self.approval(events, {"alice": "admin",
                                                 "bob": "read"}))

    def test_approval_by_non_maintainers(self):
        events = [labeled(APPROVED, "mallory", "2026-10-28T10:00:00Z")]
        self.assertIsNone(self.approval(events, {}))
        self.assertIsNone(self.approval(events, {"mallory": "read"}))
        self.assertIsNone(self.approval([], {}))


class PullsGitHub(FakeGitHub):
    """Answers requests for the given PRs by number"""

    def __init__(self, pulls):
        super().__init__()
        self.pulls = pulls

    def request(self, method, path, body=None, params=None):
        self.requests.append((method, path, body))
        number = int(path.split("/")[-1])
        if number not in self.pulls:
            raise bot.HTTPError(404, "not found")
        return self.pulls[number]


class TestPublishedBefore(unittest.TestCase):
    """PRs evaluated in a bare repository, as in bot runs, or in a checkout of
    their merge commit, as in reviews."""

    BOB = 5000
    OTHER = 12  # An account older than bob's, with his former login

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = directory.name
        self.git("init", "-q", "-b", "main")
        self.pulls = {}
        self.add("hello", "1.0.0", "hello 1.0.0 (#1)", self.BOB)
        self.add("world", "1.0.0", "world 1.0.0 (#2)", self.OTHER)

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", self.repo, "-c", "user.name=t",
             "-c", "user.email=t@example.com", *args],
            check=True, capture_output=True, text=True).stdout.strip()

    def write(self, crate, version, text="", logins='"bob"'):
        path = os.path.join(self.repo, "index", crate[:2], crate)
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, f"{crate}-{version}.toml"), "w") as f:
            f.write(f'name = "{crate}"\nversion = "{version}"\n'
                    f'maintainers-logins = [{logins}]\n{text}'
                    f'[origin]\nurl = "git+https://github.com/bob/{crate}"\n'
                    f'commit = "0123"\n')

    def commit(self, title):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", title)
        return self.git("rev-parse", "HEAD")

    def merged(self, commit, title, account, **values):
        """Record the PR, numbered as in `title`, merged as `commit`"""
        number = int(title.rpartition("#")[2].rstrip(")"))
        self.pulls[number] = {
            "merge_commit_sha": commit, "merged_at": "2026-10-28T10:00:00Z",
            "user": {"login": "any", "id": account} if account else None,
            **values}

    def add(self, crate, version, title, account, **values):
        self.write(crate, version)
        self.merged(self.commit(title), title, account, **values)

    def reasons(self, account, crate="hello", version="9.0.0"):
        """Return the account reasons for a PR by `account`, with login bob,
        which must be the same in a bot run and in a review"""
        self.git("checkout", "-q", "-b", "pr")
        self.write(crate, version)
        self.commit("whatever (#1)")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "pr")

        submitted = pr(author_id=account)
        with tempfile.TemporaryDirectory() as bare:
            subprocess.run(["git", "clone", "-q", "--bare", self.repo, bare],
                           check=True)
            bot.git(bare, "update-ref", bot.BASE_REF, "main~1")
            live = bot.LivePRData(PullsGitHub(self.pulls), bare, submitted,
                                  {})
            in_run = bot.account_reasons(submitted, live, live.eligibility())
        with bot.contextlib.chdir(self.repo):
            checkout = bot.CheckoutPRData(PullsGitHub(self.pulls), "",
                                          submitted, {})
            in_review = bot.account_reasons(submitted, checkout,
                                            checkout.eligibility())
        self.assertEqual(in_run, in_review)
        return in_run

    def test_same_account(self):
        self.assertEqual(self.reasons(self.BOB), [])

    def test_same_account_that_changed_login(self):
        # As the account is not compared by login, only the manifests are
        self.pulls[1]["user"]["login"] = "robert"
        self.assertEqual(self.reasons(self.BOB), [])

    def test_other_account_with_the_same_login(self):
        self.assertEqual(len(self.reasons(self.OTHER)), 1)

    def test_older_releases_count(self):
        self.add("hello", "2.0.0", "hello 2.0.0 (auto) (#3)", self.OTHER)
        self.assertEqual(self.reasons(self.BOB), [])

    def test_known_since_first_merged(self):
        self.add("hello", "2.0.0", "hello 2.0.0 (manual) (#3)", self.OTHER)
        self.assertEqual(self.reasons(self.OTHER), [])

    def test_only_added_releases_count(self):
        self.write("hello", "1.0.0", text='website = "https://x.org"\n')
        title = "hello 1.0.0 metadata (#3)"
        self.merged(self.commit(title), title, self.OTHER)
        self.add("hello", "external", "hello external (#4)", self.OTHER)
        self.assertEqual(len(self.reasons(self.OTHER)), 1)

    def test_only_the_last_number_counts(self):
        self.add("hello", "2.0.0", "fix (#3) (#4)", self.BOB)
        self.merged(self.git("rev-parse", "HEAD"), "(#3)", self.OTHER)
        self.assertEqual(len(self.reasons(self.OTHER)), 1)

    def test_number_of_other_repository(self):
        self.add("hello", "2.0.0", "hello 2.0.0 (#3)", self.OTHER,
                 merge_commit_sha="fedc")
        self.assertEqual(len(self.reasons(self.OTHER)), 1)

    def test_unmerged_missing_and_unnumbered(self):
        self.add("hello", "2.0.0", "hello 2.0.0 (#3)", self.OTHER,
                 merged_at=None)
        self.write("hello", "2.1.0")
        self.commit("hello 2.1.0 (#404)")
        self.write("hello", "2.2.0")
        self.commit("hello 2.2.0")
        self.assertEqual(len(self.reasons(self.OTHER)), 1)

    def test_deleted_accounts_match_nobody(self):
        self.add("hello", "2.0.0", "hello 2.0.0 (#3)", None)
        self.assertEqual(len(self.reasons(None)), 1)

    def test_first_release_has_its_own_reason(self):
        self.assertEqual(self.reasons(self.OTHER, crate="newcrate"), [])

    def test_ids_come_from_the_listing(self):
        listing = pr_listing(3)
        listing["user"]["id"] = self.BOB
        self.assertEqual(bot.pull_request(listing).author_id, self.BOB)


class TestLiveChecks(unittest.TestCase):

    RUN = {"id": 1, "name": "check / Author", "status": "completed",
           "conclusion": "success"}

    def checks(self, *suites, runs=None):
        gh = FakeGitHub(listings={"/check-runs": runs or [self.RUN],
                                  "/check-suites": list(suites)})
        return bot.LivePRData(gh, "", pr(), {}).checks()

    def test_completed_suites_add_nothing(self):
        self.assertEqual(len(self.checks(suite("completed", "success"))), 1)

    def test_queued_workflow_without_runs_is_pending(self):
        checks = self.checks(suite("queued", None))
        self.assertEqual(bot.decide(pr(), FakeData(check_list=checks),
                                    NOW).action, bot.PENDING)

    def test_workflows_awaiting_approval_fail(self):
        checks = self.checks(suite("completed", "action_required"))
        self.assertEqual(bot.decide(pr(), FakeData(check_list=checks),
                                    NOW).action, bot.MANUAL)

    def test_failed_suite_of_failed_run_is_not_repeated(self):
        failed = {**self.RUN, "conclusion": "failure",
                  "check_suite": {"id": 9}}
        checks = self.checks(suite("completed", "failure"), runs=[failed])
        self.assertEqual([check.name for check in checks],
                         ["check / Author"])

    def test_failed_suite_of_passing_runs_is_kept(self):
        passed = {**self.RUN, "check_suite": {"id": 9}}
        checks = self.checks(suite("completed", "failure"), runs=[passed])
        self.assertEqual(len(checks), 2)

    def test_suites_of_other_apps_are_ignored(self):
        self.assertEqual(len(self.checks(suite("queued", None, "other"))), 1)


def pr_listing(number, author="bob"):
    return {"number": number, "title": f"PR {number}",
            "user": {"login": author}, "head": {"sha": f"sha{number}"},
            "draft": False, "labels": [],
            "created_at": "2026-10-27T10:00:00Z"}


class CountingData(FakeData):
    """FakeData whose rate limit counts the merges of the run."""

    def __init__(self, merged_in_run, releases=1):
        super().__init__(
            result=eligible(*[(f"c{i}", "1.0.0") for i in range(releases)]),
            annotations=[(UBUNTU, f"built c{i}=1.0.0")
                         for i in range(releases)])
        self.merged_in_run = merged_in_run

    def recent_releases(self, author, since):
        return self.merged_in_run.get(author, 0)


class TestSummary(unittest.TestCase):

    def test_one_release_per_line(self):
        text = bot.summary([
            (1, "bob", bot.MERGE, "ok", ["a=1.0.0", "b=2.0.0"]),
            (2, "eve", bot.SKIP, "draft", [])], "dry-run")
        self.assertIn("| PR | Author | Release | Decision | Reasons |", text)
        self.assertIn("| 1 | `bob` | a=1.0.0 | merge | ok |\n"
                      "| 1 | `bob` | b=2.0.0 | merge | ok |\n", text)
        self.assertIn("| 2 | `eve` |  | skip | draft |", text)

    def test_milestones_unknown_for_skips(self):
        self.assertEqual(bot.milestones(bot.Decision(bot.SKIP, ["draft"])),
                         [])


class TestProcess(unittest.TestCase):

    def run_prs(self, prs, pr_data=None, mode="on", fetch=lambda: None,
                login=TestEffects.BOT):
        self.gh = FakeGitHub()
        runner = bot.Bot(self.gh, mode, login, 99)
        return bot.process(
            prs, pr_data or (lambda pr, merged: CountingData(merged)),
            runner, fetch, NOW)

    def merges(self):
        return [path for method, path, _ in self.gh.requests
                if method == "PUT"]

    def test_merges_all(self):
        rows, errors = self.run_prs([pr_listing(1), pr_listing(2)])
        self.assertEqual([row[2] for row in rows], [bot.MERGE, bot.MERGE])
        self.assertEqual(rows[0][4], ["c0=1.0.0"])
        self.assertEqual(errors, 0)
        self.assertEqual(len(self.merges()), 2)

    def test_base_fetched_after_each_merge(self):
        fetches = []
        self.run_prs([pr_listing(1), pr_listing(2)],
                     fetch=lambda: fetches.append(1))
        self.assertEqual(len(fetches), 2)

    def test_stops_when_base_cannot_be_fetched(self):
        def fail():
            raise OSError("network")
        rows, errors = self.run_prs([pr_listing(1), pr_listing(2)],
                                    fetch=fail)
        self.assertEqual([row[2] for row in rows],
                         ["error", "not processed"])
        self.assertEqual(errors, 1)
        self.assertEqual(len(self.merges()), 1)
        # The merged PR was still labelled, so later runs count it
        self.assertIn(("POST", "/repos/{repo}/issues/1/labels",
                       {"labels": [bot.MERGED_LABEL]}), self.gh.requests)

    def test_base_fetched_even_if_labelling_fails(self):
        fetches = []

        class FailingGitHub(FakeGitHub):
            def request(self, method, path, body=None, params=None):
                if path.endswith("/labels"):
                    raise OSError("labels")
                return super().request(method, path, body, params)

        runner = bot.Bot(FailingGitHub(), "on", TestEffects.BOT, 99)
        rows, errors = bot.process(
            [pr_listing(1), pr_listing(2)],
            lambda pr, merged: CountingData(merged), runner,
            lambda: fetches.append(1), NOW)
        self.assertEqual(len(fetches), 2)
        self.assertEqual([row[2] for row in rows], ["error", "error"])

    def test_rate_limit_counts_merges_of_the_run(self):
        rows, _ = self.run_prs(
            [pr_listing(1), pr_listing(2), pr_listing(3, author="carol")],
            pr_data=lambda pr, merged: CountingData(merged, releases=6))
        self.assertEqual([row[2] for row in rows],
                         [bot.MERGE, bot.MANUAL, bot.MERGE])

    def test_rate_limit_ignores_approved_merges_of_the_run(self):
        approved = pr_listing(1)
        approved["labels"] = [{"name": APPROVED}]

        def pr_data(pr, merged):
            data = CountingData(merged, releases=6)
            if pr.number == 1:
                data.approved = ("alice", NOW - bot.COOLING_OFF)
            return data
        rows, _ = self.run_prs([approved, pr_listing(2)], pr_data)
        self.assertEqual([row[2] for row in rows], [bot.MERGE, bot.MERGE])
        self.assertEqual(self.gh.requests[0][2]["commit_title"],
                         "c0 1.0.0 (+) (manual) (#1)")

    def test_errors_are_isolated(self):
        def pr_data(pr, merged):
            if pr.number == 1:
                raise KeyError("odd response")
            return CountingData(merged)
        rows, errors = self.run_prs([pr_listing(1), pr_listing(2)], pr_data)
        self.assertEqual([row[2] for row in rows], ["error", bot.MERGE])
        self.assertEqual(errors, 1)
        self.assertEqual(self.merges(), ["/repos/{repo}/pulls/2/merge"])

    def test_wrong_identity_stops_the_run(self):
        with self.assertRaises(bot.WrongIdentity):
            self.run_prs([pr_listing(1), pr_listing(2)], login="other[bot]")
        self.assertEqual(len(self.merges()), 1)

    def test_dry_run_never_merges(self):
        rows, _ = self.run_prs([pr_listing(1)], mode="dry-run")
        self.assertEqual(rows[0][2], bot.MERGE)
        self.assertEqual(self.merges(), [])

    def test_pr_by_deleted_account_is_not_merged(self):
        listing = pr_listing(1)
        listing["user"] = None
        rows, errors = self.run_prs(
            [listing], pr_data=lambda pr, merged: FakeData(result=Eligibility(
                False, None, [], [f"not a maintainer: {pr.author}"])))
        self.assertEqual(rows[0][1:3], (bot.DELETED_AUTHOR, bot.MANUAL))


class ReviewGitHub(FakeGitHub):
    """Answers the requests of a review of PR 7, a draft, from run 5"""

    def request(self, method, path, body=None, params=None):
        self.requests.append((method, path, body))
        if path.endswith("/actions/runs/5"):
            return {"check_suite_id": 9}
        listing = pr_listing(7)
        listing["draft"] = True
        return listing


class TestReview(unittest.TestCase):

    def review(self, decision):
        decided = []

        def decide(pr, data, now):
            decided.append((pr, data))
            return decision
        head = mock.Mock(stdout="checked\n")
        with mock.patch.object(bot, "decide", decide), \
                mock.patch.object(bot.subprocess, "run", return_value=head), \
                mock.patch.dict(os.environ, {"GITHUB_RUN_ID": "5"}):
            text = bot.review(ReviewGitHub(), 7, NOW)
        return text, decided[0]

    def test_review_of_draft(self):
        decision = bot.Decision(bot.PENDING, [bot.WAITING], eligible(
            ("hello", "2.1.0")), details={bot.WAITING: ["native/*"]})
        text, (pr, data) = self.review(decision)
        self.assertEqual(text, (
            "Auto-merge review: PR 7 (as if out of draft) is eligible and "
            "waiting for its checks to complete.\n"
            "Releases: `hello=2.1.0`\n"
            "- waiting for checks to complete\n"
            "  - native/*\n"))
        self.assertFalse(pr.draft)
        self.assertEqual(pr.head_sha, "checked")
        self.assertEqual(data.ignored_suite, 9)
        self.assertIsNone(data.merge_problem())

    def test_review_of_manual(self):
        text, _ = self.review(bot.Decision(bot.MANUAL, ["first release"]))
        self.assertTrue(text.startswith(
            "Auto-merge review: PR 7 (as if out of draft) needs a manual "
            "review.\n"))

    def test_review_leaves_out_its_own_checks(self):
        own = {**TestLiveChecks.RUN, "id": 2, "name": "DIFF",
               "status": "in_progress", "check_suite": {"id": 9}}
        other = {**TestLiveChecks.RUN, "check_suite": {"id": 8}}
        gh = FakeGitHub(listings={
            "/check-runs": [own, other],
            "/check-suites": [suite("in_progress", None),
                              {**suite("completed", "success"), "id": 8}]})
        checks = bot.CheckoutPRData(gh, "", pr(), {}, 9).checks()
        self.assertEqual([check.name for check in checks],
                         ["check / Author"])


if __name__ == "__main__":
    unittest.main()
