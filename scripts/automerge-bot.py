#!/usr/bin/env python3
"""
Merge eligible PRs to an Alire index automatically, as described in AEP-6
(doc/AEPs/aep-0006-auto-merge.md in the alire repository).

Usage:
    automerge-bot.py --repo OWNER/NAME --base BRANCH --mode dry-run|on
                     --bot-login LOGIN [--log-period year|month|week|day]
    automerge-bot.py --repo OWNER/NAME --review PR

Meant to run periodically (see auto-merge.yml in alire-index). Each run
decides, for every open PR to the base branch, whether to:

- skip it for now (drafts, PRs with conflicts or changed during the run);
- leave it to a manual review, giving every reason for it;
- wait for an eligible or approved PR's checks to complete (pending);
- wait for an eligible or approved PR to cool off (cooling);
- merge it.

A PR is merged when it is eligible (automerge.py), its author published each
crate before with the same GitHub account, no maintainer vetoed it, all its
checks passed, each new release was built (or fetched) on at least one
platform, it has cooled off for COOLING_OFF since it last changed (except
withdrawals), and its author stays within MAX_RELEASES_PER_DAY.

A PR that a maintainer approved, by applying APPROVED_LABEL after its last
change, is merged without being eligible, built or within the rate limit (as
if merged by hand), once no maintainer vetoed it, all its checks passed and
it cooled off for COOLING_OFF since the approval.

Drafts whose checks passed also get a few reminders to take them out of draft,
after each of REMINDER_WAITS, starting over when their head changes.

Nothing from the PR is executed: its head is fetched into a bare repository
and merged there with the current tip of the base branch (`git merge-tree`,
as GitHub only updates its own merge commits from time to time), and only
manifests are parsed. Check results can be trusted because eligible PRs only
touch manifests, so they run the base workflows, and approved PRs were
reviewed by a maintainer at the same head.

Modes:
    dry-run  Decide and log, without touching any PR. As nothing is merged,
             the rate limit always counts zero previous releases.
    on       Also label and comment on PRs (including the reminders on
             drafts), and merge them. PRs skipped after having been found
             eligible lose their pending label.

In both modes, changes in decisions are logged as comments in a log issue,
marked as "Dry run" or "Live" entries. There is one log issue per period
(--log-period, a year by default), which the bot creates, pins, and closes
when the next period starts. A table of decisions is also written to
$GITHUB_STEP_SUMMARY when set, and to the standard output.

Environment:
    GH_TOKEN  Token for the GitHub API (read access to the repository; write
              access to issues, and to pull requests and contents in on mode)

With --review, only one PR is decided, as if out of draft, and the decision
is printed, without logging nor touching anything. It runs in a checkout of
the PR merge commit instead (as checks do, see diff-release.sh), from a
workflow of the PR whose own checks are left out (GITHUB_RUN_ID).

Exit status:
    0  every PR was processed (or reviewed)
    1  some PR could not be processed, or the run stopped early (when the
       base branch cannot be fetched after a merge, or comments or issues
       are not posted as --bot-login); see the summary and the log
    2  usage error

Dependencies: tomllib (Python >= 3.11), semver (in requirements.txt)
"""

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol

from automerge import RELEASES, WITHDRAWALS, Eligibility, evaluate
from common import BASE, EXTERNAL, MANIFEST_RE

# Time between the last change to an eligible PR (see decide()) and its
# merge, during which maintainers can veto it. Withdrawals are merged without
# waiting.
COOLING_OFF = timedelta(hours=1)
COOLING_OFF_TEXT = "one hour"

# Releases that an author may have merged automatically within RATE_WINDOW,
# as crates.io limits publishing per user. Beyond it, PRs need a manual
# review.
MAX_RELEASES_PER_DAY = 10
RATE_WINDOW = timedelta(days=1)
RATE_WINDOW_TEXT = "the last 24 hours"

# Waits before each reminder to take a PR whose checks passed out of draft: the
# first one since they passed, the others since the previous reminder. No more
# are sent after the last one.
REMINDER_WAITS = [timedelta(hours=8), timedelta(hours=24),
                  timedelta(hours=48)]

# Labels. The veto and approved ones are set by maintainers, the others by
# the bot, which keeps on each PR the one for its decision (none for skipped
# PRs).
VETO_LABEL = "auto-merge: veto"
APPROVED_LABEL = "auto-merge: approved"  # Reviewed, merge after cooling off
PENDING_LABEL = "auto-merge: pending"  # Waiting for checks
COOLING_LABEL = "auto-merge: cooling"  # Ready, cooling off
MANUAL_LABEL = "auto-merge: manual"
MERGED_LABEL = "auto-merged"

# Decisions
SKIP = "skip"
MANUAL = "manual"
PENDING = "pending"  # Eligible, waiting for its checks to complete
COOLING = "cooling"  # Eligible, checks passed, cooling off
MERGE = "merge"

# Label of the bot for each decision
LABELS = {PENDING: PENDING_LABEL, COOLING: COOLING_LABEL,
          MANUAL: MANUAL_LABEL, MERGE: MERGED_LABEL}

# Check GHA run conclusions that do not block a merge: "success" (passed),
# "neutral" (finished without a verdict, which only third-party apps report)
# and "skipped" (a job not run because of its `if:` condition). The others,
# "failure", "cancelled", "timed_out", "action_required" and "stale", do.
PASSING = {"success", "neutral", "skipped"}

# Review authors whose requests for changes count as a veto: those with
# write access to the repository
MAINTAINERS = {"OWNER", "MEMBER", "COLLABORATOR"}

# Title of the annotation with build outcomes, written by gh-build-crate.sh
BUILD_ANNOTATION = "alire-build"
BUILD_SUCCESSES = {"built", "fetched"}

# Outcomes of a release in a build report, besides the reasons why builds
# were skipped (MISSING is the usual one). These come first, in this order.
BUILT = "built or fetched"
MISSING = "missing dependencies"
FAILED = "failed"

# Reason given while checks run, with those not completed as its details
WAITING = "waiting for checks to complete"

# Name of the summary job of each build workflow, e.g. "native / all", which
# fails when any of its platforms does (see WORKFLOWS.md in alire-index)
SUMMARY_JOB = "all"

# Hidden marker in the bot's comments, identifying the PR and decision, and
# in log entries also the mode
MARKER_RE = re.compile(
    r"<!-- automerge pr=(?P<pr>\d+) sha=(?P<sha>\w+) action=(?P<action>\w+)"
    r"(?: mode=(?P<mode>[\w-]+))? -->")

# Hidden marker in reminders, identifying the head they are about. They must
# not match MARKER_RE, as the comment with the decision is updated in place.
REMINDER_RE = re.compile(r"<!-- automerge-reminder sha=(?P<sha>\w+) -->")

# Log issues, one per period, titled LOG_TITLE and the period
LOG_TITLE = "Auto-merge log"
PERIODS = {"year": "%Y", "month": "%Y-%m", "week": "%G-W%V",
           "day": "%Y-%m-%d"}

API = "https://api.github.com"

# Base branch in the bare repository where PRs are merged
BASE_REF = "refs/heads/base"

# PR number that GitHub, and commit_title(), add at the end of the title of
# squashed commits. Only the last one counts, as the rest of the title may come
# from the PR.
SQUASHED_RE = re.compile(r"\(#(?P<pr>\d+)\)$")


@dataclass
class PullRequest:
    number: int
    title: str
    author: str
    head_sha: str
    draft: bool
    labels: list[str]
    created_at: datetime
    author_id: int | None = None
    """Numeric ID of the author's account, which unlike its login never
    changes nor is reused (None for deleted accounts)"""


@dataclass
class Review:
    login: str
    association: str
    """author_association, e.g. MEMBER or NONE"""
    state: str
    """APPROVED, CHANGES_REQUESTED, COMMENTED or DISMISSED"""


@dataclass
class CheckRun:
    id: int
    name: str
    status: str
    """queued, in_progress or completed"""
    conclusion: str | None
    completed_at: datetime | None = None


@dataclass
class Decision:
    action: str
    reasons: list[str]
    eligibility: Eligibility | None = None
    merge_after: datetime | None = None
    details: dict[str, list[str]] = field(default_factory=dict)
    """Sub-items of some reasons (the platforms of build reports, and what
    an approval overrides)"""
    approved_by: str | None = None
    """The maintainer who approved the PR, for PRs merged on approval"""


class PRData(Protocol):
    """Data about a PR, fetched on demand, so that decide() only asks for
    what it needs for its decision."""

    def merge_problem(self) -> str | None:
        """Why the PR cannot be merged with the base branch, if so. Must be
        called before eligibility(), which evaluates that merge."""

    def eligibility(self) -> Eligibility: ...

    def published_before(self, crate: str) -> bool:
        """Whether the account of the PR author, by its ID, opened the PR of
        some release of `crate` in the base branch"""

    def reviews(self) -> list[Review]: ...

    def checks(self) -> list[CheckRun]: ...

    def build_annotations(self) -> list[tuple[str, str]]:
        """Check name and message of the BUILD_ANNOTATION annotations of
        every check"""

    def first_check_at(self) -> datetime | None:
        """When checks first started for the current head of the PR"""

    def changed_at(self) -> datetime | None:
        """When the PR last left draft (as `alr publish` opens drafts), was
        reopened, retargeted from another base branch, or had its head
        force-pushed, if ever"""

    def drafted_at(self) -> datetime | None:
        """When the PR was last converted to draft, if ever (not when opened
        as such)"""

    def approval(self) -> tuple[str, datetime] | None:
        """Who last applied APPROVED_LABEL, and when, if they have write
        access to the repository (as maintainers do)"""

    def recent_releases(self, author: str, since: datetime) -> int:
        """Releases in PRs by `author` merged automatically since `since`,
        except on approval"""


# --- Decisions (no side effects)


# Custom to avoid a dependency
def duration(span: timedelta) -> str:
    """Return a short text for a time span, rounded down to its two largest
    units, and to minutes unless shorter: 2d 3h, 1h 5m, 1h, 23m, 45s."""

    seconds = max(int(span.total_seconds()), 0)
    if seconds < 60:
        return f"{seconds}s"
    parts = []
    for name, size in [("d", 86400), ("h", 3600), ("m", 60)]:
        if seconds >= size or parts:
            parts.append((seconds // size, name))
            seconds %= size
    # Two units at most, without a trailing zero ("1h", not "1h 0m")
    parts = parts[:2]
    if len(parts) == 2 and parts[1][0] == 0:
        parts.pop()
    return " ".join(f"{value}{name}" for value, name in parts)


def compact(check: str) -> str:
    """Return a check name as shown in reasons: "native/ubuntu-latest" for
    "native / ubuntu-latest"."""
    return check.replace(" / ", "/")


def build_outcomes(
        annotations: list[tuple[str, str]]) -> dict[str, dict[str, list[str]]]:
    """Return {milestone: {outcome: platforms}} from BUILD_ANNOTATION
    annotations (check name and message). Messages look like "built
    hello=1.0.0;skipped world=2.0.0 (missing dependencies);failed x=0.1.0".
    The outcome is BUILT, FAILED or why the build was skipped, and platforms
    are named after their check (see compact)."""
    outcomes: dict[str, dict[str, list[str]]] = {}
    for platform, message in annotations:
        for entry in message.split(";"):
            words = entry.split(maxsplit=2)
            if len(words) < 2:
                continue
            if words[0] in BUILD_SUCCESSES:
                outcome = BUILT
            elif words[0] == "failed":
                outcome = FAILED
            else:
                outcome = words[2].strip("()") if len(words) > 2 else words[0]
                # Not reasons for skipping
                if not outcome or outcome in (BUILT, FAILED):
                    outcome = words[0]
            platforms = outcomes.setdefault(words[1], {}).setdefault(
                outcome, [])
            if compact(platform) not in platforms:
                platforms.append(compact(platform))
    return outcomes


def grouped(platforms: list[str], known: set[str]) -> str:
    """Return a list of platforms as text, grouped by workflow (the part of
    their name before "/"), e.g. "distro/{arch,fedora}, native/*, other".
    `*` stands for every platform of a workflow in `known`, if several."""
    texts = []
    groups: dict[str, list[str]] = {}
    for platform in sorted(platforms):
        workflow, slash, name = platform.partition("/")
        if slash:
            groups.setdefault(workflow, []).append(name)
        else:
            texts.append(platform)
    for workflow, names in groups.items():
        total = sum(platform.startswith(f"{workflow}/") for platform in known)
        if len(names) == 1:
            texts.append(f"{workflow}/{names[0]}")
        elif len(names) == total:
            texts.append(f"{workflow}/*")
        else:
            texts.append(f"{workflow}/{{{','.join(names)}}}")
    return ", ".join(sorted(texts))


def build_report(milestone: str,
                 outcomes: dict[str, list[str]]) -> tuple[str, list[str]]:
    """Return the build report of a release: a reason with the number of
    platforms of each outcome it had, e.g. "hello=1.0.0: built or fetched on
    5 platforms, missing dependencies on 2, failed on 1", and as its details
    the platforms of each outcome, e.g. "failed: native/windows-latest". To
    keep it short, the platforms of the most common outcome are left out
    (they are the rest), unless several outcomes are as common or it had a
    single platform."""
    first = [outcome for outcome in (BUILT, MISSING, FAILED)
             if outcome in outcomes]
    order = first + sorted(set(outcomes) - set(first))
    sizes = [len(outcomes[outcome]) for outcome in order]
    known = {platform for outcome in order for platform in outcomes[outcome]}

    counts = [f"{outcome} on {size}" for outcome, size in zip(order, sizes)]
    if len(order) == 1 and sizes[0] > 1:
        counts = [f"{order[0]} on all {sizes[0]} platforms"]
    else:
        counts[0] += " platform" if sizes[0] == 1 else " platforms"
    start = (f"{milestone}: " if BUILT in outcomes
             else f"{milestone} was not built on any platform: ")

    listed = [outcome for outcome, size in zip(order, sizes)
              if size < max(sizes) or sizes.count(max(sizes)) > 1
              or size == 1]
    return (start + ", ".join(counts),
            [f"{outcome}: {grouped(outcomes[outcome], known)}"
             for outcome in listed])


def veto_reasons(labels: list[str], reviews: list[Review]) -> list[str]:
    """Return the vetoes against merging a PR: the veto label, or a pending
    request for changes by a maintainer (their latest review that is not a
    plain comment)."""
    vetoes = []
    if VETO_LABEL in labels:
        vetoes.append(f"vetoed with the `{VETO_LABEL}` label")

    latest: dict[str, Review] = {}
    for review in reviews:  # In chronological order
        if (review.association in MAINTAINERS
                and review.state != "COMMENTED"):
            latest[review.login] = review
    vetoes += [f"changes requested by {review.login}"
               for review in latest.values()
               if review.state == "CHANGES_REQUESTED"]
    return vetoes


def account_reasons(pr: PullRequest, data: PRData,
                    eligibility: Eligibility) -> list[str]:
    """Return a reason for a manual review per crate that lists the login of
    the PR author as a maintainer, but that their account never published.

    Manifests identify maintainers by login, and GitHub lets anyone take the
    former login of a renamed or deleted account, also by renaming an old
    account. The ID of the account cannot be taken. Once a maintainer merges
    a release by the account, it is known for that crate."""
    return [f"{crate}: {pr.author} is a maintainer, but this GitHub account "
            f"(ID {pr.author_id}) has not published the crate before, so a "
            f"maintainer of the index must confirm its identity"
            for crate in eligibility.by_login
            if not data.published_before(crate)]


def last_change(pr: PullRequest, data: PRData) -> datetime:
    """Return when a PR last changed, from which cooling off starts so that
    maintainers see it for the whole period: when checks first ran on its
    head, when it was opened (the head may have been checked long before in
    another PR), or when it left draft, was reopened, retargeted or
    force-pushed (maybe to an old head)."""
    return max(time for time in (data.first_check_at(), pr.created_at,
                                 data.changed_at())
               if time)


def approval_of(pr: PullRequest, data: PRData
                ) -> tuple[tuple[str, datetime] | None, list[str]]:
    """Return who approved the current state of a PR with APPROVED_LABEL,
    and when, if so, and otherwise why its label does not count, if it has
    it."""
    if APPROVED_LABEL not in pr.labels:
        return None, []
    approved = data.approval()
    if not approved:
        return None, [f"the `{APPROVED_LABEL}` label was not applied by a "
                      f"maintainer"]
    if approved[1] < last_change(pr, data):
        return None, [f"the `{APPROVED_LABEL}` label was applied before the "
                      f"last change to the PR: apply it again to approve "
                      f"the current one"]
    return approved, []


def checks_state(checks: list[CheckRun]) -> tuple[list[CheckRun], bool]:
    """Return the failed checks, and whether there are checks still to
    complete (or to start, if there are none)."""
    failed = [check for check in checks
              if check.status == "completed"
              and check.conclusion not in PASSING]
    running = (not checks
               or any(check.status != "completed" for check in checks))
    return failed, running


def reminder_due(pr: PullRequest, data: PRData, sent: list[datetime],
                 now: datetime) -> datetime | None:
    """Return when the checks of a draft passed, if it is time to remind its
    author to take it out of draft, given when the previous reminders for its
    current head were `sent`. A PR converted to draft gets the whole wait
    since then, and a vetoed one gets none."""
    if len(sent) >= len(REMINDER_WAITS):
        return None
    checks = data.checks()
    failed, running = checks_state(checks)
    if failed or running:
        return None
    passed = max((check.completed_at for check in checks
                  if check.completed_at), default=None)
    if not passed:
        return None
    since = max(time for time in (passed, data.drafted_at(), *sent) if time)
    if (now < since + REMINDER_WAITS[len(sent)]
            or veto_reasons(pr.labels, data.reviews())):
        return None
    return passed


def decide(pr: PullRequest, data: PRData, now: datetime) -> Decision:
    """Decide what to do with `pr` at time `now`."""
    if pr.draft:
        return Decision(SKIP, ["draft"])

    problem = data.merge_problem()
    if problem:
        return Decision(SKIP, [problem])

    # Every reason for a manual review is given, not only the first one
    eligibility = data.eligibility()
    ineligible = (eligibility.reasons
                  + account_reasons(pr, data, eligibility))
    approval, problems = approval_of(pr, data)
    problems = veto_reasons(pr.labels, data.reviews()) + problems

    checks = data.checks()
    failed, running = checks_state(checks)
    waiting = [WAITING] if running else []
    details: dict[str, list[str]] = {}
    unfinished = [compact(check.name) for check in checks
                  if check.status != "completed"]
    if unfinished:
        details[WAITING] = [grouped(unfinished, {compact(check.name)
                                                 for check in checks})]

    # Builds are reported, and required of every new release, once all the
    # checks ended
    builds = []
    unreported = []
    unbuilt = False
    failures: set[str] = set()  # Platforms with a reported build failure
    added = [release for release in eligibility.releases
             if release not in eligibility.withdrawn]
    if not running and added:
        outcomes = build_outcomes(data.build_annotations())
        for crate, version in added:
            milestone = f"{crate}={version}"
            found = outcomes.get(milestone, {})
            if not found:
                unreported.append(
                    f"{milestone} was not built on any platform")
                continue
            unbuilt = unbuilt or BUILT not in found
            failures.update(found.get(FAILED, []))
            report, platforms = build_report(milestone, found)
            builds.append(report)
            if platforms:
                details[report] = platforms

    # Failed checks that a build report explains are not repeated, nor is
    # the summary job of their workflow. Others, e.g. cancelled, are kept.
    workflows = {platform.partition("/")[0] for platform in failures}
    for check in failed:
        name = compact(check.name)
        explained = (name in failures
                     or (name.endswith(f"/{SUMMARY_JOB}")
                         and name.partition("/")[0] in workflows))
        if not explained or check.conclusion != "failure":
            problems.append(f"check failed: {name}")

    if approval:
        # Merged as if eligible and built, and regardless of the rate limit,
        # after cooling off since the approval. What it overrides is given
        # under it.
        approver, approved_at = approval
        approved = (f"approved by {approver} at "
                    f"{approved_at:%Y-%m-%d %H:%M} UTC")
        overridden = ineligible + unreported
        if overridden:
            approved += ", overriding"
            details[approved] = overridden
        merge_after = approved_at + COOLING_OFF
        if problems or failed:
            return Decision(MANUAL, [approved, *problems, *waiting,
                                     *builds],
                            eligibility, details=details)
        if running:
            return Decision(PENDING, [approved, WAITING], eligibility,
                            merge_after, details, approver)
        if now < merge_after:
            return Decision(COOLING, [
                approved, f"cooling off: {duration(merge_after - now)} left"],
                eligibility, merge_after, details, approver)
        return Decision(MERGE, [
            approved, f"all {len(checks)} checks passed", *builds,
            f"no veto since {approved_at:%Y-%m-%d %H:%M} UTC"],
            eligibility, merge_after, details, approver)

    problems = ineligible + problems + unreported
    if problems or failed or unbuilt:
        return Decision(MANUAL, problems + waiting + builds, eligibility,
                        details=details)
    if running:
        return Decision(PENDING, [WAITING], eligibility, details=details)

    passed = f"all {len(checks)} checks passed"
    if eligibility.kind != RELEASES:
        return Decision(MERGE, ["eligible withdrawal", passed], eligibility)

    started = last_change(pr, data)
    merge_after = started + COOLING_OFF
    if now < merge_after:
        return Decision(COOLING,
                        [f"cooling off: {duration(merge_after - now)} left"],
                        eligibility, merge_after)

    recent = data.recent_releases(pr.author, now - RATE_WINDOW)
    if recent + len(eligibility.releases) > MAX_RELEASES_PER_DAY:
        return Decision(MANUAL, [
            f"{pr.author} would exceed {MAX_RELEASES_PER_DAY} releases "
            f"merged automatically in {RATE_WINDOW_TEXT} ({recent} so far)"],
            eligibility)

    return Decision(MERGE, [
        "eligible releases", passed, *builds,
        f"no veto since {started:%Y-%m-%d %H:%M} UTC",
        f"{recent} other releases by {pr.author} merged automatically in "
        f"{RATE_WINDOW_TEXT}"],
        eligibility, merge_after, details)


# --- Messages


def neutralize(text: str) -> str:
    """Return text from a PR (its title, or file names in reasons) safe to
    include in the bot's comments: on a single line, and with HTML entities
    so that `@` and `#` cannot notify users or reference issues, `<` cannot
    add HTML (e.g. a fake marker), `[` cannot add links or images and `*`
    cannot add emphasis (e.g. in "distro/*, native/*")."""
    text = " ".join(text.splitlines())
    for char, entity in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"),
                         ("@", "&#64;"), ("#", "&#35;"), ("[", "&#91;"),
                         ("]", "&#93;"), ("*", "&#42;")):
        text = text.replace(char, entity)
    return text


def marker(pr: PullRequest, decision: Decision,
           mode: str | None = None) -> str:
    in_mode = f" mode={mode}" if mode else ""
    return (f"<!-- automerge pr={pr.number} sha={pr.head_sha} "
            f"action={decision.action}{in_mode} -->")


def describe(decision: Decision,
             escape: Callable[[str], str] = neutralize) -> str:
    """Return a Markdown description of a decision, with reasons escaped for
    comments (for the log of a review, as is)."""
    releases = (decision.eligibility.releases
                if decision.eligibility else [])
    lines = []
    if releases:
        lines.append("Releases: " + ", ".join(f"`{crate}={version}`"
                                              for crate, version in releases))
    for reason in decision.reasons:
        lines.append(f"- {escape(reason)}")
        lines += [f"  - {escape(detail)}"
                  for detail in decision.details.get(reason, [])]
    return "\n".join(lines)


def commit_title(pr: PullRequest, decision: Decision) -> str:
    """Return the title of the squashed commit of a merge, whatever the PR
    title: "crate version", as for manual merges, followed by " (+)" if the
    PR has more releases, by " (yank)" for withdrawals, by " (auto)" (or
    " (manual)" for approved PRs), and by the PR number as GitHub adds it,
    e.g. "hello 2.1.0 (+) (auto) (#7)". Externals, which only approved PRs
    change, count as releases of version "external". Approved PRs without
    either keep the PR title instead."""
    by = " (manual)" if decision.approved_by else " (auto)"
    eligibility = decision.eligibility
    releases = eligibility.releases + [(crate, EXTERNAL)
                                       for crate in eligibility.externals]
    if not releases:
        return f"{pr.title}{by} (#{pr.number})"
    crate, version = releases[0]
    more = " (+)" if len(releases) > 1 else ""
    yank = " (yank)" if eligibility.kind == WITHDRAWALS else ""
    return f"{crate} {version}{more}{yank}{by} (#{pr.number})"


def verdict(decision: Decision, merged: bool) -> str:
    """Return what a decision means for its PR, e.g. "needs a manual
    review", for a PR `merged` or not if the decision is to merge."""
    basis = "approved" if decision.approved_by else "eligible"
    if decision.action == MANUAL:
        return "needs a manual review"
    elif decision.action == PENDING:
        return f"is {basis} and waiting for its checks to complete"
    elif decision.action == COOLING:
        return (f"is {basis} and cooling off until "
                f"{decision.merge_after:%Y-%m-%d %H:%M} UTC")
    elif decision.action == SKIP:
        return "is skipped"
    return "was merged" if merged else "would be merged"


def log_entry(pr: PullRequest, decision: Decision, mode: str) -> str:
    """Return the log issue comment for a new decision, which says whether
    it had any effect. The PR is not linked nor its author mentioned, so that
    neither is notified."""
    headline = verdict(decision, merged=mode == "on")

    if mode == "on":
        prefix = "**Live**"
        if decision.action != MERGE:
            headline += (f"; labeled `{LABELS[decision.action]}` and "
                         "commented")
    else:
        prefix = "**Dry run**, nothing done"
    return (f"{marker(pr, decision, mode)}\n"
            f"{prefix}: PR {pr.number} ({neutralize(pr.title)}) by "
            f"`{pr.author}` {headline}.\n\n"
            f"{describe(decision)}\n")


def pr_comment(pr: PullRequest, decision: Decision) -> str:
    """Return the bot's comment on a PR for a decision (on mode)."""
    if decision.action == MANUAL:
        text = ("This PR cannot be merged automatically, and will be "
                "reviewed by the index maintainers:")
    elif decision.action == SKIP:
        text = "Automatic merging of this PR is on hold:"
    elif decision.action in (PENDING, COOLING):
        if decision.approved_by:
            basis = f"was approved by {decision.approved_by}"
            when = (f"after {decision.merge_after:%Y-%m-%d %H:%M} UTC, once "
                    f"its checks pass,")
        else:
            basis = "is eligible for automatic merging"
            when = (f"after {decision.merge_after:%Y-%m-%d %H:%M} UTC"
                    if decision.action == COOLING
                    else f"{COOLING_OFF_TEXT} after its checks pass")
        text = (f"This PR {basis}, and will be merged {when} unless a "
                f"maintainer vetoes it (with the `{VETO_LABEL}` label or by "
                f"requesting changes).")
    elif decision.approved_by:
        text = f"This PR was merged as approved by {decision.approved_by}:"
    else:
        text = "This PR was merged automatically:"
    return f"{marker(pr, decision)}\n{text}\n\n{describe(decision)}\n"


def reminder_comment(pr: PullRequest, passed: datetime,
                     now: datetime) -> str:
    """Return a reminder for a draft whose checks passed at `passed`."""
    return (f"<!-- automerge-reminder sha={pr.head_sha} -->\n"
            f"This PR passed its checks {duration(now - passed)} ago. Please "
            f"take it out of draft mode when it is ready for merging.\n")


def login(item: dict[str, Any]) -> str | None:
    """Return the login of the author of a comment or review, or None for
    deleted accounts (the API gives them no user)."""
    return (item.get("user") or {}).get("login")


def previous_decisions(comments: list[dict[str, Any]],
                       bot_login: str) -> dict[int, tuple[str, str, str]]:
    """Return {PR number: (head SHA, action, mode)} of the latest decision
    logged by the bot in `comments`. Comments by anyone else are ignored, so
    that they cannot suppress or fake entries."""
    decisions = {}
    for comment in comments:
        if login(comment) != bot_login:
            continue
        match = MARKER_RE.search(comment["body"])
        if match:
            decisions[int(match["pr"])] = (match["sha"], match["action"],
                                           match["mode"])
    return decisions


def log_title(period: str, now: datetime) -> str:
    """Return the title of the log issue for the `period` including `now`,
    e.g. "Auto-merge log 2026" or "Auto-merge log 2026-W46"."""
    return f"{LOG_TITLE} {now.strftime(PERIODS[period])}"


def log_body(previous: list[int]) -> str:
    """Return the description of a new log issue."""
    text = ("Decisions of the auto-merge bot of this index (AEP-6), logged "
            "each time the decision for a PR changes:\n\n"
            "- **Live** entries took effect: the PR was labeled and "
            "commented, or merged.\n"
            "- **Dry run** entries had no effect: they say what the bot would "
            "have done.\n\n"
            "PRs are not linked, so that they and their authors are not "
            "notified. The mode is switched with `scripts/automerge-mode.sh` "
            "in alire-index-checks.\n")
    if previous:
        text += ("\nPrevious log: "
                 + ", ".join(f"#{number}" for number in previous) + "\n")
    return text


# --- GitHub


class HTTPError(OSError):
    """An HTTP error answered by GitHub, with its explanation."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class GitHub:
    """Minimal client for the GitHub REST API."""

    def __init__(self, repo: str, token: str):
        self.repo = repo
        self.token = token

    def request(self, method: str, path: str, body: Any = None,
                params: dict[str, Any] | None = None) -> Any:
        url = API + path.replace("{repo}", self.repo)
        if params:
            url += "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(
            url, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Accept": "application/vnd.github+json",
                     "Authorization": f"Bearer {self.token}",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "User-Agent": "alire-automerge-bot"})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                data = response.read()
        except urllib.error.HTTPError as e:
            # Keep GitHub's explanation, e.g. why a merge was refused
            raise HTTPError(e.code, f"{method} {path}: {e.code} "
                            f"{e.read().decode(errors='replace')}") from e
        return json.loads(data) if data else None

    def graphql(self, query: str, **variables: Any) -> Any:
        """Run a GraphQL query or mutation, which GitHub answers with errors
        instead of an HTTP error status."""
        data = self.request("POST", "/graphql",
                            {"query": query, "variables": variables})
        if data.get("errors"):
            raise OSError(f"GraphQL: {data['errors']}")
        return data["data"]

    def get_all(self, path: str, params: dict[str, Any] | None = None,
                key: str | None = None) -> list[Any]:
        """Return all the items of a paginated listing (under `key` for
        listings wrapped in an object)."""
        items: list[Any] = []
        page = 1
        while True:
            data = self.request("GET", path, params={
                **(params or {}), "per_page": 100, "page": page})
            batch = data[key] if key else data
            items += batch
            if len(batch) < 100:
                return items
            page += 1


def git(git_dir: str, *args: str) -> str:
    return subprocess.run(["git", "--git-dir", git_dir, *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def release_log_args(base: str, crate: str) -> list[str]:
    """Return the git arguments to list the commits up to `base` that added
    releases of `crate` (see LivePRData.release_log)."""
    crate_dir = f"index/{crate[:2]}/{crate}"
    return ["log", "--format=%H %s", "--no-renames", "--diff-filter=A", base,
            "--", f"{crate_dir}/",
            f":(exclude){crate_dir}/{crate}-{EXTERNAL}.toml"]


class LivePRData:
    """PRData from GitHub, cached for the duration of a run."""

    def __init__(self, gh: GitHub, git_dir: str, pr: PullRequest,
                 merged_in_run: dict[str, int],
                 ignored_suite: int | None = None):
        self.gh = gh
        self.git_dir = git_dir
        self.pr = pr
        self.merged_in_run = merged_in_run
        """Releases merged by author in this run, which searches miss"""
        self.ignored_suite = ignored_suite
        """Check suite left out with its check runs (a review's own)"""
        self._checks: list[CheckRun] | None = None
        self._suites: list[dict[str, Any]] | None = None
        self._timeline: list[dict[str, Any]] | None = None
        self._authors: dict[int, tuple[str | None, int | None]] = {}

    def suites(self) -> list[dict[str, Any]]:
        if self._suites is None:
            self._suites = [
                suite for suite in self.gh.get_all(
                    f"/repos/{{repo}}/commits/{self.pr.head_sha}"
                    f"/check-suites", key="check_suites")
                if suite["id"] != self.ignored_suite]
        return self._suites

    def merge_problem(self) -> str | None:
        head = f"refs/pr/{self.pr.number}"
        git(self.git_dir, "fetch", "--quiet", "--filter=blob:none", "origin",
            f"+refs/pull/{self.pr.number}/head:{head}")
        if git(self.git_dir, "rev-parse", head) != self.pr.head_sha:
            return "the PR changed during this run"

        merged = subprocess.run(
            ["git", "--git-dir", self.git_dir, "merge-tree", "--write-tree",
             BASE_REF, head], capture_output=True, text=True)
        if merged.returncode == 1:
            return "conflicts with the base branch"
        merged.check_returncode()

        # automerge.py works on HEAD (the merge) and HEAD~1 (the base)
        commit = git(self.git_dir, "-c", "user.name=automerge",
                     "-c", "user.email=automerge@localhost", "commit-tree",
                     merged.stdout.split()[0], "-p", BASE_REF, "-p", head,
                     "-m", f"Merge PR {self.pr.number}")
        git(self.git_dir, "update-ref", "--no-deref", "HEAD", commit)
        return None

    def eligibility(self) -> Eligibility:
        with contextlib.chdir(self.git_dir):
            return evaluate(self.pr.author)

    def release_log(self, crate: str) -> str:
        """Return the hash and title of the commits in the base branch that
        added releases of `crate`, latest first, one per line."""
        return git(self.git_dir, *release_log_args(BASE_REF, crate))

    def merged_by(self, number: int) -> tuple[str | None, int | None]:
        """Return the merge commit of PR `number`, and the ID of the account
        that opened it (both None if it was not merged)."""
        if number not in self._authors:
            try:
                pr = self.gh.request("GET", f"/repos/{{repo}}/pulls/{number}")
            except HTTPError as e:
                if e.code != 404:
                    raise
                pr = {}
            self._authors[number] = (
                (pr["merge_commit_sha"], (pr.get("user") or {}).get("id"))
                if pr.get("merged_at") else (None, None))
        return self._authors[number]

    def published_before(self, crate: str) -> bool:
        if self.pr.author_id is None:
            return False
        for line in self.release_log(crate).splitlines():
            commit, _, title = line.partition(" ")
            match = SQUASHED_RE.search(title)
            # The commit is compared too, in case the number is of a PR in
            # another repository
            if match and (self.merged_by(int(match["pr"]))
                          == (commit, self.pr.author_id)):
                return True
        return False

    def reviews(self) -> list[Review]:
        return [Review(login(review), review["author_association"],
                       review["state"])
                for review in self.gh.get_all(
                    f"/repos/{{repo}}/pulls/{self.pr.number}/reviews")
                if login(review)]

    def checks(self) -> list[CheckRun]:
        if self._checks is None:
            runs = [
                run for run in self.gh.get_all(
                    f"/repos/{{repo}}/commits/{self.pr.head_sha}/check-runs",
                    params={"filter": "latest"}, key="check_runs")
                if self.ignored_suite is None
                or (run.get("check_suite") or {}).get("id")
                != self.ignored_suite]
            self._checks = [
                CheckRun(run["id"], run["name"], run["status"],
                         run["conclusion"],
                         datetime.fromisoformat(run["completed_at"])
                         if run.get("completed_at") else None)
                for run in runs]
            # Workflows create check runs only once their jobs start, so a
            # workflow still queued shows only as an unfinished suite, and
            # one that failed to start only as a failed one. A suite whose
            # failure is that of its check runs is not repeated. Those of
            # other apps are left out, as some never complete.
            explained = {(run.get("check_suite") or {}).get("id")
                         for run in runs
                         if run["status"] == "completed"
                         and run["conclusion"] not in PASSING}
            self._checks += [
                CheckRun(0, f"workflows (suite {suite['id']})",
                         suite["status"], suite["conclusion"])
                for suite in self.suites()
                if (suite.get("app") or {}).get("slug") == "github-actions"
                and (suite["status"] != "completed"
                     or (suite["conclusion"] not in PASSING
                         and suite["id"] not in explained))]
        return self._checks

    def build_annotations(self) -> list[tuple[str, str]]:
        return [(check.name, annotation["message"])
                for check in self.checks() if check.id
                for annotation in self.gh.get_all(
                    f"/repos/{{repo}}/check-runs/{check.id}/annotations")
                if annotation.get("title") == BUILD_ANNOTATION]

    def first_check_at(self) -> datetime | None:
        times = [datetime.fromisoformat(suite["created_at"])
                 for suite in self.suites()]
        return min(times, default=None)

    def timeline(self) -> list[dict[str, Any]]:
        if self._timeline is None:
            self._timeline = self.gh.get_all(
                f"/repos/{{repo}}/issues/{self.pr.number}/timeline")
        return self._timeline

    def last_event(self, *names: str) -> datetime | None:
        """Return when the last event with any of the names happened."""
        times = [datetime.fromisoformat(event["created_at"])
                 for event in self.timeline() if event.get("event") in names]
        return max(times, default=None)

    def changed_at(self) -> datetime | None:
        return self.last_event("ready_for_review", "reopened",
                               "base_ref_changed", "head_ref_force_pushed")

    def drafted_at(self) -> datetime | None:
        return self.last_event("convert_to_draft")

    def approval(self) -> tuple[str, datetime] | None:
        labeled = [event for event in self.timeline()
                   if event.get("event") == "labeled"
                   and (event.get("label") or {}).get("name")
                   == APPROVED_LABEL]
        if not labeled:
            return None
        actor = (labeled[-1].get("actor") or {}).get("login")
        if not actor:
            return None
        try:
            access = self.gh.request(
                "GET", f"/repos/{{repo}}/collaborators/"
                f"{urllib.parse.quote(actor)}/permission")
        except HTTPError as e:
            if e.code == 404:  # Not a collaborator
                return None
            raise
        # Legacy permission: maintain counts as write, triage as read
        if access["permission"] not in ("admin", "write"):
            return None
        return actor, datetime.fromisoformat(labeled[-1]["created_at"])

    def recent_releases(self, author: str, since: datetime) -> int:
        query = (f'repo:{self.gh.repo} is:pr is:merged '
                 f'label:"{MERGED_LABEL}" -label:"{APPROVED_LABEL}" '
                 f'author:{author} '
                 f'merged:>={since:%Y-%m-%dT%H:%M:%SZ}')
        count = 0
        for item in self.gh.get_all("/search/issues", {"q": query},
                                    key="items"):
            for changed in self.gh.get_all(
                    f"/repos/{{repo}}/pulls/{item['number']}/files"):
                match = MANIFEST_RE.match(changed["filename"])
                if (changed["status"] == "added" and match
                        and match["version"] != EXTERNAL):
                    count += 1
        return count + self.merged_in_run.get(author, 0)


class CheckoutPRData(LivePRData):
    """LivePRData of a PR whose merge commit is checked out (in reviews)."""

    def merge_problem(self) -> str | None:
        return None  # Already merged

    def eligibility(self) -> Eligibility:
        return evaluate(self.pr.author)

    def release_log(self, crate: str) -> str:
        return subprocess.run(["git", *release_log_args(BASE, crate)],
                              check=True, capture_output=True,
                              text=True).stdout.strip()


# --- Effects


class WrongIdentity(Exception):
    """The bot posts as another account than --bot-login, so it would not
    recognize its own comments, and would post them again on every run."""


# Log issue pinning, only available through GraphQL
PIN = ("mutation($id: ID!) { pinIssue(input: {issueId: $id}) "
       "{ clientMutationId } }")
UNPIN = ("mutation($id: ID!) { unpinIssue(input: {issueId: $id}) "
         "{ clientMutationId } }")


def open_log(gh: GitHub, bot_login: str, title: str) -> int:
    """Return the number of the open log issue with `title` created by the
    bot. When there is none, create it, pin it, and close the bot's previous
    log issues. Issues by anyone else are ignored, so that they cannot
    capture the log. Pinning is not essential, so its failures are only
    reported."""
    logs = [issue for issue in gh.get_all("/repos/{repo}/issues",
                                          {"state": "open"})
            if "pull_request" not in issue and login(issue) == bot_login
            and issue["title"].startswith(LOG_TITLE + " ")]
    current = [issue["number"] for issue in logs if issue["title"] == title]
    if current:
        return min(current)

    previous = sorted(issue["number"] for issue in logs)
    issue = gh.request("POST", "/repos/{repo}/issues",
                       {"title": title, "body": log_body(previous)})
    if login(issue) != bot_login:
        raise WrongIdentity(f"issues are created as {login(issue)}, not as "
                            f"{bot_login} (--bot-login)")

    for old in logs:
        gh.request("POST", f"/repos/{{repo}}/issues/{old['number']}/comments",
                   {"body": f"Continued in #{issue['number']}."})
        gh.request("PATCH", f"/repos/{{repo}}/issues/{old['number']}",
                   {"state": "closed", "state_reason": "completed"})
    # Unpinned first, as few issues may be pinned at once
    for mutation, pinned in [(UNPIN, old) for old in logs] + [(PIN, issue)]:
        try:
            gh.graphql(mutation, id=pinned["node_id"])
        except OSError as e:
            print(f"WARNING: could not pin or unpin #{pinned['number']}: {e}",
                  file=sys.stderr)
    return issue["number"]


class Bot:
    def __init__(self, gh: GitHub, mode: str, bot_login: str, issue: int):
        self.gh = gh
        self.mode = mode
        self.bot_login = bot_login
        self.issue = issue
        """The log issue"""
        self.logged = previous_decisions(self.gh.get_all(
            f"/repos/{{repo}}/issues/{issue}/comments"), bot_login)

    def post(self, method: str, path: str, body: str) -> None:
        """Post or edit a comment, checking that it is the bot's own."""
        comment = self.gh.request(method, path, {"body": body})
        if login(comment) != self.bot_login:
            raise WrongIdentity(f"comments are posted as {login(comment)}, "
                                f"not as {self.bot_login} (--bot-login)")

    def log(self, pr: PullRequest, decision: Decision) -> None:
        """Log a new decision, or the same one in another mode."""
        if (self.logged.get(pr.number)
                == (pr.head_sha, decision.action, self.mode)):
            return
        self.post("POST", f"/repos/{{repo}}/issues/{self.issue}/comments",
                  log_entry(pr, decision, self.mode))

    def unlabel(self, pr: PullRequest, label: str) -> None:
        """Remove a label, unless someone did it after the PR was listed."""
        try:
            self.gh.request("DELETE", f"/repos/{{repo}}/issues/{pr.number}"
                            f"/labels/" + urllib.parse.quote(label))
        except HTTPError as e:
            if e.code != 404:
                raise

    def label(self, pr: PullRequest, wanted: str | None) -> None:
        """Leave `wanted` as the only label of the bot on the PR (none, if
        `wanted` is None)."""
        for label in LABELS.values():
            if label in pr.labels and label != wanted:
                self.unlabel(pr, label)
        if wanted and wanted not in pr.labels:
            self.gh.request("POST",
                            f"/repos/{{repo}}/issues/{pr.number}/labels",
                            {"labels": [wanted]})

    def comment(self, pr: PullRequest, body: str,
                only_update: bool = False) -> None:
        """Create or update the bot's comment on a PR (only update it, with
        `only_update`)."""
        for comment in self.gh.get_all(
                f"/repos/{{repo}}/issues/{pr.number}/comments"):
            if (login(comment) == self.bot_login
                    and MARKER_RE.search(comment["body"])):
                if comment["body"] != body:
                    self.post(
                        "PATCH",
                        f"/repos/{{repo}}/issues/comments/{comment['id']}",
                        body)
                return
        if not only_update:
            self.post("POST", f"/repos/{{repo}}/issues/{pr.number}/comments",
                      body)

    def remind(self, pr: PullRequest, data: PRData,
               now: datetime) -> str | None:
        """Remind the author of a draft to take it out of draft, if due (on
        mode). It is always a new comment, as edits notify nobody. Return a
        note about it for the summary, if due (both modes)."""
        sent = [datetime.fromisoformat(comment["created_at"])
                for comment in self.gh.get_all(
                    f"/repos/{{repo}}/issues/{pr.number}/comments")
                if login(comment) == self.bot_login
                and (match := REMINDER_RE.search(comment["body"]))
                and match["sha"] == pr.head_sha]
        passed = reminder_due(pr, data, sent, now)
        if not passed:
            return None
        if self.mode == "on":
            self.post("POST", f"/repos/{{repo}}/issues/{pr.number}/comments",
                      reminder_comment(pr, passed, now))
        return (f"reminder {len(sent) + 1} of {len(REMINDER_WAITS)} "
                f"{'posted' if self.mode == 'on' else 'due'}")

    def merge(self, pr: PullRequest, decision: Decision) -> None:
        """Merge the evaluated head of a PR: GitHub refuses it if the PR
        changed since, and enforces the required checks. Must precede
        apply(), which labels and comments the merged PR."""
        self.gh.request("PUT", f"/repos/{{repo}}/pulls/{pr.number}/merge",
                        {"merge_method": "squash", "sha": pr.head_sha,
                         "commit_title": commit_title(pr, decision)})

    def apply(self, pr: PullRequest, decision: Decision) -> None:
        """Label and comment according to a decision (on mode), and log it
        (both modes, except skips)."""
        if decision.action == SKIP:
            # Withdraw an earlier promise to merge
            if (self.mode == "on"
                    and {PENDING_LABEL, COOLING_LABEL} & set(pr.labels)):
                self.label(pr, None)
                self.comment(pr, pr_comment(pr, decision), only_update=True)
            return

        if self.mode == "on":
            self.label(pr, LABELS[decision.action])
            self.comment(pr, pr_comment(pr, decision))
        self.log(pr, decision)


# Author of PRs by deleted accounts, which maintain no crate
DELETED_AUTHOR = "(deleted)"


def pull_request(data: dict[str, Any]) -> PullRequest:
    return PullRequest(number=data["number"], title=data["title"],
                       author=login(data) or DELETED_AUTHOR,
                       head_sha=data["head"]["sha"], draft=data["draft"],
                       labels=[label["name"] for label in data["labels"]],
                       created_at=datetime.fromisoformat(data["created_at"]),
                       author_id=(data.get("user") or {}).get("id"))


# Row of the summary: PR number, author, decision, reasons and releases
Row = tuple[int, str, str, str, list[str]]


def milestones(decision: Decision) -> list[str]:
    """Return the releases a decision is about, when known (they are not for
    PRs skipped before being evaluated, e.g. drafts)."""
    if not decision.eligibility:
        return []
    return [f"{crate}={version}"
            for crate, version in decision.eligibility.releases]


def summary(rows: list[Row], mode: str) -> str:
    """Return a Markdown table of the rows, with one line per release (the
    PR is repeated for PRs with several releases)."""
    lines = [f"## Auto-merge ({mode})", "",
             "| PR | Author | Release | Decision | Reasons |",
             "|---|---|---|---|---|"]
    for number, author, action, reasons, releases in rows:
        for release in releases or [""]:
            lines.append(f"| {number} | `{author}` | {release} | {action} | "
                         f"{neutralize(reasons).replace('|', '/')} |")
    return "\n".join(lines) + "\n"


def process(prs: list[dict[str, Any]],
            pr_data: Callable[[PullRequest, dict[str, int]], PRData],
            bot: Bot, fetch_base: Callable[[], None],
            now: datetime) -> tuple[list[Row], int]:
    """Decide and act on every PR (as listed by the API), oldest first.
    Return the rows of the summary and the number of errors."""
    rows = []
    errors = 0
    merged_in_run: dict[str, int] = {}
    stale_base = False
    for data in prs:
        number = data["number"]
        author = login(data) or DELETED_AUTHOR
        if stale_base:
            rows.append((number, author, "not processed",
                         "the base branch could not be fetched after a "
                         "merge", []))
            continue
        try:
            pr = pull_request(data)
            facts = pr_data(pr, merged_in_run)
            decision = decide(pr, facts, now)
            if decision.action == MERGE and bot.mode == "on":
                bot.merge(pr, decision)
                # Recorded before anything else can fail: the rate limit must
                # count it, and later PRs must be evaluated against the base
                # including it (e.g. to notice a duplicate), or not at all in
                # this run. Labelling it first makes later runs count it too.
                # Approved PRs do not count, as if merged by hand.
                if (decision.eligibility.kind == RELEASES
                        and not decision.approved_by):
                    merged_in_run[pr.author] = (
                        merged_in_run.get(pr.author, 0)
                        + len(decision.eligibility.releases))
                stale_base = True
                try:
                    bot.apply(pr, decision)
                finally:
                    fetch_base()
                    stale_base = False
            else:
                bot.apply(pr, decision)
                note = bot.remind(pr, facts, now) if pr.draft else None
                if note:
                    decision.reasons.append(note)
            rows.append((number, author, decision.action,
                         "; ".join(decision.reasons), milestones(decision)))
        except WrongIdentity:
            raise  # Every comment would be posted again on every run
        except Exception as e:
            # Any failure leaves the PR alone (unmerged, unless it was merged
            # just before) and the others are still processed
            traceback.print_exc()
            errors += 1
            rows.append((number, author, "error",
                         f"{type(e).__name__}: {e}", []))
    return rows, errors


def review(gh: GitHub, number: int, now: datetime) -> str:
    """Return the review of PR `number`: what the bot would decide now, were
    it out of draft. The PR merge commit must be checked out, as HEAD."""
    pr = pull_request(gh.request("GET", f"/repos/{{repo}}/pulls/{number}"))
    draft = pr.draft
    pr.draft = False
    # The head that was checked out, even if the PR changed since
    pr.head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD^2"], check=True, capture_output=True,
        text=True).stdout.strip()

    run = os.environ.get("GITHUB_RUN_ID")
    own = (gh.request("GET", f"/repos/{{repo}}/actions/runs/{run}")
           ["check_suite_id"] if run else None)
    decision = decide(pr, CheckoutPRData(gh, "", pr, {}, own), now)
    return (f"Auto-merge review: PR {pr.number}"
            f"{' (as if out of draft)' if draft else ''} "
            f"{verdict(decision, merged=False)}.\n"
            f"{describe(decision, escape=lambda text: text)}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--base")
    parser.add_argument("--mode", choices=["dry-run", "on"])
    parser.add_argument("--bot-login")
    parser.add_argument("--log-period", choices=PERIODS, default="year")
    parser.add_argument("--review", type=int, metavar="PR")
    args = parser.parse_args()

    gh = GitHub(args.repo, os.environ["GH_TOKEN"])
    now = datetime.now(timezone.utc)
    if args.review:
        print(review(gh, args.review, now))
        return 0
    if not (args.base and args.mode and args.bot_login):
        parser.error("--base, --mode and --bot-login are required, "
                     "unless with --review")
    issue = open_log(gh, args.bot_login, log_title(args.log_period, now))
    bot = Bot(gh, args.mode, args.bot_login, issue)

    with tempfile.TemporaryDirectory() as git_dir:
        def fetch_base() -> None:
            # Without file contents, which git fetches when needed
            git(git_dir, "fetch", "--quiet", "--filter=blob:none", "origin",
                f"+refs/heads/{args.base}:{BASE_REF}")

        git(git_dir, "init", "--quiet", "--bare")
        git(git_dir, "remote", "add", "origin",
            f"https://github.com/{args.repo}.git")
        fetch_base()

        rows, errors = process(
            gh.get_all("/repos/{repo}/pulls",
                       {"state": "open", "base": args.base,
                        "sort": "created", "direction": "asc"}),
            lambda pr, merged_in_run: LivePRData(gh, git_dir, pr,
                                                 merged_in_run),
            bot, fetch_base, now)

    text = summary(rows, args.mode)
    print(text)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(text)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
