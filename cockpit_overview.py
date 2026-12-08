"""Read-only cockpit overview: the ATQ task ledger joined to GitHub pull requests.
Author: Ralf.

Every request fetches live from the injected read-only sources; nothing is
cached between requests. Values a source did not return are reported as None
(and labelled by the browser), never inferred. This module exposes no mutation:
the only route is GET /api/overview, and the readers are only ever asked to list.

`list_tasks(principal) -> iterable of mappings` is the ATQ read adapter. Each
record needs a nonempty string `id`; `status`, `title`, `repo` (GitHub
`owner/name`), `last_activity` (epoch seconds or a timestamp string) and
`branch` are optional and passed through unchanged. `pr_numbers` (a list of
integer PR numbers in the task's repo) is the optional explicit task-to-PR link.
`atq_http_tasks` is the built-in GET-only implementation.

`list_pulls(repo) -> {"pulls": iterable of mappings, "complete": bool}` is the
GitHub read adapter, with the pull fields produced by `github_public_pulls`.
`complete` must be True only when every pull request in the repo was listed;
anything else marks the repo's list as partial. An optional `open_complete: True`
states that every open pull request was listed even if older history was not;
an open listing spread over several pages must not claim it, because a PR closing
between page reads shifts a later open PR onto a page already read.
An optional `history_error` (exception name) reports that the history listing
failed after the open pass succeeded; the list is then shown as partial.
An optional `open_error` (exception name) reports that a later page of the open
listing failed after earlier pages were read; the PRs already read are kept and
joined, and neither the open list nor the full list is claimed complete.

`get_pull(repo, number) -> mapping` is the optional read-only lookup of one PR by
number, with the same fields. It defaults to `list_pulls.get_pull` when the
lister provides one (`github_public_pulls` does). It is used only for PR numbers
ATQ explicitly linked that the listing did not return (for example, an older
merged PR beyond the bounded history), at most MAX_PULL_LOOKUPS per snapshot.

When ATQ reports `pr_numbers`, those PRs are the task's only confirmed links
(`link: "atq"`); numbers neither listed nor resolved by lookup are listed in
`pulls_missing`.
Without `pr_numbers` the association is unavailable (`pulls_status: "no_link"`):
it is never inferred from the task's branch (branch names can be reused across
tasks) or its ID. A repo's `fetched_at` is the time its PR list was read; the
by-number lookups (`looked_up`) report their own `lookups_fetched_at`, so a later
lookup never makes the list look fresher than it is.

GitHub requests are bounded per snapshot. A lister or lookup carrying the attribute
`accepts_budget = True` (the built-in readers do) is called with `budget=` a shared
`GitHubBudget`: at most `MAX_GITHUB_REQUESTS` requests are sent per snapshot, and
none once GitHub reports its rate limit exhausted. Each repo's reads leave one
request for every repo after it, so every repo in view gets its open-PR page
before history pages are spent; history and lookups use what remains. Requests not sent raise
`GitHubBudgetExhausted`, so the affected repos show as unavailable or partial, and
the snapshot's `github_requests` reports usage and why requests stopped.

A PR whose `state` GitHub did not report is listed in its repo's `state_unknown`
and the repo's open list is then not claimed complete (`open_complete: False`).
A repo's `unlinked_open` lists open PRs that ATQ did not explicitly link to a
listed task. It is ordered by ascending PR number.

Repositories are matched case-insensitively (as on GitHub): `Acme/Web` and
`acme/web` are fetched once and linked together; each row keeps ATQ's spelling.
"""

from http import HTTPStatus
from itertools import islice
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request


REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
# One ledger page. Every valid repo on the page has its PRs fetched, so this also
# bounds GitHub calls per refresh. Later tasks are reached with ?page=N.
PAGE_SIZE = 25
MAX_PAGE = 10_000
PULLS_PER_PAGE = 100
MAX_PULL_PAGES = 10
# Open PRs and the bounded history are fetched in separate passes of up to MAX_PULL_PAGES each.
MAX_PULLS_PER_REPO = 2 * PULLS_PER_PAGE * MAX_PULL_PAGES
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_ATQ_PAGES = 1000
ATQ_TASK_LIMIT = 2000  # ATQ's board uses the same limit.
ATQ_UNADMITTED = {"proposed", "backlog"}
# Single-PR lookups for ATQ-linked PRs the listing missed, per snapshot.
MAX_PULL_LOOKUPS = PAGE_SIZE
# GitHub requests per snapshot: half the unauthenticated quota (60 per hour), so a
# single refresh cannot spend all of it.
MAX_GITHUB_REQUESTS = 30
OVERVIEW_PATH = "/api/overview"
GITHUB_API = "https://api.github.com"
ATQ_TASKS_URL_ENV = "RALF_ATQ_TASKS_URL"
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")


def valid_repo(repo):
    return (isinstance(repo, str) and REPO.fullmatch(repo) is not None
            and not any(part in (".", "..") for part in repo.split("/")))


def _repo_key(repo):
    """Case-insensitive key for a valid GitHub owner/name; None otherwise."""
    return repo.lower() if valid_repo(repo) else None


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def task_row(record):
    """Copy the ledger fields ATQ returned; anything missing or mistyped becomes None."""
    if not isinstance(record, dict) or _text(record.get("id")) is None:
        return None
    activity = record.get("last_activity")
    return {"task_id": record["id"], "status": _text(record.get("status")),
            "title": _text(record.get("title")), "repo": _text(record.get("repo")),
            "last_activity": _text(activity) or _number(activity),
            "branch": _text(record.get("branch")),
            "pr_numbers": _pr_numbers(record.get("pr_numbers"))}


def _pr_numbers(value):
    """ATQ's explicit PR links, or None when absent or not a list of integers."""
    if not isinstance(value, list) or not all(
            isinstance(number, int) and not isinstance(number, bool) for number in value):
        return None
    return value


def pull_record(record):
    if not isinstance(record, dict) or _number(record.get("number")) is None:
        return None
    merged = record.get("merged")
    draft = record.get("draft")
    return {"number": record["number"], "title": _text(record.get("title")),
            "state": _text(record.get("state")),
            "draft": draft if isinstance(draft, bool) else None,
            "merged": merged if isinstance(merged, bool) else None,
            "merged_at": _text(record.get("merged_at")),
            "updated_at": _text(record.get("updated_at")),
            "head_ref": _text(record.get("head_ref")),
            "head_repo": _text(record.get("head_repo")), "url": _text(record.get("url"))}


def _next_link(header):
    for part in (header or "").split(","):
        url, _, params = part.partition(";")
        if 'rel="next"' in params.replace(" ", ""):
            return url.strip().strip("<>")
    return None


def _merge_state(item):
    """(merged, merged_at) as GitHub established them; anything else is unknown (None)."""
    if "merged_at" not in item:
        return None, None
    merged_at = item["merged_at"]
    if merged_at is None:
        return False, None  # only an explicit null means unmerged
    if isinstance(merged_at, str) and TIMESTAMP.fullmatch(merged_at):
        return True, merged_at
    return None, None  # "", false, or junk: GitHub did not establish a merge


def _pull_fields(item):
    head = item.get("head") if isinstance(item.get("head"), dict) else {}
    head_repo = head.get("repo") if isinstance(head.get("repo"), dict) else {}
    merged, merged_at = _merge_state(item)
    return {"number": item.get("number"), "title": item.get("title"),
            "state": item.get("state"), "draft": item.get("draft"),
            "merged": merged, "merged_at": merged_at,
            "updated_at": item.get("updated_at"), "head_ref": head.get("ref"),
            "head_repo": head_repo.get("full_name"), "url": item.get("html_url")}


class GitHubBudgetExhausted(RuntimeError):
    """A GitHub request was not sent (or was refused): the request budget is spent."""


def _header_int(headers, name):
    value = headers.get(name) if headers is not None else None
    return int(value) if isinstance(value, str) and value.strip().isdigit() else None


class GitHubBudget:
    """Bounds one snapshot's GitHub requests and stops at GitHub's reported rate limit."""

    MESSAGES = {"rate_limit": "GitHub rate limit exhausted; request not sent",
                "budget": "GitHub request budget for this refresh spent; request not sent"}

    def __init__(self, limit=MAX_GITHUB_REQUESTS):
        self.limit, self.used, self.not_sent = limit, 0, 0
        self.remaining = None      # X-RateLimit-Remaining, as GitHub last reported it
        self.reset_at = None       # X-RateLimit-Reset (epoch seconds), as last reported
        self.rate_limited = False  # GitHub refused a request for rate limiting
        # Requests held back for repos still to be fetched (one open-PR page each),
        # so earlier repos' history pages cannot starve later repos in view.
        self.reserved = 0
        self.stopped = None        # why the last request was not sent

    def _reason(self):
        if self.rate_limited or self.remaining == 0:
            return "rate_limit"
        return "budget" if self.used + self.reserved >= self.limit else None

    def spend(self):
        """Account for one request about to be sent, or raise without sending it."""
        reason = self._reason()
        if reason:
            self.not_sent += 1
            self.stopped = reason
            raise GitHubBudgetExhausted(self.MESSAGES[reason])
        self.used += 1

    def observe(self, headers):
        remaining = _header_int(headers, "X-RateLimit-Remaining")
        reset = _header_int(headers, "X-RateLimit-Reset")
        if remaining is not None:
            self.remaining = remaining
        if reset is not None:
            self.reset_at = reset

    def refused(self, error):
        """True (and remembered) when an HTTP error is GitHub's rate-limit refusal."""
        self.observe(error.headers)
        retry_after = error.headers.get("Retry-After") if error.headers is not None else None
        if error.code == 429 or (error.code == 403 and (self.remaining == 0 or retry_after)):
            self.rate_limited = True
        return self.rate_limited

    def report(self):
        exhausted = "rate_limit" if self.rate_limited else self.stopped
        return {"limit": self.limit, "used": self.used, "not_sent": self.not_sent,
                "remaining": self.remaining, "reset_at": self.reset_at, "exhausted": exhausted}


def _get_json_list(url, headers, *, opener, timeout, source, kind=list, budget=None):
    """One read-only GET (no body, no credentials). Returns (JSON `kind`, Link header).

    With a `budget`, the request is counted first (and not sent once it is spent),
    and GitHub's rate-limit headers and refusals are recorded on it.
    """
    if budget is not None:
        budget.spend()
    request = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with (opener or urllib.request.urlopen)(request, timeout=timeout) as reply:
            raw = reply.read(MAX_RESPONSE_BYTES + 1)
            link = reply.headers.get("Link")
            if budget is not None:
                budget.observe(reply.headers)
    except urllib.error.HTTPError as error:
        if budget is not None and budget.refused(error):
            raise GitHubBudgetExhausted("GitHub refused the request: rate limit exhausted") from None
        raise
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError(f"{source} response too large")
    payload = json.loads(raw)
    if not isinstance(payload, kind):
        raise ValueError(f"{source} returned an unexpected payload")
    return payload, link


GITHUB_HEADERS = {"Accept": "application/vnd.github+json",
                  "User-Agent": "ralf-cockpit-overview", "X-GitHub-Api-Version": "2022-11-28"}


def github_public_pull(repo, number, *, api=GITHUB_API, timeout=10, opener=None, budget=None):
    """Fetch one public pull request by number with an unauthenticated GET."""
    if not valid_repo(repo):
        raise ValueError("Repository must be a GitHub owner/name")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise ValueError("Pull request number must be a positive integer")
    item, _ = _get_json_list(f"{api}/repos/{repo}/pulls/{number}", GITHUB_HEADERS,
                             opener=opener, timeout=timeout, source="GitHub", kind=dict,
                             budget=budget)
    return _pull_fields(item)


def github_public_pulls(repo, *, api=GITHUB_API, timeout=10, opener=None,
                        max_pages=MAX_PULL_PAGES, budget=None):
    """List a public repository's pull requests, following pagination.

    Issues unauthenticated GETs only; it sends no credentials and cannot change
    anything on GitHub. Private repositories therefore show as unavailable.
    Open PRs are listed in their own pass first, so an open PR older than the
    bounded history is still returned. `open_complete` is claimed only when that
    pass was a single page: across pages a PR closing mid-fetch can shift an open
    PR onto a page already read, so only a complete history pass (which lists
    closed PRs too, so nothing shifts out) then vouches for it. The second pass lists
    all states newest first; `complete: False` when it has more than `max_pages`
    pages. Records it cannot read are passed through so the overview counts
    them as malformed. Every request is counted against `budget` when one is given.
    """
    if not valid_repo(repo):
        raise ValueError("Repository must be a GitHub owner/name")
    pulls, index, progress = [], {}, [0]
    try:
        open_ended, open_pages = _pulls_pass(repo, "open", pulls, index, api=api,
                                             timeout=timeout, opener=opener,
                                             max_pages=max_pages, budget=budget,
                                             progress=progress)
    except Exception as error:
        if progress[0] == 0:
            raise  # nothing was read: the repo is unavailable
        # Earlier open pages were read: keep their PRs and report the listing incomplete.
        # History is not fetched, so the open list is not claimed complete either.
        return {"pulls": pulls, "complete": False, "open_complete": False,
                "open_error": type(error).__name__}
    open_complete = open_ended and open_pages == 1
    try:
        complete, _ = _pulls_pass(repo, "all", pulls, index, api=api, timeout=timeout,
                                  opener=opener, max_pages=max_pages, budget=budget)
    except Exception as error:
        # The open pass succeeded; keep it and report the history as incomplete.
        return {"pulls": pulls, "complete": False, "open_complete": open_complete,
                "history_error": type(error).__name__}
    return {"pulls": pulls, "complete": complete, "open_complete": open_complete}


def _pulls_pass(repo, state, pulls, index, *, api, timeout, opener, max_pages, budget=None,
                progress=None):
    """Add one listing of `state` PRs to `pulls`. Returns (last page reached, pages read).

    `progress[0]`, when given, counts the pages added so far, so a caller can keep
    them if a later page fails.

    `index` maps PR number to its position in `pulls`. A PR already listed by an
    earlier pass is replaced by this pass's record, which was fetched later (an
    open PR may have merged in between). Within a pass the first record is kept.
    """
    seen = set()
    query = urllib.parse.urlencode({"state": state, "sort": "created", "direction": "desc",
                                    "per_page": PULLS_PER_PAGE})
    url = f"{api}/repos/{repo}/pulls?{query}"
    for read in range(1, max_pages + 1):
        payload, link = _get_json_list(url, GITHUB_HEADERS, opener=opener, timeout=timeout,
                                       source="GitHub", budget=budget)
        for item in payload:
            number = item.get("number") if isinstance(item, dict) else None
            if _number(number) is None:
                # Never drop an unreadable record: pull_record() rejects it, the overview
                # counts it as malformed and marks the repo's list incomplete.
                pulls.append(_pull_fields(item) if isinstance(item, dict) else item)
            elif number not in seen:
                # Creation order is stable across pages; a PR opened mid-fetch can only
                # repeat one. Open PRs from the first pass also repeat in the history pass.
                seen.add(number)
                if number in index:
                    pulls[index[number]] = _pull_fields(item)
                else:
                    index[number] = len(pulls)
                    pulls.append(_pull_fields(item))
        if progress is not None:
            progress[0] += 1
        url = _next_link(link)
        if url is None:
            return True, read
        if not url.startswith(f"{api}/"):
            raise ValueError("GitHub returned an unexpected next page")
    return False, max_pages


# The built-in lister's by-number lookup, picked up by Overview when no get_pull is given.
github_public_pulls.get_pull = github_public_pull
# Both built-in readers take the snapshot's shared GitHubBudget.
github_public_pulls.accepts_budget = github_public_pull.accepts_budget = True


def _accepts_budget(reader):
    return getattr(reader, "__dict__", {}).get("accepts_budget") is True


class AtqReaderNotConfigured(RuntimeError):
    """The built-in ATQ reader has no task-listing URL."""


def _atq_task_fields(task):
    if not isinstance(task, dict):
        return task
    context = task.get("context")
    result = task.get("result")
    repo = context.get("repo") if isinstance(context, dict) else None
    pr_url = result.get("pr_url") if isinstance(result, dict) else None
    pr = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/([1-9][0-9]{0,15})",
                      pr_url, re.IGNORECASE) if isinstance(pr_url, str) else None
    instructions = _text(task.get("instructions"))
    return {"id": task.get("id"), "status": task.get("status"),
            "title": instructions.split("\n", 1)[0][:140] if instructions else None,
            "repo": repo, "last_activity": task.get("updated_at"),
            "pr_numbers": [int(pr[2])] if pr and valid_repo(repo)
            and pr[1].lower() == repo.lower() else None}


def atq_http_tasks(principal, *, url=None, timeout=10, opener=None, max_pages=MAX_ATQ_PAGES):
    """Yield admitted tasks from ATQ's read-only task listing, page by page.

    `url` defaults to $RALF_ATQ_TASKS_URL, the http(s) URL for ATQ's GET /tasks.
    The endpoint returns {"tasks": [...], "count": N}.
    Further pages are followed through a same-origin `Link: <...>; rel="next"`.
    Issues GETs only, with no body and no credentials, so it cannot change ATQ.
    Pages are fetched lazily, only as far as the requested ledger page needs.
    Hitting `max_pages` raises rather than implying the ledger ended there.
    `principal` is accepted for the reader contract and is not sent to ATQ.
    """
    url = url or os.environ.get(ATQ_TASKS_URL_ENV, "")
    origin = urllib.parse.urlsplit(url)
    if origin.scheme not in ("http", "https") or not origin.netloc:
        raise AtqReaderNotConfigured(f"Set {ATQ_TASKS_URL_ENV} to the ATQ task listing URL")
    query = urllib.parse.urlencode({"limit": ATQ_TASK_LIMIT, "include_deferred": "true"})
    url = origin._replace(query=query, fragment="").geturl()
    headers = {"Accept": "application/json", "User-Agent": "ralf-cockpit-overview"}
    for _ in range(max_pages):
        payload, link = _get_json_list(url, headers, opener=opener, timeout=timeout,
                                       source="ATQ", kind=dict)
        tasks = payload.get("tasks")
        if not isinstance(tasks, list):
            raise ValueError("ATQ returned an unexpected payload")
        for task in tasks:
            if isinstance(task, dict) and _text(task.get("status")) in ATQ_UNADMITTED:
                continue
            yield _atq_task_fields(task)
        url = _next_link(link)
        if url is None:
            if len(tasks) >= ATQ_TASK_LIMIT:
                raise ValueError("ATQ listing reached the task limit")
            return
        following = urllib.parse.urlsplit(url)
        if (following.scheme, following.netloc) != (origin.scheme, origin.netloc):
            raise ValueError("ATQ returned an unexpected next page")
    raise ValueError("ATQ listing exceeded the page limit")


class Overview:
    """Build a fresh ledger snapshot on every call. Either reader may be None."""

    def __init__(self, list_tasks=None, list_pulls=None, *, get_pull=None, clock=time.time,
                 github_request_limit=MAX_GITHUB_REQUESTS):
        self._list_tasks, self._list_pulls, self._clock = list_tasks, list_pulls, clock
        if get_pull is None:
            # Only a lookup explicitly attached to the lister (as on github_public_pulls).
            get_pull = getattr(list_pulls, "__dict__", {}).get("get_pull")
        self._get_pull = get_pull if callable(get_pull) else None
        self._github_request_limit = github_request_limit
        self._list_budgeted = _accepts_budget(list_pulls)
        self._get_budgeted = _accepts_budget(self._get_pull)

    def _tasks(self, principal, page):
        start = page * PAGE_SIZE
        source = {"status": "unavailable", "fetched_at": None, "detail": None,
                  "page": page, "page_size": PAGE_SIZE, "first": start + 1,
                  "received": 0, "malformed": 0, "has_more": False}
        if self._list_tasks is None:
            source["detail"] = "No ATQ read adapter is configured"
            return source, []
        records = []
        try:
            records.extend(islice(self._list_tasks(principal), start, start + PAGE_SIZE + 1))
        except Exception as error:
            if not records:
                source["detail"] = f"ATQ read failed ({type(error).__name__})"
                return source, []
            source["detail"] = f"Further ATQ records unavailable ({type(error).__name__})"
        rows = [task_row(record) for record in records[:PAGE_SIZE]]
        has_more = None if source["detail"] else len(records) > PAGE_SIZE
        source.update(status="ok", fetched_at=self._clock(), has_more=has_more,
                      received=len(rows), malformed=rows.count(None))
        return source, [row for row in rows if row is not None]

    def _pulls(self, repo, budget):
        source = {"repo": repo, "status": "unavailable", "fetched_at": None, "detail": None,
                  "complete": False, "open_complete": False, "malformed": 0,
                  "state_unknown": [], "unlinked_open": [], "looked_up": [],
                  "lookups_fetched_at": None}
        if self._list_pulls is None:
            source["detail"] = "No GitHub read adapter is configured"
            return source, None
        try:
            result = (self._list_pulls(repo, budget=budget) if self._list_budgeted
                      else self._list_pulls(repo))
            items = result.get("pulls") if isinstance(result, dict) else None
            fetched = None if items is None else list(islice(items, MAX_PULLS_PER_REPO + 1))
        except GitHubBudgetExhausted as error:
            source["detail"] = str(error)  # stated explicitly, not as a generic failure
            return source, None
        except Exception as error:
            source["detail"] = f"GitHub read failed ({type(error).__name__})"
            return source, None
        if fetched is None:
            source["detail"] = "GitHub reader returned an unexpected result"
            return source, None
        pulls = [pull_record(item) for item in fetched[:MAX_PULLS_PER_REPO]]
        malformed = pulls.count(None)
        # A dropped record could be the task's PR (or an open one), so neither list is complete.
        intact = len(fetched) <= MAX_PULLS_PER_REPO and malformed == 0
        complete = intact and result.get("complete") is True
        history_error = result.get("history_error")
        open_error = result.get("open_error")
        if open_error is not None:
            # Earlier open pages were read; a later one failed. Keep what was fetched.
            complete = intact = False
            reason = ("request budget or rate limit exhausted"
                      if open_error == GitHubBudgetExhausted.__name__
                      else f"read failed ({_text(open_error) or 'error'})")
            source["detail"] = (f"GitHub open-PR listing incomplete: {reason} after the first "
                                "page(s); later open PRs and older PRs are not shown or matched")
        elif history_error == GitHubBudgetExhausted.__name__:
            complete = False
            source["detail"] = ("GitHub history not fetched: request budget or rate limit "
                                "exhausted; older PRs are not shown or matched")
        elif history_error is not None:
            complete = False
            source["detail"] = (f"GitHub history read failed ({_text(history_error) or 'error'}); "
                                "older PRs are not shown or matched")
        pulls = [pull for pull in pulls if pull is not None]
        # A PR with no reported state may be open; the open list cannot be called complete.
        state_unknown = [pull["number"] for pull in pulls if pull["state"] is None]
        open_complete = complete or (intact and result.get("open_complete") is True)
        source.update(status="ok", fetched_at=self._clock(), malformed=malformed,
                      complete=complete, state_unknown=state_unknown,
                      open_complete=open_complete and not state_unknown)
        return source, pulls

    def _lookup_linked(self, rows, pulls_by_repo, budget):
        """Fetch by number the ATQ-linked PRs the listing did not return, read-only."""
        lookups_left = MAX_PULL_LOOKUPS  # separate from the shared GitHub request `budget`
        for repo, (source, pulls) in pulls_by_repo.items():
            if pulls is None or self._get_pull is None:
                continue
            listed_numbers = {pull["number"] for pull in pulls}
            wanted = sorted({number for row in rows if _repo_key(row["repo"]) == repo
                             for number in row["pr_numbers"] or ()
                             if number > 0 and number not in listed_numbers})
            for number in wanted:
                if lookups_left <= 0:
                    return
                lookups_left -= 1
                try:
                    record = pull_record(
                        self._get_pull(source["repo"], number, budget=budget)
                        if self._get_budgeted else self._get_pull(source["repo"], number))
                except Exception:
                    continue  # stays in the row's pulls_missing
                if record is None or record["number"] != number:
                    continue
                pulls.append(record)
                source["looked_up"].append(number)
                # Kept apart from fetched_at, which stays the time the PR list was read.
                source["lookups_fetched_at"] = self._clock()
                if record["state"] is None:
                    source["state_unknown"].append(number)
                    source["open_complete"] = False

    def snapshot(self, principal, page=0):
        atq, rows = self._tasks(principal, page)
        # GitHub owner/name is case-insensitive: one fetch per repo, keyed in lower case.
        # Rows keep ATQ's spelling; the fetch uses the first spelling in sort order.
        spellings = {}
        for row in rows:
            if valid_repo(row["repo"]):
                spellings.setdefault(row["repo"].lower(), set()).add(row["repo"])
        github, pulls_by_repo = [], {}
        budget = GitHubBudget(self._github_request_limit)  # shared by every GitHub read below
        keys = sorted(spellings)
        for position, key in enumerate(keys):
            # Hold one request per later repo, so every repo in view gets its open PRs.
            # Capped so this repo's own first request is always allowed while any remain.
            budget.reserved = min(len(keys) - position - 1,
                                  max(0, budget.limit - budget.used - 1))
            source, pulls = self._pulls(min(spellings[key]), budget)
            github.append(source)
            pulls_by_repo[key] = (source, pulls)
        budget.reserved = 0
        self._lookup_linked(rows, pulls_by_repo, budget)
        for row in rows:
            row["pulls"], row["pulls_detail"], row["pulls_complete"] = None, None, None
            row["pulls_missing"] = None
            if row["repo"] is None:
                row["pulls_status"] = "no_repo"
            elif not valid_repo(row["repo"]):
                row["pulls_status"] = "invalid_repo"
            else:
                source, pulls = pulls_by_repo[row["repo"].lower()]
                row["pulls_status"] = source["status"]
                row["pulls_detail"] = source["detail"]
                if pulls is None:
                    pass
                elif row["pr_numbers"] is not None:
                    # ATQ named the task's PRs: the only confirmed association.
                    wanted = set(row["pr_numbers"])
                    row["pulls"] = [dict(pull, link="atq") for pull in pulls
                                    if pull["number"] in wanted]
                    found = {pull["number"] for pull in row["pulls"]}
                    row["pulls_missing"] = [n for n in row["pr_numbers"] if n not in found]
                    row["pulls_complete"] = source["complete"]
                else:
                    # No explicit ATQ link: unavailable, never inferred from a (reusable) branch.
                    row["pulls_status"] = "no_link"
        for source in github:
            key = source["repo"].lower()
            pulls = pulls_by_repo[key][1] or []
            # Only ATQ's explicit link ties a PR to a task.
            linked = {pull["number"] for row in rows if _repo_key(row["repo"]) == key
                      for pull in row["pulls"] or () if pull["link"] == "atq"}
            # Ascending PR number, independent of the order GitHub listed them in.
            source["unlinked_open"] = sorted(
                (pull for pull in pulls if pull["state"] == "open"
                 and pull["number"] not in linked), key=lambda pull: pull["number"])
        # Request accounting exists only when the GitHub readers count against the budget.
        counted = self._list_budgeted or self._get_budgeted
        return {"generated_at": self._clock(), "cached": False, "atq": atq,
                "github": github, "github_requests": budget.report() if counted else None,
                "rows": rows}


def overview_route(overview, principal, method, path, query=""):
    """Serve GET /api/overview[?page=N]. Returns (status, body[, headers]) or None for other paths."""
    if path != OVERVIEW_PATH:
        return None
    if method != "GET":
        return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "read_only"}, [("Allow", "GET")]
    values = urllib.parse.parse_qs(query, keep_blank_values=True).get("page", ["0"])
    if len(values) != 1 or not re.fullmatch(r"[0-9]{1,5}", values[0]) or int(values[0]) > MAX_PAGE:
        return HTTPStatus.BAD_REQUEST, {"error": "invalid_page"}
    return HTTPStatus.OK, overview.snapshot(principal, int(values[0]))
