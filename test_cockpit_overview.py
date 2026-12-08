"""Offline tests for the read-only cockpit overview. Author: Ralf.

ATQ and GitHub are replaced by synthetic read adapters; the GitHub client is
exercised against a fake opener, so no test touches the network.
"""

from contextlib import redirect_stderr
from io import BytesIO, StringIO
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, Mock, patch
import urllib.error
from urllib.parse import parse_qs, urlsplit

from cockpit_overview import (MAX_GITHUB_REQUESTS, MAX_PULLS_PER_REPO, PAGE_SIZE,
                              AtqReaderNotConfigured, Overview, atq_http_tasks,
                              github_public_pull, github_public_pulls)
from dev_web import Relay, main, web_app
from test_dev_web import CHAT_KEY, PASSWORD, Harness, call


NOW = 1_700_000_000


def pull(number, head, state="open", merged=False, draft=False, title="PR", head_repo="acme/web"):
    return {"number": number, "title": title, "state": state, "draft": draft, "merged": merged,
            "merged_at": "2026-12-01T00:00:00Z" if merged else None,
            "updated_at": "2026-12-01T00:00:00Z", "head_ref": head, "head_repo": head_repo,
            "url": f"https://github.example/pr/{number}"}


def listed(pulls, complete=True):
    return {"pulls": list(pulls), "complete": complete}


TASKS = [
    {"id": "3a62bba4", "status": "running", "title": "Overview slice", "repo": "acme/web",
     "last_activity": NOW - 60, "branch": "codex/ralf-3a62bba4", "pr_numbers": [6]},
    # A branch but no pr_numbers: PR #5 has this head branch, but that is not a link.
    {"id": "516d647a", "status": "done", "title": "Briefs", "repo": "acme/web",
     "last_activity": "2026-12-01T10:00:00Z", "branch": "feature/briefs"},
    {"id": "77777777", "repo": "acme/api"},          # ATQ reported no status/title/activity/links
    {"id": "88888888", "status": "queued"},           # no repo
    {"id": "99999999", "status": "queued", "repo": "../etc"},
    {"id": "aaaaaaaa", "repo": "acme/web"},          # no links: never guessed from the ID
    {"status": "orphan"},                              # malformed: no id
]
PULLS = {
    "acme/web": [pull(6, "codex/ralf-3a62bba4"), pull(5, "feature/briefs", "closed", merged=True),
                 pull(4, "codex/ralf-aaaaaaaa", "closed"), pull(3, "unrelated"),
                 # Same branch name from a fork must not attach to 516d647a.
                 pull(8, "feature/briefs", head_repo="mallory/web"),
                 # Head repo unknown (deleted fork): not attachable.
                 pull(9, "codex/ralf-3a62bba4", head_repo=None)],
    "acme/api": [],
}


class OverviewSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.list_tasks = Mock(side_effect=lambda principal: list(TASKS))
        self.list_pulls = Mock(side_effect=lambda repo: listed(PULLS[repo]))
        self.overview = Overview(self.list_tasks, self.list_pulls, clock=lambda: NOW)

    def test_ledger_rows_join_pull_requests_and_report_freshness(self):
        snap = self.overview.snapshot("developer")
        self.list_tasks.assert_called_once_with("developer")
        self.assertEqual(sorted(c.args[0] for c in self.list_pulls.call_args_list),
                         ["acme/api", "acme/web"])  # each repo fetched once
        self.assertFalse(snap["cached"])
        self.assertEqual(snap["atq"], {"status": "ok", "fetched_at": NOW, "detail": None,
                                       "page": 0, "page_size": PAGE_SIZE, "first": 1,
                                       "received": 7, "malformed": 1, "has_more": False})
        rows = {row["task_id"]: row for row in snap["rows"]}
        self.assertEqual(list(rows), ["3a62bba4", "516d647a", "77777777", "88888888", "99999999",
                                      "aaaaaaaa"])
        first = rows["3a62bba4"]
        self.assertEqual((first["status"], first["title"], first["repo"], first["last_activity"]),
                         ("running", "Overview slice", "acme/web", NOW - 60))
        self.assertEqual([(p["number"], p["link"]) for p in first["pulls"]], [(6, "atq")])
        self.assertEqual((first["pulls_complete"], first["pulls_missing"]), (True, []))
        # A matching head branch is not an ATQ link: the association is unavailable.
        for task_id in ("516d647a", "aaaaaaaa"):
            with self.subTest(task=task_id):
                self.assertEqual((rows[task_id]["pulls_status"], rows[task_id]["pulls"]),
                                 ("no_link", None))
        # Missing fields stay missing; nothing is filled in.
        sparse = rows["77777777"]
        self.assertEqual((sparse["status"], sparse["title"], sparse["last_activity"]),
                         (None, None, None))
        self.assertEqual((sparse["pulls_status"], sparse["pulls"]), ("no_link", None))
        self.assertEqual(rows["88888888"]["pulls_status"], "no_repo")
        self.assertEqual(rows["99999999"]["pulls_status"], "invalid_repo")
        github = {source["repo"]: source for source in snap["github"]}
        self.assertEqual((github["acme/web"]["fetched_at"], github["acme/web"]["complete"],
                          github["acme/web"]["open_complete"]), (NOW, True, True))
        self.assertEqual(github["acme/web"]["state_unknown"], [])
        # #6 is linked by ATQ; the other open PRs are listed as unlinked, not attached.
        self.assertEqual([p["number"] for p in github["acme/web"]["unlinked_open"]], [3, 8, 9])

    def test_partial_or_malformed_github_lists_are_flagged(self):
        cases = ((listed(PULLS["acme/web"], complete=False), "ok", False),
                 ({"pulls": PULLS["acme/web"]}, "ok", False),       # completeness not stated
                 (PULLS["acme/web"], "unavailable", False))         # not the adapter contract
        for case, (result, status, complete) in enumerate(cases):
            with self.subTest(case=case):
                snap = Overview(Mock(return_value=TASKS[:1]), Mock(return_value=result),
                                clock=lambda: NOW).snapshot("developer")
                self.assertEqual((snap["github"][0]["status"], snap["github"][0]["complete"]),
                                 (status, complete))
                row = snap["rows"][0]
                if status == "ok":
                    self.assertEqual(([p["number"] for p in row["pulls"]], row["pulls_complete"]),
                                     ([6], False))
                else:
                    self.assertEqual(row["pulls_detail"], "GitHub reader returned an unexpected result")
        oversized = listed(pull(n, "x") for n in range(MAX_PULLS_PER_REPO + 1))
        snap = Overview(Mock(return_value=TASKS[:1]), Mock(return_value=oversized)).snapshot("p")
        self.assertIs(snap["github"][0]["complete"], False)

    def test_malformed_github_records_are_counted_and_mark_the_list_incomplete(self):
        result = listed([pull(6, "codex/ralf-3a62bba4"), {"title": "no number"}, "junk"])
        snap = Overview(Mock(return_value=TASKS[:1]), Mock(return_value=result),
                        clock=lambda: NOW).snapshot("developer")
        source = snap["github"][0]
        self.assertEqual((source["status"], source["malformed"], source["complete"]),
                         ("ok", 2, False))
        row = snap["rows"][0]
        self.assertEqual(([p["number"] for p in row["pulls"]], row["pulls_complete"]), ([6], False))

    def test_all_malformed_atq_records_are_reported_not_shown_as_empty(self):
        snap = Overview(Mock(return_value=[{"status": "x"}, "junk"]), self.list_pulls,
                        clock=lambda: NOW).snapshot("developer")
        self.assertEqual((snap["rows"], snap["atq"]["received"], snap["atq"]["malformed"]),
                         ([], 2, 2))

    def test_pages_reach_every_task_and_fetch_every_visible_repo(self):
        tasks = [{"id": f"t{n:03}", "repo": f"acme/r{n:03}", "pr_numbers": []}
                 for n in range(PAGE_SIZE * 2 + 3)]
        list_pulls = Mock(side_effect=lambda repo: listed([]))
        overview = Overview(lambda principal: iter(tasks), list_pulls, clock=lambda: NOW)
        expectations = ((0, 0, PAGE_SIZE, True), (1, PAGE_SIZE, PAGE_SIZE, True),
                        (2, PAGE_SIZE * 2, 3, False), (3, PAGE_SIZE * 3, 0, False))
        for page, start, count, more in expectations:
            with self.subTest(page=page):
                list_pulls.reset_mock()
                snap = overview.snapshot("developer", page)
                ids = [row["task_id"] for row in snap["rows"]]
                self.assertEqual(ids, [task["id"] for task in tasks[start:start + count]])
                self.assertEqual((snap["atq"]["first"], snap["atq"]["received"],
                                  snap["atq"]["has_more"]), (start + 1, count, more))
                # Every repo visible on the page is fetched; none is skipped for a cap.
                self.assertEqual(sorted(c.args[0] for c in list_pulls.call_args_list),
                                 sorted(task["repo"] for task in tasks[start:start + count]))
                self.assertTrue(all(row["pulls_status"] == "ok" for row in snap["rows"]))

    def test_only_atq_pr_links_associate_pulls_with_tasks(self):
        shared = "feature/reused"
        tasks = [{"id": "old", "repo": "acme/web", "branch": shared},
                 {"id": "new", "repo": "acme/web", "branch": shared},
                 {"id": "linked", "repo": "acme/web", "branch": shared, "pr_numbers": [21, 99]},
                 {"id": "none", "repo": "acme/web", "branch": shared, "pr_numbers": []},
                 {"id": "junk", "repo": "acme/web", "branch": shared, "pr_numbers": ["21"]}]
        result = listed([pull(20, shared, "closed", merged=True), pull(21, shared)])
        snap = Overview(Mock(return_value=tasks), Mock(return_value=result),
                        clock=lambda: NOW).snapshot("developer")
        rows = {row["task_id"]: row for row in snap["rows"]}
        # Branch reuse: a same-repo head branch match is not a link, so nothing is attached.
        for task_id in ("old", "new", "junk"):
            with self.subTest(task=task_id):
                self.assertIsNone(rows[task_id]["pr_numbers"])
                self.assertEqual((rows[task_id]["pulls_status"], rows[task_id]["pulls"],
                                  rows[task_id]["pulls_missing"]), ("no_link", None, None))
        # ATQ's explicit link is the only association; an absent PR is reported, not guessed.
        linked = rows["linked"]
        self.assertEqual([(p["number"], p["link"]) for p in linked["pulls"]], [(21, "atq")])
        self.assertEqual(linked["pulls_missing"], [99])
        self.assertEqual((rows["none"]["pulls"], rows["none"]["pulls_missing"]), ([], []))
        # The underlying records are not mutated by the join.
        self.assertNotIn("link", result["pulls"][0])
        # #21 is open: ATQ's link to "linked" removes it from the unlinked list; a branch
        # match alone does not.
        self.assertEqual(snap["github"][0]["unlinked_open"], [])
        result = listed([pull(21, shared)])
        snap = Overview(Mock(return_value=tasks[:2]), Mock(return_value=result),
                        clock=lambda: NOW).snapshot("developer")
        self.assertEqual([p["number"] for p in snap["github"][0]["unlinked_open"]], [21])

    def test_atq_linked_pull_outside_the_listing_is_looked_up_by_number(self):
        tasks = [{"id": "old", "repo": "acme/web", "pr_numbers": [2, 3, 4, 5]},
                 {"id": "also", "repo": "acme/web", "pr_numbers": [2]}]
        found = {2: pull(2, "feature/old", "closed", merged=True),
                 3: pull(30, "wrong-number")}           # answer for a different PR: ignored

        def get_pull(repo, number):
            if number == 5:
                raise TimeoutError()
            return found.get(number)                    # 4: nothing returned

        get_pull = Mock(side_effect=get_pull)
        ticks = iter(range(NOW, NOW + 100))
        snap = Overview(Mock(return_value=tasks), Mock(return_value=listed([], complete=False)),
                        get_pull=get_pull, clock=lambda: next(ticks)).snapshot("developer")
        # Clock reads: ATQ (NOW), the listing (NOW + 1), the successful lookup of #2
        # (NOW + 2), then generated_at. The later lookup does not refresh the list's
        # fetch time; it has its own. Failed lookups record no time.
        source = snap["github"][0]
        self.assertEqual((snap["atq"]["fetched_at"], source["fetched_at"],
                          source["lookups_fetched_at"], snap["generated_at"]),
                         (NOW, NOW + 1, NOW + 2, NOW + 3))
        self.assertIsNone(snap["github_requests"])  # this mock reader is not budgeted
        # Each missing number is looked up once, read-only, even when two tasks link it.
        self.assertEqual([c.args for c in get_pull.call_args_list],
                         [("acme/web", 2), ("acme/web", 3), ("acme/web", 4), ("acme/web", 5)])
        rows = {row["task_id"]: row for row in snap["rows"]}
        self.assertEqual([(p["number"], p["merged"], p["link"]) for p in rows["old"]["pulls"]],
                         [(2, True, "atq")])
        self.assertEqual(rows["old"]["pulls_missing"], [3, 4, 5])
        self.assertEqual([p["number"] for p in rows["also"]["pulls"]], [2])
        self.assertEqual(snap["github"][0]["looked_up"], [2])
        # Without a lookup the link stays reported as missing, not guessed.
        snap = Overview(Mock(return_value=tasks), Mock(return_value=listed([])),
                        clock=lambda: NOW).snapshot("developer")
        self.assertEqual(snap["rows"][0]["pulls_missing"], [2, 3, 4, 5])

    def test_pull_without_state_is_reported_and_open_list_not_claimed_complete(self):
        stateless = pull(30, "unrelated")
        stateless["state"] = None
        del stateless["merged"]
        snap = Overview(Mock(return_value=TASKS[1:2]),  # links nothing, so #6 is unlinked
                        Mock(return_value=listed([pull(6, "codex/ralf-3a62bba4"), stateless])),
                        clock=lambda: NOW).snapshot("developer")
        source = snap["github"][0]
        self.assertEqual((source["complete"], source["open_complete"], source["state_unknown"],
                          [p["number"] for p in source["unlinked_open"]]), (True, False, [30], [6]))

    def test_repo_spellings_differing_in_case_share_one_fetch_and_one_link_set(self):
        tasks = [{"id": "upper", "repo": "Acme/Web", "pr_numbers": [6]},
                 {"id": "lower", "repo": "acme/web", "branch": "unrelated"}]
        list_pulls = Mock(return_value=listed([pull(6, "codex/ralf-3a62bba4"),
                                               pull(3, "unrelated")]))
        snap = Overview(Mock(return_value=tasks), list_pulls, clock=lambda: NOW).snapshot("p")
        list_pulls.assert_called_once_with("Acme/Web")
        rows = {row["task_id"]: row for row in snap["rows"]}
        self.assertEqual((rows["upper"]["repo"], rows["lower"]["repo"]), ("Acme/Web", "acme/web"))
        self.assertEqual([(p["number"], p["link"]) for p in rows["upper"]["pulls"]], [(6, "atq")])
        self.assertEqual((rows["lower"]["pulls_status"], rows["lower"]["pulls"]),
                         ("no_link", None))
        # #6 is explicitly linked under the other spelling, so it is not also "unlinked".
        self.assertEqual(len(snap["github"]), 1)
        self.assertEqual([p["number"] for p in snap["github"][0]["unlinked_open"]], [3])

    def test_unknown_merge_status_stays_unknown(self):
        record = pull(5, "feature/briefs", "closed")
        del record["merged"]
        tasks = [{"id": "x", "repo": "acme/web", "pr_numbers": [5]}]
        snap = Overview(Mock(return_value=tasks), Mock(return_value=listed([record])),
                        clock=lambda: NOW).snapshot("developer")
        self.assertIsNone(snap["rows"][0]["pulls"][0]["merged"])

    def test_every_snapshot_fetches_live_without_caching(self):
        snap = self.overview.snapshot("developer")
        self.assertEqual([(p["number"], p["merged"]) for p in snap["rows"][0]["pulls"]],
                         [(6, False)])
        original = PULLS["acme/web"][0]
        PULLS["acme/web"][0] = pull(6, "codex/ralf-3a62bba4", "closed", merged=True)
        self.addCleanup(PULLS["acme/web"].__setitem__, 0, original)
        snap = self.overview.snapshot("developer")
        self.assertEqual(self.list_tasks.call_count, 2)
        self.assertEqual(self.list_pulls.call_count, 4)
        self.assertEqual([(p["number"], p["merged"]) for p in snap["rows"][0]["pulls"]],
                         [(6, True)])

    def test_unavailable_atq_shows_no_rows_and_skips_github(self):
        for overview, detail in ((Overview(None, self.list_pulls), "No ATQ read adapter is configured"),
                                 (Overview(Mock(side_effect=TimeoutError()), self.list_pulls),
                                  "ATQ read failed (TimeoutError)")):
            with self.subTest(detail=detail):
                snap = overview.snapshot("developer")
                self.assertEqual((snap["atq"]["status"], snap["atq"]["fetched_at"],
                                  snap["atq"]["detail"]), ("unavailable", None, detail))
                self.assertEqual((snap["rows"], snap["github"]), ([], []))
        self.list_pulls.assert_not_called()

    def test_unavailable_github_is_reported_per_repo_not_guessed(self):
        def flaky(repo):
            if repo == "acme/api":
                raise ConnectionError()
            return listed(PULLS[repo])
        snap = Overview(self.list_tasks, flaky, clock=lambda: NOW).snapshot("developer")
        rows = {row["task_id"]: row for row in snap["rows"]}
        self.assertEqual((rows["77777777"]["pulls_status"], rows["77777777"]["pulls"],
                          rows["77777777"]["pulls_detail"]),
                         ("unavailable", None, "GitHub read failed (ConnectionError)"))
        self.assertEqual(rows["3a62bba4"]["pulls_status"], "ok")
        github = {source["repo"]: source for source in snap["github"]}
        self.assertIsNone(github["acme/api"]["fetched_at"])
        snap = Overview(self.list_tasks, None).snapshot("developer")
        self.assertEqual({row["pulls_detail"] for row in snap["rows"] if row["repo"] == "acme/web"},
                         {"No GitHub read adapter is configured"})


class FakeReply(BytesIO):
    def __init__(self, payload, link=None, headers=None):
        super().__init__(json.dumps(payload).encode())
        self.headers = dict(headers or {}, **({"Link": link} if link else {}))


def pages(*replies):
    opener = MagicMock(side_effect=list(replies))
    return opener


class GitHubReaderTests(unittest.TestCase):
    API = "https://github.example"

    def test_public_reader_follows_pages_with_unauthenticated_gets(self):
        first = [{"number": 6, "title": "Overview", "state": "closed", "draft": False,
                  "merged_at": "2026-12-02T00:00:00Z", "updated_at": "2026-12-02T00:00:00Z",
                  "head": {"ref": "codex/ralf-3a62bba4", "repo": {"full_name": "acme/web"}},
                  "html_url": "https://x/6"},
                 {"number": 7, "state": "open", "merged_at": None,
                  "head": {"ref": "b", "repo": None}}]
        second = [{"number": 7, "state": "open", "merged_at": None},      # repeated across pages
                  {"number": 2, "state": "closed", "head": {"ref": "c"}}]  # merged_at omitted
        opener = pages(FakeReply([]),  # open-PR pass
                       FakeReply(first, f'<{self.API}/repositories/1/pulls?page=2>; rel="next"'),
                       FakeReply(second))
        result = github_public_pulls("acme/web", api=self.API, opener=opener)
        self.assertEqual(opener.call_count, 3)
        for call_args in opener.call_args_list:
            request = call_args.args[0]
            self.assertEqual(request.get_method(), "GET")
            self.assertIsNone(request.data)
            self.assertNotIn("Authorization", request.headers)
        for index, state in ((0, "state=open"), (1, "state=all")):
            url = opener.call_args_list[index].args[0].full_url
            self.assertTrue(url.startswith(f"{self.API}/repos/acme/web/pulls?"))
            self.assertIn(state, url)
        self.assertEqual(opener.call_args_list[2].args[0].full_url,
                         f"{self.API}/repositories/1/pulls?page=2")
        self.assertEqual((result["complete"], result["open_complete"]), (True, True))
        self.assertEqual([(p["number"], p["merged"], p["head_ref"], p["head_repo"])
                          for p in result["pulls"]],
                         [(6, True, "codex/ralf-3a62bba4", "acme/web"), (7, False, "b", None),
                          (2, None, "c", None)])

    def test_public_reader_reports_incomplete_when_pages_remain(self):
        more = f'<{self.API}/repositories/1/pulls?page=2>; rel="next"'
        opener = pages(FakeReply([{"number": 1}], more), FakeReply([{"number": 2}], more))
        result = github_public_pulls("acme/web", api=self.API, opener=opener, max_pages=1)
        self.assertEqual(([p["number"] for p in result["pulls"]], result["complete"],
                          result["open_complete"]), ([1, 2], False, False))

    def test_open_prs_older_than_the_history_window_are_still_fetched_and_joined(self):
        more = f'<{self.API}/repositories/1/pulls?page=2>; rel="next"'
        old_open = {"number": 1, "state": "open", "merged_at": None,
                    "head": {"ref": "codex/ralf-3a62bba4", "repo": {"full_name": "acme/web"}}}
        newer = {"number": 50, "state": "closed", "merged_at": None,
                 "head": {"ref": "x", "repo": {"full_name": "acme/web"}}}

        def opener(request, timeout):
            state = parse_qs(urlsplit(request.full_url).query)["state"]
            # The history pass is cut off before reaching #1; only the open pass returns it.
            return FakeReply([old_open]) if state == ["open"] else FakeReply([newer], more)

        result = github_public_pulls("acme/web", api=self.API, opener=opener, max_pages=1)
        self.assertEqual(([p["number"] for p in result["pulls"]], result["complete"],
                          result["open_complete"]), ([1, 50], False, True))
        tasks = [{"id": "old", "repo": "acme/web", "pr_numbers": [1]}]
        snap = Overview(Mock(return_value=tasks), Mock(return_value=result),
                        clock=lambda: NOW).snapshot("developer")
        source, row = snap["github"][0], snap["rows"][0]
        self.assertEqual((source["complete"], source["open_complete"]), (False, True))
        self.assertEqual(([p["number"] for p in row["pulls"]], row["pulls_complete"]), ([1], False))

    def test_multi_page_open_list_is_complete_only_when_the_history_is(self):
        # #1 was open, but a PR on the first open page closed before page 2 was served,
        # shifting #1 onto page 1 after it had been read: the open pass never saw it.
        def opener_for(history):
            def opener(request, timeout):
                url = request.full_url
                if "state=open" in url:
                    return FakeReply([{"number": 3, "state": "open", "merged_at": None}],
                                     f'<{self.API}/open2>; rel="next"')
                if url == f"{self.API}/open2":
                    return FakeReply([])
                return history(url)
            return opener

        def capped(url):
            return FakeReply([{"number": 9, "state": "closed", "merged_at": None}],
                             f'<{self.API}/all-next>; rel="next"')

        def failed(url):
            raise TimeoutError()

        def full(url):
            if url == f"{self.API}/all-next":
                return FakeReply([{"number": 1, "state": "open", "merged_at": None}])
            return FakeReply([{"number": 3, "state": "open", "merged_at": None}],
                             f'<{self.API}/all-next>; rel="next"')

        for name, history, complete in (("capped", capped, False), ("failed", failed, False),
                                        ("full", full, True)):
            with self.subTest(history=name):
                result = github_public_pulls("acme/web", api=self.API,
                                             opener=opener_for(history), max_pages=2)
                self.assertEqual((result["complete"], result["open_complete"]),
                                 (complete, False))
                source = Overview(Mock(return_value=TASKS[1:2]), Mock(return_value=result),
                                  clock=lambda: NOW).snapshot("developer")["github"][0]
                # Only a fully read history vouches for the open list.
                self.assertEqual((source["complete"], source["open_complete"]),
                                 (complete, complete))
                if complete:
                    self.assertEqual([p["number"] for p in source["unlinked_open"]], [1, 3])

    def test_pr_merged_between_passes_shows_the_later_merged_record(self):
        head = {"ref": "codex/ralf-3a62bba4", "repo": {"full_name": "acme/web"}}
        opened = {"number": 6, "state": "open", "merged_at": None, "head": head}
        merged = {"number": 6, "state": "closed", "merged_at": "2026-12-02T00:00:00Z",
                  "head": head}
        result = github_public_pulls("acme/web", api=self.API,
                                     opener=pages(FakeReply([opened]), FakeReply([merged])))
        self.assertEqual([(p["number"], p["state"], p["merged"]) for p in result["pulls"]],
                         [(6, "closed", True)])
        snap = Overview(Mock(return_value=TASKS[:1]), Mock(return_value=result),
                        clock=lambda: NOW).snapshot("developer")
        self.assertEqual([(p["number"], p["merged"]) for p in snap["rows"][0]["pulls"]],
                         [(6, True)])
        self.assertEqual(snap["github"][0]["unlinked_open"], [])

    def test_failed_history_pass_keeps_open_prs_and_marks_history_incomplete(self):
        opened = {"number": 6, "state": "open", "merged_at": None,
                  "head": {"ref": "codex/ralf-3a62bba4", "repo": {"full_name": "acme/web"}}}
        opener = pages(FakeReply([opened]), TimeoutError())
        result = github_public_pulls("acme/web", api=self.API, opener=opener)
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(([p["number"] for p in result["pulls"]], result["complete"],
                          result["open_complete"], result["history_error"]),
                         ([6], False, True, "TimeoutError"))
        snap = Overview(Mock(return_value=TASKS[:1]), Mock(return_value=result),
                        clock=lambda: NOW).snapshot("developer")
        source, row = snap["github"][0], snap["rows"][0]
        self.assertEqual((source["status"], source["fetched_at"], source["complete"],
                          source["open_complete"]), ("ok", NOW, False, True))
        self.assertIn("history read failed (TimeoutError)", source["detail"])
        self.assertEqual((row["pulls_status"], [p["number"] for p in row["pulls"]],
                          row["pulls_complete"]), ("ok", [6], False))

    def test_failed_later_open_page_keeps_fetched_prs_and_joins_them(self):
        linked = {"number": 6, "state": "open", "merged_at": None,
                  "head": {"ref": "codex/ralf-3a62bba4", "repo": {"full_name": "acme/web"}}}
        other = {"number": 3, "state": "open", "merged_at": None}
        more = f'<{self.API}/open2>; rel="next"'
        tasks = [{"id": "3a62bba4", "repo": "acme/web", "pr_numbers": [6]}]
        # Page 1 of the open listing succeeds; page 2 is refused by the one-request
        # budget, or fails outright. Either way page 1's PRs are kept.
        for name, limit, page2 in (("budget", 1, FakeReply([])),
                                   ("error", MAX_GITHUB_REQUESTS, TimeoutError())):
            with self.subTest(failure=name):
                opener = pages(FakeReply([linked, other], more), page2)
                snap = Overview(Mock(return_value=tasks), self.budgeted(opener),
                                clock=lambda: NOW,
                                github_request_limit=limit).snapshot("developer")
                self.assertEqual(opener.call_count, 1 if name == "budget" else 2)
                source, row = snap["github"][0], snap["rows"][0]
                self.assertEqual((source["status"], source["fetched_at"], source["complete"],
                                  source["open_complete"]), ("ok", NOW, False, False))
                self.assertIn("GitHub open-PR listing incomplete", source["detail"])
                self.assertIn("request budget" if name == "budget" else "TimeoutError",
                              source["detail"])
                self.assertEqual([p["number"] for p in source["unlinked_open"]], [3])
                self.assertEqual((row["pulls_status"],
                                  [(p["number"], p["link"]) for p in row["pulls"]],
                                  row["pulls_missing"], row["pulls_complete"]),
                                 ("ok", [(6, "atq")], [], False))
        # A failure on the first page still leaves nothing to show: unavailable.
        snap = Overview(Mock(return_value=tasks), self.budgeted(pages(TimeoutError())),
                        clock=lambda: NOW).snapshot("developer")
        self.assertEqual((snap["github"][0]["status"], snap["github"][0]["fetched_at"]),
                         ("unavailable", None))

    def test_public_lookup_fetches_one_pull_by_number_with_an_unauthenticated_get(self):
        item = {"number": 2, "state": "closed", "merged_at": "2026-01-02T00:00:00Z",
                "head": {"ref": "feature/old", "repo": {"full_name": "acme/web"}}}
        opener = pages(FakeReply(item))
        record = github_public_pull("acme/web", 2, api=self.API, opener=opener)
        request = opener.call_args.args[0]
        self.assertEqual((request.full_url, request.get_method(), request.data),
                         (f"{self.API}/repos/acme/web/pulls/2", "GET", None))
        self.assertNotIn("Authorization", request.headers)
        self.assertEqual((record["number"], record["merged"]), (2, True))
        self.assertIs(github_public_pulls.get_pull, github_public_pull)
        opener = Mock()
        for repo, number in (("../x", 2), ("acme/web", 0), ("acme/web", "2"), ("acme/web", True)):
            with self.subTest(repo=repo, number=number), self.assertRaises(ValueError):
                github_public_pull(repo, number, opener=opener)
        with self.assertRaises(ValueError):  # a list is not a single PR
            github_public_pull("acme/web", 2, api=self.API, opener=pages(FakeReply([item])))
        opener.assert_not_called()

    def test_overview_resolves_old_linked_pull_with_the_built_in_reader(self):
        old = {"number": 2, "state": "closed", "merged_at": "2026-01-02T00:00:00Z",
               "head": {"ref": "feature/old", "repo": {"full_name": "acme/web"}}}
        more = f'<{self.API}/repositories/1/pulls?page=2>; rel="next"'

        def opener(request, timeout):
            if request.full_url.endswith("/pulls/2"):
                return FakeReply(old)
            return FakeReply([], more if "state=all" in request.full_url else None)

        def list_pulls(repo):
            return github_public_pulls(repo, api=self.API, opener=opener, max_pages=1)

        list_pulls.get_pull = lambda repo, number: github_public_pull(
            repo, number, api=self.API, opener=opener)
        tasks = [{"id": "old", "repo": "acme/web", "pr_numbers": [2]}]
        row = Overview(Mock(return_value=tasks), list_pulls,
                       clock=lambda: NOW).snapshot("developer")["rows"][0]
        self.assertEqual([(p["number"], p["merged"], p["link"]) for p in row["pulls"]],
                         [(2, True, "atq")])
        self.assertEqual(row["pulls_missing"], [])

    def budgeted(self, opener):
        """The built-in readers as dev_web would wire them, against a fake opener."""
        def list_pulls(repo, *, budget):
            return github_public_pulls(repo, api=self.API, opener=opener, budget=budget)

        def get_pull(repo, number, *, budget):
            return github_public_pull(repo, number, api=self.API, opener=opener, budget=budget)

        list_pulls.accepts_budget = get_pull.accepts_budget = True
        list_pulls.get_pull = get_pull
        return list_pulls

    def test_github_requests_are_bounded_per_snapshot_and_exhaustion_is_reported(self):
        requests = []

        def opener(request, timeout):
            requests.append(request.full_url)
            if request.full_url.endswith("/pulls/7"):
                return FakeReply({"number": 7, "state": "closed",
                                  "merged_at": "2026-01-02T00:00:00Z"})
            return FakeReply([])

        # The built-in lookup is sent through the shared budget and counted.
        tasks = [{"id": "a", "repo": "acme/a", "pr_numbers": [7]}]
        snap = Overview(Mock(return_value=tasks), self.budgeted(opener),
                        clock=lambda: NOW).snapshot("developer")
        self.assertEqual(sum(url.endswith("/repos/acme/a/pulls/7") for url in requests), 1)
        row = snap["rows"][0]
        self.assertEqual(([(p["number"], p["merged"]) for p in row["pulls"]],
                          row["pulls_missing"]), ([(7, True)], []))
        self.assertEqual(snap["github"][0]["looked_up"], [7])
        self.assertEqual((snap["github_requests"]["used"], snap["github_requests"]["exhausted"]),
                         (3, None))

        requests.clear()
        tasks = [{"id": "a", "repo": "acme/a", "pr_numbers": [7]},
                 {"id": "b", "repo": "acme/b", "pr_numbers": []},
                 {"id": "c", "repo": "acme/c", "pr_numbers": []},
                 {"id": "d", "repo": "acme/d", "pr_numbers": []}]
        snap = Overview(Mock(return_value=tasks), self.budgeted(opener), clock=lambda: NOW,
                        github_request_limit=3).snapshot("developer")
        # Open PRs first for as many repos as the budget allows; history, acme/d and
        # the #7 lookup are not sent.
        self.assertEqual(len(requests), 3)
        self.assertTrue(all("state=open" in url for url in requests))
        github = {source["repo"]: source for source in snap["github"]}
        for repo in ("acme/a", "acme/b", "acme/c"):
            self.assertEqual((github[repo]["status"], github[repo]["complete"]), ("ok", False))
            self.assertIn("GitHub history not fetched: request budget", github[repo]["detail"])
        self.assertEqual((github["acme/d"]["status"], github["acme/d"]["fetched_at"],
                          github["acme/d"]["detail"]),
                         ("unavailable", None,
                          "GitHub request budget for this refresh spent; request not sent"))
        rows = {row["task_id"]: row for row in snap["rows"]}
        self.assertEqual(rows["a"]["pulls_missing"], [7])  # lookup not sent: reported missing
        self.assertEqual(rows["d"]["pulls_status"], "unavailable")
        self.assertEqual(snap["github_requests"],
                         {"limit": 3, "used": 3, "not_sent": 5, "remaining": None,
                          "reset_at": None, "exhausted": "budget"})
        # A full page of distinct repos: every repo gets its open PRs within the default
        # budget; the remainder goes to history for the first repos.
        requests.clear()
        tasks = [{"id": f"t{n}", "repo": f"acme/r{n:02}", "pr_numbers": []}
                 for n in range(PAGE_SIZE)]
        snap = Overview(Mock(return_value=tasks), self.budgeted(opener),
                        clock=lambda: NOW).snapshot("developer")
        self.assertEqual(len(requests), MAX_GITHUB_REQUESTS)
        self.assertEqual((snap["github_requests"]["used"], snap["github_requests"]["exhausted"]),
                         (MAX_GITHUB_REQUESTS, "budget"))
        self.assertTrue(all(source["status"] == "ok" for source in snap["github"]))
        self.assertEqual(len(snap["github"]), PAGE_SIZE)
        self.assertEqual(sum(source["complete"] for source in snap["github"]),
                         MAX_GITHUB_REQUESTS - PAGE_SIZE)

    def test_github_reported_rate_limit_stops_further_requests(self):
        tasks = [{"id": "a", "repo": "acme/a", "pr_numbers": []},
                 {"id": "b", "repo": "acme/b", "pr_numbers": []}]
        reset = str(NOW + 1800)
        spent = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset}

        def last_allowed(request, timeout):
            return FakeReply([], headers=spent)

        def refusal(code, headers):
            def opener(request, timeout):
                raise urllib.error.HTTPError(request.full_url, code, "refused", headers, None)
            return opener

        cases = (("last request allowed", last_allowed, ("ok", "unavailable"), 2),
                 ("403 with quota spent", refusal(403, spent), ("unavailable", "unavailable"), 1),
                 ("429", refusal(429, {}), ("unavailable", "unavailable"), 1))
        for name, inner, statuses, not_sent in cases:
            with self.subTest(case=name):
                opener = Mock(side_effect=inner)
                snap = Overview(Mock(return_value=tasks), self.budgeted(opener),
                                clock=lambda: NOW).snapshot("developer")
                self.assertEqual(opener.call_count, 1)  # nothing sent after GitHub said stop
                github = {source["repo"]: source for source in snap["github"]}
                self.assertEqual((github["acme/a"]["status"], github["acme/b"]["status"]), statuses)
                self.assertEqual(github["acme/b"]["detail"],
                                 "GitHub rate limit exhausted; request not sent")
                if statuses[0] == "unavailable":
                    self.assertEqual(github["acme/a"]["detail"],
                                     "GitHub refused the request: rate limit exhausted")
                usage = snap["github_requests"]
                self.assertEqual((usage["used"], usage["not_sent"], usage["exhausted"]),
                                 (1, not_sent, "rate_limit"))
                if name != "429":
                    self.assertEqual((usage["remaining"], usage["reset_at"]), (0, NOW + 1800))
        # A 403 that is not a rate-limit refusal stays an ordinary failure.
        opener = Mock(side_effect=[urllib.error.HTTPError("u", 403, "forbidden", {}, None),
                                   FakeReply([]), FakeReply([])])
        snap = Overview(Mock(return_value=tasks), self.budgeted(opener),
                        clock=lambda: NOW).snapshot("developer")
        github = {source["repo"]: source for source in snap["github"]}
        self.assertEqual((github["acme/a"]["detail"], github["acme/b"]["status"],
                          snap["github_requests"]["exhausted"]),
                         ("GitHub read failed (HTTPError)", "ok", None))

    def test_public_reader_refuses_foreign_next_page(self):
        opener = pages(FakeReply([{"number": 3, "state": "open"}],
                                 '<https://elsewhere.example/x>; rel="next"'))
        result = github_public_pulls("acme/web", api=self.API, opener=opener)
        # The foreign URL is never requested; the page already read is kept, marked incomplete.
        self.assertEqual(opener.call_count, 1)
        self.assertEqual(([p["number"] for p in result["pulls"]], result["complete"],
                          result["open_complete"], result["open_error"]),
                         ([3], False, False, "ValueError"))

    def test_later_open_page_failure_keeps_fetched_prs_joined(self):
        more = f'<{self.API}/repositories/1/pulls?page=2>; rel="next"'
        linked = {"number": 5, "state": "open", "merged_at": None,
                  "head": {"ref": "codex/ralf-3a62bba4", "repo": {"full_name": "acme/web"}}}
        opener = pages(FakeReply([linked], more))  # page 2 is never sent: budget of one
        tasks = [{"id": "t", "repo": "acme/web", "pr_numbers": [5]}]
        snap = Overview(Mock(return_value=tasks), self.budgeted(opener), clock=lambda: NOW,
                        github_request_limit=1).snapshot("developer")
        self.assertEqual(opener.call_count, 1)
        source = snap["github"][0]
        self.assertEqual((source["status"], source["fetched_at"], source["complete"],
                          source["open_complete"]), ("ok", NOW, False, False))
        self.assertIn("open-PR listing incomplete: request budget or rate limit exhausted",
                      source["detail"])
        self.assertEqual([p["number"] for p in source["unlinked_open"]], [])
        row = snap["rows"][0]
        self.assertEqual((row["pulls_status"], [p["number"] for p in row["pulls"]],
                          row["pulls_missing"], row["pulls_complete"]),
                         ("ok", [5], [], False))
        self.assertEqual(snap["github_requests"]["not_sent"], 1)

    def test_public_reader_keeps_unreadable_records_and_unestablished_merges_unknown(self):
        head = {"ref": "codex/ralf-3a62bba4", "repo": {"full_name": "acme/web"}}
        payload = [{"number": 6, "state": "closed", "merged_at": "", "head": head},
                   {"number": 10, "state": "closed", "merged_at": False, "head": head},
                   {"number": 11, "state": "closed", "merged_at": "yes", "head": head},
                   "junk", 42, None, {"title": "no number"}, {"number": "12"}]
        result = github_public_pulls("acme/web", api=self.API,
                                     opener=pages(FakeReply([]), FakeReply(payload)))
        self.assertEqual(len(result["pulls"]), 8)  # nothing silently dropped
        self.assertTrue(result["complete"])        # GitHub listed every page...
        tasks = [{"id": "x", "repo": "acme/web", "pr_numbers": [6, 10, 11]}]
        snap = Overview(Mock(return_value=tasks), Mock(return_value=result),
                        clock=lambda: NOW).snapshot("developer")
        source = snap["github"][0]
        # ...but the overview counts the unreadable records and marks the list incomplete.
        self.assertEqual((source["status"], source["malformed"], source["complete"]),
                         ("ok", 5, False))
        row = snap["rows"][0]
        self.assertFalse(row["pulls_complete"])
        # An empty, false or non-timestamp merged_at is not proof of a merge.
        self.assertEqual([(p["number"], p["merged"], p["merged_at"]) for p in row["pulls"]],
                         [(6, None, None), (10, None, None), (11, None, None)])

    def test_public_reader_refuses_paths_that_are_not_owner_name(self):
        opener = Mock()
        for repo in ("../x", "acme/..", "acme", "acme/web/pulls", "acme/web?x=1"):
            with self.subTest(repo=repo), self.assertRaises(ValueError):
                github_public_pulls(repo, opener=opener)
        opener.assert_not_called()


def atq_reply(*tasks, link=None):
    return FakeReply({"tasks": list(tasks), "count": len(tasks)}, link)


class AtqReaderTests(unittest.TestCase):
    URL = "https://atq.example/tasks"

    def test_reader_follows_same_origin_pages_with_unauthenticated_gets(self):
        opener = pages(atq_reply({"id": "a", "status": "pending"},
                                 {"id": "proposal", "status": "proposed"},
                                 {"id": "parked", "status": "backlog"},
                                 link='<https://atq.example/tasks?page=2>; rel="next"'),
                       atq_reply({"id": "b", "status": "done", "context": {"repo": "acme/web"},
                                  "result": {"pr_url": "https://github.com/acme/other/pull/6"}}))
        records = list(atq_http_tasks("developer", url=self.URL, opener=opener))
        self.assertEqual([(r["id"], r["status"], r["pr_numbers"]) for r in records],
                         [("a", "pending", None), ("b", "done", None)])
        self.assertEqual([c.args[0].full_url for c in opener.call_args_list],
                         [self.URL + "?limit=2000&include_deferred=true",
                          "https://atq.example/tasks?page=2"])
        for call_args in opener.call_args_list:
            request = call_args.args[0]
            self.assertEqual((request.get_method(), request.data), ("GET", None))
            self.assertNotIn("Authorization", request.headers)

    def test_reader_fetches_only_the_pages_the_ledger_page_needs(self):
        more = '<https://atq.example/tasks?page=2>; rel="next"'
        batch = [{"id": f"t{n}", "repo": "acme/web"} for n in range(PAGE_SIZE + 1)]
        opener = pages(atq_reply(*batch, link=more), atq_reply())
        snap = Overview(lambda principal: atq_http_tasks(principal, url=self.URL, opener=opener),
                        None, clock=lambda: NOW).snapshot("developer")
        self.assertEqual((snap["atq"]["status"], snap["atq"]["received"], snap["atq"]["has_more"]),
                         ("ok", PAGE_SIZE, True))
        self.assertEqual(opener.call_count, 1)

    def test_failed_probe_keeps_fetched_rows_and_marks_pagination_unknown(self):
        more = '<https://atq.example/tasks?page=2>; rel="next"'
        batch = [{"id": f"t{n}", "status": "pending"} for n in range(PAGE_SIZE)]
        opener = pages(atq_reply(*batch, link=more), TimeoutError())
        snap = Overview(lambda principal: atq_http_tasks(principal, url=self.URL, opener=opener),
                        None, clock=lambda: NOW).snapshot("developer")
        self.assertEqual([row["task_id"] for row in snap["rows"]], [task["id"] for task in batch])
        self.assertEqual(snap["atq"]["fetched_at"], NOW)
        self.assertIsNone(snap["atq"]["has_more"])
        self.assertEqual(snap["atq"]["detail"], "Further ATQ records unavailable (TimeoutError)")

    def test_reader_refuses_what_it_cannot_establish(self):
        cases = (("unexpected next page",
                  (atq_reply(link='<https://elsewhere.example/x>; rel="next"'),)),
                 ("unexpected payload", (FakeReply({"tasks": None}),)),
                 ("exceeded the page limit",
                  tuple(atq_reply({"id": "a"}, link=f'<{self.URL}>; rel="next"') for _ in range(2))))
        for message, replies in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                list(atq_http_tasks("developer", url=self.URL, opener=pages(*replies), max_pages=2))
        opener = Mock()
        with patch.dict("os.environ", {}, clear=True):
            for url in (None, "file:///etc/passwd", "atq.example/tasks"):
                with self.subTest(url=url), self.assertRaises(AtqReaderNotConfigured):
                    list(atq_http_tasks("developer", url=url, opener=opener))
        opener.assert_not_called()
        # A failed ATQ read shows as unavailable, never as an empty ledger.
        with patch.dict("os.environ", {}, clear=True):
            snap = Overview(atq_http_tasks, None).snapshot("developer")
        self.assertEqual((snap["atq"]["status"], snap["atq"]["detail"], snap["rows"]),
                         ("unavailable", "ATQ read failed (AtqReaderNotConfigured)", []))


class OverviewRouteTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name, "chat.sqlite3")
        self.list_tasks = Mock(return_value=TASKS[:1])
        self.list_pulls = Mock(return_value=listed(PULLS["acme/web"]))
        harness = Harness(self.db, Mock())
        self.addCleanup(harness.store._db.close)
        self.app = harness.app = web_app(
            harness.store, Relay(harness.store, Mock()), harness.sessions.verify,
            harness.sessions.login,
            overview=Overview(self.list_tasks, self.list_pulls, clock=lambda: NOW))
        self.cookie = harness.login()

    def test_overview_requires_sign_in_and_is_get_only(self):
        self.assertEqual(call(self.app, "GET", "/api/overview")[0], 401)
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                status, headers, raw = call(self.app, method, "/api/overview", {"x": 1}, self.cookie)
                self.assertEqual((status, headers.get("Allow"), json.loads(raw)),
                                 (405, "GET", {"error": "read_only"}))
        # Without a JSON body type the answer is still the documented 405, not 415.
        for content_type in ("", "text/plain", "application/x-www-form-urlencoded"):
            with self.subTest(content_type=content_type):
                status, headers, raw = call(self.app, "POST", "/api/overview", b"x=1", self.cookie,
                                            content_type=content_type)
                self.assertEqual((status, headers.get("Allow"), json.loads(raw)),
                                 (405, "GET", {"error": "read_only"}))
        # Unauthenticated, it is refused before the route, whatever the body type.
        self.assertEqual(call(self.app, "POST", "/api/overview", b"x", content_type="")[0], 401)
        self.list_tasks.assert_not_called()
        self.list_pulls.assert_not_called()
        status, headers, raw = call(self.app, "GET", "/api/overview", cookie=self.cookie)
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        body = json.loads(raw)
        self.assertEqual(body["rows"][0]["task_id"], "3a62bba4")
        self.assertEqual(body["atq"]["fetched_at"], NOW)

    def test_overview_page_parameter_is_validated(self):
        status, _, raw = call(self.app, "GET", "/api/overview", cookie=self.cookie,
                              QUERY_STRING="page=1")
        body = json.loads(raw)
        self.assertEqual((status, body["atq"]["page"], body["rows"]), (200, 1, []))
        for query in ("page=-1", "page=x", "page=", "page=1&page=2", "page=99999"):
            with self.subTest(query=query):
                status, _, raw = call(self.app, "GET", "/api/overview", cookie=self.cookie,
                                      QUERY_STRING=query)
                self.assertEqual((status, json.loads(raw)), (400, {"error": "invalid_page"}))

    def test_launch_wires_read_adapters_or_reports_them_unavailable(self):
        for configured in (False, True):
            with self.subTest(configured=configured):
                args = ["dev_web.py", "--db", str(self.db)]
                if configured:
                    args += ["--atq-reader", f"{__name__}:launch_tasks",
                             "--github-reader", f"{__name__}:launch_pulls"]
                env = {"RALF_DEV_CHAT_KEY": CHAT_KEY, "RALF_DEV_WEB_PASSWORD": PASSWORD}
                stderr = StringIO()
                with (patch.dict("os.environ", env, clear=True), patch("sys.argv", args),
                      patch(f"{__name__}.launch_tasks", self.list_tasks, create=True),
                      patch(f"{__name__}.launch_pulls", self.list_pulls, create=True),
                      patch("dev_web.make_server") as server, redirect_stderr(stderr)):
                    main()
                app = server.call_args.args[2]
                _, headers, _ = call(app, "POST", "/api/login", {"password": PASSWORD})
                cookie = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
                status, _, raw = call(app, "GET", "/api/overview", cookie=cookie)
                body = json.loads(raw)
                self.assertEqual(status, 200)
                if configured:
                    self.assertEqual(body["atq"]["status"], "ok")
                    self.assertEqual(body["rows"][0]["pulls"][0]["number"], 6)
                else:
                    self.assertIn("--atq-reader not configured", stderr.getvalue())
                    self.assertEqual((body["atq"]["status"], body["rows"]), ("unavailable", []))

    def test_launch_with_built_in_readers_fetches_atq_and_github_with_gets_only(self):
        atq_url = "https://atq.example/tasks"
        github = [{"number": 6, "state": "open", "merged_at": None, "title": "Overview",
                   "head": {"ref": "codex/ralf-3a62bba4", "repo": {"full_name": "acme/web"}}}]
        requests = []

        def urlopen(request, timeout):
            requests.append(request)
            if request.full_url == atq_url + "?limit=2000&include_deferred=true":
                return atq_reply({
                    "id": "3a62bba4", "status": "active", "instructions": "Overview slice\nDetails",
                    "context": {"repo": "acme/web"}, "updated_at": "2026-12-07T10:31:00",
                    "result": {"pr_url": "https://github.com/Acme/Web/pull/6"},
                })
            if request.full_url.startswith("https://api.github.com/repos/acme/web/pulls?"):
                return FakeReply(github)
            raise AssertionError(f"unexpected request {request.full_url}")

        args = ["dev_web.py", "--db", str(self.db),
                "--atq-reader", "cockpit_overview:atq_http_tasks",
                "--github-reader", "cockpit_overview:github_public_pulls"]
        env = {"RALF_DEV_CHAT_KEY": CHAT_KEY, "RALF_DEV_WEB_PASSWORD": PASSWORD,
               "RALF_ATQ_TASKS_URL": atq_url}
        with (patch.dict("os.environ", env, clear=True), patch("sys.argv", args),
              patch("urllib.request.urlopen", urlopen), patch("dev_web.make_server") as server,
              redirect_stderr(StringIO())):
            main()
            app = server.call_args.args[2]
            _, headers, _ = call(app, "POST", "/api/login", {"password": PASSWORD})
            cookie = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
            status, _, raw = call(app, "GET", "/api/overview", cookie=cookie)
        body = json.loads(raw)
        self.assertEqual((status, body["atq"]["status"], body["github"][0]["status"]),
                         (200, "ok", "ok"))
        row = body["rows"][0]
        self.assertEqual((row["task_id"], row["status"], row["title"], row["repo"],
                          row["last_activity"]),
                         ("3a62bba4", "active", "Overview slice", "acme/web", "2026-12-07T10:31:00"))
        self.assertEqual([(p["number"], p["merged"]) for p in row["pulls"]], [(6, False)])
        self.assertEqual(len(requests), 3)  # ATQ, GitHub open pass, GitHub history pass
        for request in requests:
            self.assertEqual((request.get_method(), request.data), ("GET", None))
            self.assertNotIn("Authorization", request.headers)

    def test_overview_script_is_served_and_issues_only_gets(self):
        status, _, raw = call(self.app, "GET", "/overview.js")
        self.assertEqual(status, 200)
        self.assertNotIn(b"method", raw)
        self.assertNotIn(b"fetch(", raw)
        # Every request the view makes goes through api() to the GET-only overview route.
        requests = re.findall(rb"\bapi\(([^)]*)\)", raw)
        self.assertTrue(requests)
        self.assertTrue(all(b"/api/overview" in args for args in requests), requests)
        self.assertIn(b"Zero inference while viewing", call(self.app, "GET", "/")[2])


class OverviewClientTests(unittest.TestCase):
    def test_render_shows_freshness_and_labels_unavailable_data(self):
        result = subprocess.run(["node", "-"], cwd=Path(__file__).resolve().parent, check=True,
                                stdout=subprocess.PIPE, timeout=10, text=True, input=r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const node = () => ({
  children: [], textContent: "", disabled: false, dataset: {},
  addEventListener(type, handler) { this[type] = handler; },
  append(...items) { this.children.push(...items); },
  replaceChildren(...items) { this.children = items; },
});
const elements = new Map();
const $ = id => { if (!elements.has(id)) elements.set(id, node()); return elements.get(id); };
const calls = [];
let reply;
const context = vm.createContext({
  $, document: { createElement: node }, setInterval: () => 0, Date,
  showView: () => {},
  api: async (...args) => { calls.push(args); return reply; },
});
vm.runInContext(fs.readFileSync("dev_web_static/overview.js", "utf8"), context);
const run = expression => vm.runInContext(expression, context);
const text = id => $(id).children.map(child => child.textContent);
const rows = () => $("overview-rows").children.map(tr => tr.children.map(td => td.textContent));
const T = 1700000000;
const snapshot = {
  generated_at: T, cached: false,
  atq: { status: "ok", fetched_at: T, detail: null, page: 0, page_size: 25, first: 1,
         received: 7, malformed: 1, has_more: false },
  github: [
    { repo: "acme/web", status: "ok", fetched_at: T, detail: null, complete: true, malformed: 0,
      open_complete: false, state_unknown: [30], unlinked_open: [{ number: 3, title: "Stray" }] },
    { repo: "acme/api", status: "unavailable", fetched_at: null, complete: false, malformed: 0,
      detail: "GitHub read failed (ConnectionError)", unlinked_open: [] },
    { repo: "acme/big", status: "ok", fetched_at: T, detail: null, complete: false, malformed: 2,
      unlinked_open: [] },
    { repo: "acme/hist", status: "ok", fetched_at: T, complete: false, open_complete: true,
      detail: "GitHub history read failed (TimeoutError); older PRs are not shown or matched",
      malformed: 0, unlinked_open: [] },
  ],
  rows: [
    { task_id: "a1", status: "running", title: "Slice", repo: "acme/web", last_activity: "2026-12-01",
      pulls_status: "ok", pulls_detail: null, pulls_complete: true, pr_numbers: [6, 5, 4, 2],
      pulls_missing: [],
      pulls: [{ number: 6, state: "open", draft: true, merged: false, link: "atq" },
              { number: 5, state: "closed", draft: false, merged: true, link: "atq" },
              { number: 4, state: "closed", draft: false, merged: null, link: "atq" },
              { number: 2, state: "closed", draft: false, merged: false, link: "atq" }] },
    { task_id: "b2", status: null, title: null, repo: "acme/api", last_activity: null,
      pulls_status: "unavailable", pulls_detail: "GitHub read failed (ConnectionError)",
      pulls_complete: null, pulls: null },
    { task_id: "c3", status: "queued", title: "No repo", repo: null, last_activity: null,
      pulls_status: "no_repo", pulls_detail: null, pulls_complete: null, pulls: null },
    { task_id: "d4", status: "done", title: "Quiet", repo: "acme/web", last_activity: null,
      pulls_status: "ok", pulls_detail: null, pulls_complete: true, pr_numbers: [7],
      pulls: [], pulls_missing: [7] },
    { task_id: "e5", status: "done", title: "Big", repo: "acme/big", last_activity: null,
      pulls_status: "ok", pulls_detail: null, pulls_complete: false, pr_numbers: [8],
      pulls: [], pulls_missing: [8] },
    { task_id: "f6", status: "queued", title: "Branch only", repo: "acme/web", last_activity: null,
      branch: "feature/reused", pr_numbers: null,
      pulls_status: "no_link", pulls_detail: null, pulls_complete: null, pulls: null },
    { task_id: "h8", status: "done", title: "Linked", repo: "acme/web", last_activity: null,
      pulls_status: "ok", pulls_detail: null, pulls_complete: true, pr_numbers: [5, 99],
      pulls: [{ number: 5, state: "closed", draft: false, merged: true, link: "atq" }],
      pulls_missing: [99] },
    { task_id: "i9", status: "done", title: "Unlinked", repo: "acme/web", last_activity: null,
      pulls_status: "ok", pulls_detail: null, pulls_complete: true, pr_numbers: [],
      pulls: [], pulls_missing: [] },
  ],
};

(async () => {
  context.snapshot = snapshot;
  run(`renderOverview(snapshot, ${(T + 30) * 1000})`);
  const fresh = text("overview-freshness");
  assert.match(fresh[0], /^ATQ: fetched .* \(30s ago\)$/);
  assert.equal(fresh[1], "ATQ: 1 record(s) without a task ID are not shown.");
  assert.match(fresh[2], /^GitHub acme\/web: fetched .* \(30s ago\)$/);
  assert.equal(fresh[3], "GitHub acme/web: state not reported for #30; these may be open, so the open PR list is not complete.");
  assert.equal(fresh[4], "GitHub acme/api: unavailable (GitHub read failed (ConnectionError))");
  assert.match(fresh[5], /^GitHub acme\/big: fetched .* \(30s ago\)$/);
  assert.equal(fresh[6], "GitHub acme/big: 2 PR record(s) were malformed and are not shown or matched.");
  assert.equal(fresh[7], "GitHub acme/big: PR list incomplete; PRs beyond the fetched pages are not shown or matched.");
  assert.match(fresh[8], /^GitHub acme\/hist: fetched .* \(30s ago\)$/);
  assert.equal(fresh[9], "GitHub acme/hist: GitHub history read failed (TimeoutError); older PRs are not shown or matched");
  assert.equal(fresh[10], "GitHub acme/hist: all open PRs fetched; older PRs beyond the fetched history are not shown or matched.");
  assert.equal(fresh.length, 11);
  assert.match($("overview-page").textContent, /^ATQ records 1.7; no later records$/);
  assert.deepEqual(rows(), [
    ["a1", "running", "Slice", "acme/web", "2026-12-01",
     "#6 open (draft), #5 merged, #4 closed (merge status not reported), #2 closed"],
    ["b2", "not reported", "not reported", "acme/api", "not reported",
     "GitHub unavailable (GitHub read failed (ConnectionError))"],
    ["c3", "queued", "No repo", "not reported", "not reported", "no repo reported by ATQ"],
    ["d4", "done", "Quiet", "acme/web", "not reported",
     "#7 linked by ATQ but not among fetched PRs"],
    ["e5", "done", "Big", "acme/big", "not reported",
     "#8 linked by ATQ but not among fetched PRs (GitHub PR list incomplete)"],
    ["f6", "queued", "Branch only", "acme/web", "not reported",
     "PR link unavailable: ATQ reported no linked PR numbers"],
    ["h8", "done", "Linked", "acme/web", "not reported",
     "#5 merged, #99 linked by ATQ but not among fetched PRs"],
    ["i9", "done", "Unlinked", "acme/web", "not reported", "ATQ reports no linked PR"],
  ]);
  assert.deepEqual(text("overview-open"), ["acme/web: open PR #3 Stray is not linked by ATQ to a listed task"]);
  run(`renderFreshness(${(T + 600) * 1000})`);
  assert.match(text("overview-freshness")[0], /\(10 min ago\)$/);

  // A later by-number lookup is reported on its own; the list keeps its fetch time.
  // Request usage and rate-limit exhaustion are stated, not hidden.
  context.limited = { ...snapshot,
    github_requests: { limit: 30, used: 30, not_sent: 4, remaining: 0, reset_at: T + 1800,
                       exhausted: "rate_limit" },
    github: [{ ...snapshot.github[0], state_unknown: [], looked_up: [2], lookups_fetched_at: T + 20 }] };
  run(`renderOverview(limited, ${(T + 30) * 1000})`);
  const limited = text("overview-freshness");
  assert.equal(limited[2], "GitHub requests this refresh: 30 of 30 allowed; GitHub reports 0 left in the current rate-limit window");
  assert.match(limited[3], /^GitHub rate limit exhausted \(resets .*\): 4 request\(s\) were not sent, so affected repos and PRs are shown as unavailable or incomplete, not inferred\.$/);
  assert.match(limited[4], /^GitHub acme\/web: fetched .* \(30s ago\)$/);
  assert.match(limited[5], /^GitHub acme\/web: linked PR\(s\) #2 looked up .* \(10s ago\); the PR list itself is as of its fetch time above\.$/);
  assert.equal(limited.length, 6);
  context.limited = { ...context.limited, github: [], github_requests: { limit: 30, used: 30,
    not_sent: 2, remaining: 12, reset_at: null, exhausted: "budget" } };
  run(`renderOverview(limited, ${(T + 30) * 1000})`);
  assert.deepEqual(text("overview-freshness").slice(2), [
    "GitHub requests this refresh: 30 of 30 allowed; GitHub reports 12 left in the current rate-limit window",
    "GitHub request budget for this refresh spent: 2 request(s) were not sent, so affected repos and PRs are shown as unavailable or incomplete, not inferred."]);

  reply = { ok: true, status: 200, json: async () => ({ ...snapshot,
    atq: { status: "unavailable", fetched_at: null, detail: "ATQ read failed (TimeoutError)",
           page: 0, page_size: 25, first: 1, received: 0, malformed: 0, has_more: false },
    github: [], rows: [] }) };
  await run("loadOverview()");
  assert.equal(text("overview-freshness")[0], "ATQ: unavailable (ATQ read failed (TimeoutError))");
  assert.deepEqual(rows(), []);
  assert.equal($("overview-empty").textContent, "ATQ data unavailable: no tasks are shown and none are assumed.");

  run("renderOverview(snapshot)");
  reply = { ok: false, status: 502, json: async () => ({}) };
  await run("loadOverview()");
  assert.deepEqual(rows(), []);
  assert.deepEqual(text("overview-freshness"), []);
  assert.match($("overview-state").textContent, /^Overview unavailable \(HTTP 502\) at .*; no data is shown\.$/);
  assert.equal($("overview-refresh").disabled, false);
  assert.deepEqual(calls, [["/api/overview"], ["/api/overview"]]);
  assert.equal($("overview-next").disabled, true);

  // Every record malformed: say so instead of claiming ATQ has no tasks.
  run(`renderOverview({ ...snapshot, rows: [], github: [],
    atq: { ...snapshot.atq, received: 2, malformed: 2 } })`);
  assert.equal($("overview-empty").textContent,
    "ATQ returned 2 record(s) here but none had a task ID; no tasks are shown and none are assumed.");

  run(`renderOverview({ ...snapshot, atq: { ...snapshot.atq, received: 25, has_more: null,
    detail: "Further ATQ records unavailable (TimeoutError)" } })`);
  assert.equal(rows().length, snapshot.rows.length);
  assert.match(text("overview-freshness")[0], /^ATQ: fetched /);
  assert.equal(text("overview-freshness")[1], "ATQ: Further ATQ records unavailable (TimeoutError)");
  assert.match($("overview-page").textContent, /^ATQ records 1.25; further records unavailable$/);

  // Later tasks are reachable with read-only GETs.
  reply = { ok: true, status: 200, json: async () => ({ ...snapshot,
    atq: { ...snapshot.atq, received: 25, has_more: true } }) };
  await run("loadOverview(0)");
  assert.match($("overview-page").textContent, /^ATQ records 1.25; more exist on later pages$/);
  assert.equal($("overview-prev").disabled, true);
  assert.equal($("overview-next").disabled, false);
  reply = { ok: true, status: 200, json: async () => ({ ...snapshot,
    atq: { ...snapshot.atq, page: 1, first: 26, received: 3, has_more: false } }) };
  await $("overview-next").click();
  assert.deepEqual(calls.slice(2), [["/api/overview"], ["/api/overview?page=1"]]);
  assert.match($("overview-page").textContent, /^ATQ records 26.28; no later records$/);
  assert.equal($("overview-prev").disabled, false);
  assert.equal($("overview-next").disabled, true);
  console.log("overview render checks completed");
})().catch(error => { console.error(error); process.exitCode = 1; });
""")
        self.assertEqual(result.stdout.strip(), "overview render checks completed")


if __name__ == "__main__":
    unittest.main()
