"""The refresh run: for each graph, re-read the source of every fact that is due and say whether its quote
is still there. It follows the rules in spec/README.md of the graphs repository:

1. robots.txt of every host first; a disallow of a path we would fetch, or a robots.txt that cannot be read,
   aborts the graph's run before any page is fetched;
2. only hosts listed for the graph's vendor in policy/sources.json, redirects included, within each host's
   request, byte and time caps, with the listed user agent;
3. one run-wide request cap, robots.txt included; facts not reached wait for the next run, oldest first;
4. on 429 or 503, one retry after a short enough Retry-After, else the host is stopped for the run;
5. unchanged, changed or unreadable for each fact fetched.

Requests are sequential, so there is never more than one connection to a host, and two requests to the
same host are at least `pace` seconds apart. Facts sharing a source share one request.
"""
from __future__ import annotations

import email.utils
import hashlib
import math
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from . import robots as robotstxt
from .graphs import Host, Policy, load_nodes
from .http import Response, TransportError
from .text import PDF_MIME, Unreadable, has_cells, has_quote, json_strings, page_rows, page_text, pdf_text, quote_form, quote_is_empty

REDIRECTS = (301, 302, 303, 307, 308)
MAX_HOPS = 5
DEFAULT_PACE_SECONDS = 2.0
MIN_PAGES_FOR_HOST_VERDICT = 2  # pages of one host that must all miss their quote before the host is distrusted
# The url pattern of spec/refresh-report: lower-case host, printable ASCII path.
# The url definition of spec/refresh-report: at most 2000 characters, lower-case host, printable ASCII path.
URL_RE = re.compile(r"https://[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+(/[!-~]*)?")
URL_MAX_LENGTH = 2000


def plain_url(url: str) -> bool:
    """Whether the report's schema accepts this URL: the whole string must match (fullmatch, so not even a
    trailing newline is let through) within the schema's length cap."""
    return len(url) <= URL_MAX_LENGTH and URL_RE.fullmatch(url) is not None
TEXT_TYPES = ("application/json", "application/xhtml+xml", "application/xml")


class Clock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def stamp(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class CapReached(Exception):
    def __init__(self, scope: str) -> None:
        super().__init__(scope)
        self.scope = scope  # "run" or "host"


@dataclass
class Page:
    fetched_at: str
    status: Optional[int] = None
    final_url: Optional[str] = None
    text: Optional[str] = None  # set only when the page was read
    rows: Optional[List[List[str]]] = field(default_factory=list)  # its tables' rows, for a quote stored as cells; None for a PDF
    reason: Optional[str] = None  # why it could not be read
    retry_after: Optional[int] = None
    json_texts: List[str] = field(default_factory=list)  # decoded string values, searched separately


class Refresher:
    def __init__(self, policy: Policy, transport, clock: Optional[Clock] = None,
                 pace: float = DEFAULT_PACE_SECONDS, deadline: Optional[datetime] = None,
                 ignore_interval: bool = False) -> None:
        self.policy = policy
        self.transport = transport
        self.clock = clock or Clock()
        self.pace = pace
        self.deadline = deadline  # no request starts that could still be running at this time
        self.ignore_interval = ignore_interval  # every fact is due, whatever minIntervalDays; nothing else changes
        self.run_requests = 0  # across every graph of the run
        # Each policy entry (host, vendor) has its own cap. Pacing is per host name, whichever graph asks.
        self.host_requests: Dict[Tuple[str, str], int] = {}
        self.last_request: Dict[str, datetime] = {}
        self.graph_fetches: List[dict] = []  # the report's fetches: one per request, redirect hops folded in
        self.skipped: List[Tuple[str, str, str]] = []

    # -- one request -------------------------------------------------------------------------------------
    def _request(self, host: Host, url: str, kind: str, hop: bool = False) -> Response:
        """One request. `hop` marks a redirect followed from the previous one: it is noted in that fetch's
        `redirects` and counts against the caps, but is not a fetch of its own."""
        if self.run_requests >= self.policy.max_requests:
            raise CapReached("run")
        if self.host_requests.get((host.host, host.vendor), 0) >= host.max_requests:
            raise CapReached("host")
        last = self.last_request.get(host.host)
        wait = self.pace - (self.clock.now() - last).total_seconds() if last is not None else 0.0
        if self.deadline is not None and (
                self.clock.now() + timedelta(seconds=max(wait, 0.0) + host.timeout_seconds)) > self.deadline:
            # the caller's time cap: a request that, after its pacing wait, could still be running at the
            # deadline does not start; the rest waits for the next run
            raise CapReached("run")
        if wait > 0:
            self.clock.sleep(wait)
        self.run_requests += 1
        self.host_requests[(host.host, host.vendor)] = self.host_requests.get((host.host, host.vendor), 0) + 1
        headers = {"User-Agent": self.policy.user_agent, "Accept": "text/html, text/plain, text/markdown, */*;q=0.1"}
        if hop:
            fetch = self.graph_fetches[-1]
            fetch["redirects"].append(url)
        else:
            fetch = {"url": url, "kind": kind, "bytes": 0, "redirects": [], "startedAt": stamp(self.clock.now())}
            self.graph_fetches.append(fetch)
        try:
            resp = self.transport.get(url, headers, host.timeout_seconds, host.max_bytes)
        except TransportError:
            fetch.pop("httpStatus", None)  # no response from the last hop: the fetch has no final status
            fetch["bytes"] = 0
            raise
        finally:
            self.last_request[host.host] = self.clock.now()
        fetch["httpStatus"] = resp.status
        fetch["bytes"] = len(resp.body)
        return resp

    def _retry_after(self, value: Optional[str]) -> Optional[int]:
        if value is None:
            return None
        value = value.strip()
        if value.isdigit():
            return int(value)
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when is None or when.tzinfo is None:
            return None
        return max(0, math.ceil((when - self.clock.now()).total_seconds()))

    # -- robots.txt --------------------------------------------------------------------------------------
    def _robots(self, host: Host, urls: List[str]) -> Tuple[Optional[dict], Optional[robotstxt.Rules], Optional[str]]:
        """(record, rules, abort reason). Raises CapReached if the first request cannot start."""
        url, at_host = f"https://{host.host}/robots.txt", host
        for _hop in range(MAX_HOPS + 1):
            try:
                resp = self._request(at_host, url, "robots", hop=_hop > 0)
            except CapReached:
                if not _hop:
                    raise
                # The redirect chain has no final response. Keep the original fetch and hops.
                self.graph_fetches[-1].pop("httpStatus", None)
                rec = {"host": host.host, "fetchedAt": stamp(self.clock.now()), "verdict": "unreachable"}
                return rec, None, f"robots.txt of {host.host} could not be read: cap stopped a redirect"
            except TransportError as err:
                rec = {"host": host.host, "fetchedAt": stamp(self.clock.now()), "verdict": "unreachable"}
                return rec, None, f"robots.txt of {host.host} could not be read: {err}"
            if resp.status not in REDIRECTS:
                break
            # RFC 9309 follows up to five redirects; we follow them only to hosts listed for the same vendor.
            target = urljoin(url, resp.headers.get("location", ""))
            listed = self.policy.host_for(urlsplit(target).hostname or "", host.vendor) if plain_url(target) else None
            if listed is None:
                break  # an unlisted target: recorded as unreachable below
            url, at_host = target, listed
        rec = {"host": host.host, "fetchedAt": stamp(self.clock.now()), "httpStatus": resp.status}
        if 200 <= resp.status < 300 and resp.truncated:
            # A robots.txt cut at maxBytes may have lost a later Disallow: it cannot be read whole.
            rec["verdict"] = "unreachable"
            del rec["httpStatus"]  # the schema allows a status on an unreachable record only for 429 and 5xx
            return rec, None, f"robots.txt of {host.host} is larger than maxBytes ({at_host.max_bytes}); not read whole"
        if 200 <= resp.status < 300:
            rules = robotstxt.parse(resp.body.decode("utf-8", "replace"), self.policy.user_agent)
            denied = [u for u in urls if not rules.allows(u)]
            if denied:
                rec["verdict"] = "disallowed"
                return rec, None, f"robots.txt of {host.host} disallows {urlsplit(denied[0]).path}"
            rec["verdict"] = "allowed"
            return rec, rules, None
        # A 429 asks us to slow down, not that there is no robots.txt: treat it as unreachable, like a 5xx.
        if 400 <= resp.status < 500 and resp.status != 429:
            rec["verdict"] = "absent"
            return rec, robotstxt.Rules([]), None
        rec["verdict"] = "unreachable"
        if not (resp.status == 429 or 500 <= resp.status <= 599):
            del rec["httpStatus"]  # a redirect that was not followed: the schema allows only 429 and 5xx here
        return rec, None, f"robots.txt of {host.host} could not be read: HTTP {resp.status}"

    # -- one page ----------------------------------------------------------------------------------------
    def _page(self, src: str, host: Host, vendor: str, rules: Dict[str, robotstxt.Rules],
              stopped: Dict[str, Page]) -> Page:
        url = src
        for _hop in range(MAX_HOPS + 1):
            if host.host in stopped:
                return stopped[host.host]
            retried = False
            while True:
                try:
                    resp = self._request(host, url, "page", hop=_hop > 0 and not retried)
                except TransportError as err:
                    return Page(stamp(self.clock.now()), reason=f"unreachable: {err}")
                at = stamp(self.clock.now())
                if resp.status in (429, 503):
                    wait = self._retry_after(resp.headers.get("retry-after"))
                    if not retried and wait is not None and wait <= self.policy.retry_after_max:
                        retried = True
                        self.clock.sleep(wait)
                        continue
                    told = f"Retry-After {wait}" if wait is not None else "no usable Retry-After"
                    why = "after the one retry" if retried else (
                        "beyond retryAfterMaxSeconds" if wait is not None else "so no retry")
                    page = Page(at, status=resp.status, retry_after=wait,
                                reason=f"unreachable: {resp.status} with {told}, {why}; {host.host} stopped for this run")
                    stopped[host.host] = page
                    return page
                break
            if resp.status in REDIRECTS:
                target = urljoin(url, resp.headers.get("location", ""))
                if not resp.headers.get("location"):
                    return Page(at, status=resp.status, reason=f"unreachable: HTTP {resp.status} without Location")
                if not plain_url(target):
                    return Page(at, status=resp.status, reason=f"blocked: redirect to {target[:120]}, not a plain https URL")
                nhost = urlsplit(target).hostname or ""
                listed = self.policy.host_for(nhost, vendor)
                if listed is None:
                    return Page(at, status=resp.status,
                                reason=f"blocked: redirect to {nhost}, not listed for {vendor} in policy/sources.json")
                if listed.host not in rules:
                    return Page(at, status=resp.status,
                                reason=f"blocked: redirect to {nhost}, whose robots.txt was not read this run")
                if not rules[listed.host].allows(target):
                    return Page(at, status=resp.status,
                                reason=f"blocked: redirect to {target[:120]}, which robots.txt of {nhost} disallows")
                url, host = target, listed
                continue
            if not 200 <= resp.status < 300:
                return Page(at, status=resp.status, reason=f"unreachable: HTTP {resp.status}")
            ctype = resp.headers.get("content-type", "")
            mime = ctype.split(";", 1)[0].strip().lower()
            pdf = host.format == "pdf"
            if mime and not ((mime == PDF_MIME) if pdf else
                             (mime.startswith("text/") or mime in TEXT_TYPES or mime.endswith("+json"))):
                return Page(at, status=resp.status, final_url=url,
                            reason=f"unreadable: not {'a PDF' if pdf else 'text'} ({mime})")
            if resp.truncated:
                return Page(at, status=resp.status, final_url=url,
                            reason=f"unreadable: larger than maxBytes ({host.max_bytes}) of {host.host}")
            if pdf:
                try:
                    text = pdf_text(resp.body)
                except Unreadable as err:
                    return Page(at, status=resp.status, final_url=url, reason=str(err)[:300])
                return Page(at, status=resp.status, final_url=url, text=text, rows=None)
            m = re.search(r"charset=([\w.-]+)", ctype, re.I)
            try:
                body = resp.body.decode(m.group(1) if m else "utf-8", "replace")
            except LookupError:
                body = resp.body.decode("utf-8", "replace")
            try:
                values = json_strings(body) if host.format == "json" else []
            except Unreadable as err:
                return Page(at, status=resp.status, final_url=url, reason=str(err))
            return Page(at, status=resp.status, final_url=url, text=page_text(body, host.format),
                        rows=page_rows(body, host.format), json_texts=values)
        return Page(stamp(self.clock.now()), reason=f"unreachable: more than {MAX_HOPS} redirects")

    # -- one graph ---------------------------------------------------------------------------------------
    def refresh_graph(self, root: str, graph: str, commit: str, run_id: int, run_url: str) -> dict:
        return self.refresh_nodes(load_nodes(root, graph), graph, graph.split("/", 1)[1], commit, run_id, run_url)

    def refresh_nodes(self, nodes: List[dict], graph: str, vendor: str, commit: str, run_id: int,
                      run_url: str) -> dict:
        """One report for these nodes: the graph's run, or one work unit's share of it."""
        self.graph_fetches = []
        self.skipped: List[Tuple[str, str, str]] = []  # (graph, node, reason): facts left out of the report
        started = self.clock.now()
        today: date = started.date()
        results: List[dict] = []
        due: List[Tuple[dict, Host]] = []
        for node in nodes:
            src = node["source"]
            if not plain_url(src):
                # A port, userinfo, upper case or a scheme other than https: never fetched. The report's
                # url pattern rejects such a source too, so it is logged instead of reported, and the rest
                # of the graph's report stays valid.
                self.skipped.append((graph, node["id"], f"blocked: source {src[:120]} is not a plain https URL; not fetched"))
                continue
            parts = urlsplit(src)
            host = self.policy.host_for(parts.hostname or "", vendor) if parts.scheme == "https" else None
            if host is None:
                # Not fetched: an unknown host is skipped and reported, never fetched.
                results.append({"node": node["id"], "source": src, "fetchedAt": stamp(started),
                                "outcome": "unreadable",
                                "reason": f"blocked: {parts.hostname} is not listed for {vendor} in policy/sources.json; not fetched"})
                continue
            age = (today - date.fromisoformat(node["measuredAt"])).days
            if age < host.min_interval_days and not self.ignore_interval:
                continue  # read recently enough; minIntervalDays of its host
            due.append((node, host))
        due.sort(key=lambda p: (p[0]["measuredAt"], p[0]["id"]))

        robots: List[dict] = []
        rules: Dict[str, robotstxt.Rules] = {}
        aborts: List[str] = []
        listed = {h.host: h for _, h in due}  # this graph's entry for each host it reads
        for name in sorted(listed):
            try:
                rec, rule, reason = self._robots(listed[name], [n["source"] for n, h in due if h.host == name])
            except CapReached as cap:
                if cap.scope == "run":
                    break  # run-wide cap reached: hosts not read are not fetched
                # This graph's own cap for the host is spent: its facts there wait for the next run, and each
                # is named with the reason, as facts left out of the report are.
                entry = listed[name]
                for node, h in due:
                    if h.host == name:
                        self.skipped.append((graph, node["id"], f"waits: the cap of {entry.max_requests} requests to {name} for {vendor} is spent this run; read next run"))
                continue
            robots.append(rec)
            if reason:
                aborts.append(reason)
            else:
                rules[name] = rule

        report: dict = {
            "schemaVersion": 1, "graph": graph, "commit": commit,
            "run": {"id": run_id, "url": run_url, "startedAt": stamp(started), "finishedAt": ""},
            "requests": 0, "fetches": [], "robots": robots, "results": [],
        }
        if aborts:
            report["aborted"] = {"reason": ("blocked: " + "; ".join(aborts))[:300]}
        else:
            pages: Dict[str, Page] = {}
            stopped: Dict[str, Page] = {}
            read: List[Tuple[str, str, dict]] = []  # (host, source, result)
            for node, host in due:
                if host.host not in rules:
                    continue
                src = node["source"]
                page = pages.get(src)
                if page is None:
                    try:
                        page = self._page(src, host, vendor, rules, stopped)
                    except CapReached as cap:
                        if cap.scope == "run":
                            break  # the rest waits for the next run
                        continue  # this host's cap: its other facts wait too
                    pages[src] = page
                read.append((host.host, src, self._result(node, page)))
            results += self._distrust_hosts_where_every_quote_failed(read)
            report["results"] = sorted(results, key=lambda r: r["node"])
        report["fetches"] = self.graph_fetches
        report["requests"] = len(self.graph_fetches)
        report["run"]["finishedAt"] = stamp(self.clock.now())
        return report

    @staticmethod
    def _distrust_hosts_where_every_quote_failed(read: List[Tuple[str, str, dict]]) -> List[dict]:
        """A host that answered 200 for at least MIN_PAGES_FOR_HOST_VERDICT pages without one quote on any of
        them is most likely serving a challenge or error page, not changed facts: its `changed` results become
        `unreadable`, so they never become one pull request per fact."""
        hosts = sorted({h for h, _, _ in read})
        for host in hosts:
            mine = [(src, r) for h, src, r in read if h == host and r["outcome"] in ("changed", "unchanged")]
            pages = {src for src, _ in mine}
            if len(pages) < MIN_PAGES_FOR_HOST_VERDICT or any(r["outcome"] == "unchanged" for _, r in mine):
                continue
            for _, r in mine:
                r["outcome"] = "unreadable"
                r["reason"] = (f"blocked: no quote was found on any of the {len(pages)} pages read from {host}, "
                               f"which looks like a challenge or error page, not a verdict")
        return [r for _, _, r in read]

    @staticmethod
    def _result(node: dict, page: Page) -> dict:
        r: dict = {"node": node["id"], "source": node["source"]}
        if page.final_url:
            r["finalUrl"] = page.final_url
        if page.status is not None:
            r["httpStatus"] = page.status
        r["fetchedAt"] = page.fetched_at
        if page.text is None:
            r["outcome"] = "unreadable"
            r["reason"] = page.reason
            if page.retry_after is not None:
                r["retryAfterSeconds"] = page.retry_after
            return r
        r["sha256"] = hashlib.sha256(page.text.encode("utf-8")).hexdigest()
        quote = quote_form(node["attrs"]["quote"])
        cells = quote.get("cells")
        if quote_is_empty(" ".join(cells) if cells is not None else quote["text"]):
            r["outcome"] = "unreadable"
            r["reason"] = "unreadable: the stored quote is empty, so nothing can be confirmed"
            return r
        if cells is not None and page.rows is None:
            r["outcome"] = "unreadable"
            r["reason"] = "unreadable: a quote stored as table cells cannot be matched in a PDF's text"
            return r
        if has_cells(page.rows, cells) if cells is not None else (
                has_quote(page.text, quote["text"]) or any(has_quote(text, quote["text"]) for text in page.json_texts)):
            r["outcome"] = "unchanged"
            if page.final_url != node["source"]:
                r["reason"] = f"quote-moved: the source redirects to {page.final_url}; the quote is there"[:300]
        else:
            r["outcome"] = "changed"
            r["reason"] = "quote-gone: the page was read and the quote is not in its text"
        return r
