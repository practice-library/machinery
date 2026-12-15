"""The refresh run against recorded exchanges. Each test names the rule it guards; tests/guards.py removes
each guard in turn and checks that its test then fails."""
from __future__ import annotations

import json
import os
import unittest

from factrefresh.graphs import find_graphs, load_policy
from factrefresh.refresh import Refresher, plain_url
from tests.support import COMMIT, GRAPHS, FIXTURES, RUN_URL, FakeClock, GraphsCopy, Replay, edit_policy, exchanges, pdf

UA = "practice-library-graphs/1 (+https://github.com/practice-library/graphs)"


def run(root=GRAPHS, recorded=None, graph="vendors/example", pace=2.0):
    clock = FakeClock()
    transport = Replay(exchanges() if recorded is None else recorded, clock)
    refresher = Refresher(load_policy(root), transport, clock, pace=pace)
    report = refresher.refresh_graph(root, graph, COMMIT, 7, RUN_URL)
    return report, transport, clock


def by_node(report):
    return {r["node"]: r for r in report["results"]}


class Basic(unittest.TestCase):
    def test_report_matches_the_recorded_golden(self):
        report, _, _ = run()
        with open(os.path.join(FIXTURES, "expect", "vendors-example.json"), encoding="utf-8") as f:
            self.assertEqual(report, json.load(f))

    def test_same_inputs_give_the_same_report(self):
        a, _, _ = run()
        b, _, _ = run()
        self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))

    def test_graphs_are_found_from_data(self):
        self.assertEqual(find_graphs(GRAPHS), ["vendors/example", "vendors/other"])

    def test_outcomes(self):
        r = by_node(run()[0])
        self.assertEqual(r["limit.example.burst"]["outcome"], "unchanged")
        self.assertEqual(r["term.example.support"]["outcome"], "unchanged")
        self.assertEqual(r["plan.example.free"]["outcome"], "changed")
        self.assertTrue(r["plan.example.free"]["reason"].startswith("quote-gone:"))


class OnlyListedHosts(unittest.TestCase):
    def test_unlisted_host_is_reported_and_never_fetched(self):
        report, t, _ = run()
        self.assertFalse([u for u in t.urls() if "unlisted.example.net" in u])
        r = by_node(report)["term.example.offsite"]
        self.assertEqual(r["outcome"], "unreadable")
        self.assertTrue(r["reason"].startswith("blocked:"))

    def test_a_host_listed_for_two_vendors_serves_both(self):
        # One host may be listed once per graph (policy/sources.json allows it). Each graph keeps its own
        # entry, whichever is listed first or last (machinery#49).
        for first in ("example", "other"):
            with self.subTest(listed_first=first), GraphsCopy() as root:
                def add(data):
                    other = next(h for h in data["hosts"] if h["host"] == "docs.other.example.org")
                    mine = dict(other, vendor="example")
                    data["hosts"].remove(other)
                    data["hosts"] += [mine, other] if first == "example" else [other, mine]
                edit_policy(root, add)
                example, t, _ = run(root=root)
                borrowed = by_node(example)["product.example.borrowed"]
                self.assertNotIn("not listed", borrowed.get("reason", ""))
                self.assertTrue([u for u in t.urls() if u == "https://docs.other.example.org/widget"])
                other, _, _ = run(root=root, graph="vendors/other")
                self.assertNotIn("not listed", by_node(other)["product.other.widget"].get("reason", ""))

    def test_each_graph_has_its_own_cap_for_a_shared_host(self):
        # One run refreshes both graphs. The graph refreshed first spends requests on the shared host; the
        # second graph's cap for that host is its own entry's, so it still reads robots.txt and its page
        # there, and every other host of its own (machinery#51 review).
        with GraphsCopy() as root:
            def add(data):
                other = next(h for h in data["hosts"] if h["host"] == "docs.other.example.org")
                data["hosts"].append(dict(other, vendor="example", maxRequestsPerRun=2))
                other["maxRequestsPerRun"] = 5
            edit_policy(root, add)
            clock = FakeClock()
            t = Replay({u: a * 4 for u, a in exchanges().items()}, clock)
            refresher = Refresher(load_policy(root), t, clock, pace=2.0)
            refresher.refresh_graph(root, "vendors/other", COMMIT, 7, RUN_URL)
            together = refresher.refresh_graph(root, "vendors/example", COMMIT, 7, RUN_URL)
            alone, _, _ = run(root=root)
            self.assertEqual(sorted(r["host"] for r in together["robots"]), sorted(r["host"] for r in alone["robots"]))
            self.assertEqual(sorted(by_node(together)), sorted(by_node(alone)))

    def test_a_host_cap_spent_before_robots_skips_only_that_host(self):
        # The graph's cap for one host is already spent when its robots.txt would be read: that host's facts
        # wait for the next run, and the graph's other hosts are still read.
        with GraphsCopy() as root:
            def add(data):
                other = next(h for h in data["hosts"] if h["host"] == "docs.other.example.org")
                data["hosts"].append(dict(other, vendor="example", maxRequestsPerRun=1))
            edit_policy(root, add)
            clock = FakeClock()
            refresher = Refresher(load_policy(root), Replay(exchanges(), clock), clock, pace=2.0)
            refresher.host_requests[("docs.other.example.org", "example")] = 1
            report = refresher.refresh_graph(root, "vendors/example", COMMIT, 7, RUN_URL)
            hosts = {r["host"] for r in report["robots"]}
            self.assertNotIn("docs.other.example.org", hosts)
            self.assertTrue({"docs.example.com", "help.example.com"} <= hosts)
            self.assertNotIn("product.example.borrowed", by_node(report))
            self.assertIn("term.example.support", by_node(report))
            waits = [(n, why) for g, n, why in refresher.skipped if g == "vendors/example"]
            self.assertEqual([n for n, _ in waits], ["product.example.borrowed"])
            self.assertTrue(waits[0][1].startswith("waits: the cap of 1 requests to docs.other.example.org for example"))

    def test_host_listed_for_another_vendor_is_not_fetched_for_this_one(self):
        report, t, _ = run()
        self.assertFalse([u for u in t.urls() if "docs.other.example.org" in u])
        self.assertTrue(by_node(report)["product.example.borrowed"]["reason"].startswith("blocked:"))

    def test_redirect_to_an_unlisted_host_is_not_followed(self):
        rec = exchanges()
        rec["https://docs.example.com/limits"] = [{"status": 302, "headers": {"location": "https://evil.example.net/limits"}}]
        report, t, _ = run(recorded=rec)
        self.assertNotIn("https://evil.example.net/limits", t.urls())
        r = by_node(report)["limit.example.burst"]
        self.assertEqual(r["outcome"], "unreadable")
        self.assertIn("evil.example.net", r["reason"])

    def test_redirect_on_the_same_host_is_followed_and_noted(self):
        rec = exchanges()
        rec["https://docs.example.com/limits"] = [{"status": 301, "headers": {"location": "/v2/limits"}}]
        rec["https://docs.example.com/v2/limits"] = [{"status": 200, "headers": {"content-type": "text/html"}, "file": "limits.html"}]
        r = by_node(run(recorded=rec)[0])["limit.example.burst"]
        self.assertEqual(r["outcome"], "unchanged")
        self.assertEqual(r["finalUrl"], "https://docs.example.com/v2/limits")
        self.assertTrue(r["reason"].startswith("quote-moved:"))

    def test_a_redirect_is_one_fetch_with_its_hops_listed_and_requests_is_the_count_of_fetches(self):
        rec = exchanges()
        rec["https://docs.example.com/limits"] = [{"status": 301, "headers": {"location": "/v2/limits"}}]
        rec["https://docs.example.com/v2/limits"] = [{"status": 200, "headers": {"content-type": "text/html"}, "file": "limits.html"}]
        report, t, _ = run(recorded=rec)
        fetch = [f for f in report["fetches"] if f["url"] == "https://docs.example.com/limits"]
        self.assertEqual(len(fetch), 1)
        self.assertEqual((fetch[0]["kind"], fetch[0]["httpStatus"], fetch[0]["redirects"]),
                         ("page", 200, ["https://docs.example.com/v2/limits"]))
        self.assertNotIn("https://docs.example.com/v2/limits", [f["url"] for f in report["fetches"]])
        self.assertEqual(report["requests"], len(report["fetches"]))
        self.assertEqual(len(t.calls), report["requests"] + 1)  # the hop is a request on the wire, not a fetch

    def test_a_hop_that_got_no_response_leaves_the_fetch_without_a_status(self):
        rec = exchanges()
        rec["https://docs.example.com/limits"] = [{"status": 301, "headers": {"location": "/v2/limits"}}]
        rec["https://docs.example.com/v2/limits"] = [{"error": "timed out"}]
        report, _, _ = run(recorded=rec)
        fetch = [f for f in report["fetches"] if f["url"] == "https://docs.example.com/limits"][0]
        self.assertEqual(fetch["redirects"], ["https://docs.example.com/v2/limits"])
        self.assertNotIn("httpStatus", fetch)

    def test_a_request_that_got_no_response_has_no_http_status(self):
        rec = exchanges()
        rec["https://docs.example.com/limits"] = [{"error": "timed out"}]
        report, _, _ = run(recorded=rec)
        fetch = [f for f in report["fetches"] if f["url"] == "https://docs.example.com/limits"][0]
        self.assertNotIn("httpStatus", fetch)
        self.assertEqual(fetch["bytes"], 0)


class RobotsFirst(unittest.TestCase):
    def test_robots_is_read_before_any_page(self):
        _, t, _ = run()
        urls = t.urls()
        first_page = min(i for i, u in enumerate(urls) if not u.endswith("/robots.txt"))
        self.assertEqual({u for u in urls[:first_page]},
                         {"https://docs.example.com/robots.txt", "https://help.example.com/robots.txt"})

    def test_disallow_aborts_before_any_page(self):
        rec = exchanges()
        rec["https://docs.example.com/robots.txt"] = [{"status": 200, "body": "User-agent: *\nDisallow: /plans\n"}]
        report, t, _ = run(recorded=rec)
        self.assertTrue(all(u.endswith("/robots.txt") for u in t.urls()))
        self.assertIn("aborted", report)
        self.assertEqual(report["results"], [])
        self.assertEqual(report["robots"][0]["verdict"], "disallowed")

    def test_our_own_group_overrides_star(self):
        rec = exchanges()
        rec["https://docs.example.com/robots.txt"] = [{"status": 200, "body":
            "User-agent: *\nAllow: /\n\nUser-agent: Practice-Library-Graphs\nDisallow: /pricing\n"}]
        self.assertIn("aborted", run(recorded=rec)[0])

    def test_unreachable_robots_aborts(self):
        rec = exchanges()
        rec["https://docs.example.com/robots.txt"] = [{"status": 500, "body": ""}]
        report, t, _ = run(recorded=rec)
        self.assertTrue(all(u.endswith("/robots.txt") for u in t.urls()))
        self.assertIn("aborted", report)
        self.assertEqual(report["robots"][0]["verdict"], "unreachable")
        self.assertEqual(report["robots"][0]["httpStatus"], 500)

    def test_network_error_on_robots_aborts(self):
        rec = exchanges()
        rec["https://docs.example.com/robots.txt"] = [{"error": "timed out"}]
        report, _, _ = run(recorded=rec)
        self.assertIn("aborted", report)

    def test_429_on_robots_is_not_absent(self):
        rec = exchanges()
        rec["https://docs.example.com/robots.txt"] = [{"status": 429, "headers": {"retry-after": "1"}}]
        report, _, _ = run(recorded=rec)
        self.assertIn("aborted", report)

    def test_robots_4xx_means_absent_and_the_run_goes_on(self):
        report, _, _ = run()
        help_ = [r for r in report["robots"] if r["host"] == "help.example.com"][0]
        self.assertEqual(help_["verdict"], "absent")
        self.assertEqual(by_node(report)["term.example.support"]["outcome"], "unchanged")


class Unreachable(unittest.TestCase):
    def test_5xx_is_unreadable_never_a_verdict(self):
        rec = exchanges()
        rec["https://docs.example.com/plans"] = [{"status": 500, "body": "oops"}]
        r = by_node(run(recorded=rec)[0])["plan.example.free"]
        self.assertEqual(r["outcome"], "unreadable")
        self.assertEqual(r["httpStatus"], 500)

    def test_429_with_short_retry_after_waits_and_retries_once(self):
        rec = exchanges()
        rec["https://docs.example.com/plans"] = [
            {"status": 429, "headers": {"retry-after": "5"}},
            {"status": 200, "headers": {"content-type": "text/html"}, "file": "plans.html"}]
        report, t, clock = run(recorded=rec)
        self.assertEqual(t.urls().count("https://docs.example.com/plans"), 2)
        self.assertIn(5, clock.slept)
        self.assertEqual(by_node(report)["plan.example.free"]["outcome"], "changed")

    def test_429_twice_stops_the_host_without_a_third_request(self):
        rec = exchanges()
        rec["https://docs.example.com/limits"] = [
            {"status": 429, "headers": {"retry-after": "5"}}, {"status": 429, "headers": {"retry-after": "5"}}]
        report, t, _ = run(recorded=rec)
        self.assertEqual(t.urls().count("https://docs.example.com/limits"), 2)
        r = by_node(report)
        # limit.example.burst is the oldest fact; every later docs.example.com fact is unreadable, unfetched
        for node in ("limit.example.burst", "plan.example.free", "price.example.input", "rule.example.fair-use"):
            self.assertEqual(r[node]["outcome"], "unreadable", node)
            self.assertEqual(r[node]["httpStatus"], 429, node)
            self.assertEqual(r[node]["retryAfterSeconds"], 5, node)
        self.assertNotIn("https://docs.example.com/plans", t.urls())
        self.assertEqual(r["term.example.support"]["outcome"], "unchanged")  # another host goes on

    def test_retry_after_beyond_the_limit_is_not_waited_for(self):
        report, t, clock = run()
        r = by_node(report)["price.example.input"]
        self.assertEqual(t.urls().count("https://docs.example.com/pricing"), 1)
        self.assertEqual(r["outcome"], "unreadable")
        self.assertEqual(r["retryAfterSeconds"], 3600)
        self.assertNotIn(3600, clock.slept)

    def test_page_larger_than_max_bytes_is_unreadable(self):
        rec = exchanges()
        rec["https://docs.example.com/plans"] = [{"status": 200, "headers": {"content-type": "text/html"},
                                                  "body": "<p>" + "x" * 5000 + "</p>"}]
        r = by_node(run(recorded=rec)[0])["plan.example.free"]
        self.assertEqual(r["outcome"], "unreadable")
        self.assertIn("maxBytes", r["reason"])

    def test_page_that_is_not_text_is_unreadable(self):
        rec = exchanges()
        rec["https://docs.example.com/plans"] = [{"status": 200, "headers": {"content-type": "application/pdf"}, "body": "%PDF"}]
        self.assertEqual(by_node(run(recorded=rec)[0])["plan.example.free"]["outcome"], "unreadable")


class PdfPages(unittest.TestCase):
    """help.example.com switched to format pdf; its one fact is term.example.support."""
    URL = "https://help.example.com/support.txt"
    NODE = "term.example.support"

    def refresh(self, body: bytes, ctype="application/pdf", max_bytes=None, quote=None):
        def to_pdf(policy):
            for h in policy["hosts"]:
                if h["host"] == "help.example.com":
                    h["format"] = "pdf"
                    if max_bytes is not None:
                        h["maxBytes"] = max_bytes
        with GraphsCopy() as root:
            edit_policy(root, to_pdf)
            if quote is not None:
                path = os.path.join(root, "vendors/example/graph/nodes", self.NODE + ".json")
                with open(path, encoding="utf-8") as f:
                    node = json.load(f)
                node["attrs"]["quote"] = quote
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(node, f)
            rec = exchanges()
            rec[self.URL] = [{"status": 200, "headers": {"content-type": ctype} if ctype else {}, "bytes": body}]
            return by_node(run(root=root, recorded=rec)[0])[self.NODE]

    def test_quote_in_the_pdf_text_is_unchanged(self):
        r = self.refresh(pdf("Support answers within", "two business days."))
        self.assertEqual(r["outcome"], "unchanged")

    def test_quote_not_in_the_pdf_text_is_changed(self):
        r = self.refresh(pdf("Support answers within three business days."))
        self.assertEqual(r["outcome"], "changed")

    def test_a_pdf_served_without_a_content_type_is_read(self):
        self.assertEqual(self.refresh(pdf("Support answers within two business days."), ctype=None)["outcome"],
                         "unchanged")

    def test_a_pdf_host_answering_html_is_unreadable(self):
        r = self.refresh(b"<p>Support answers within two business days.</p>", ctype="text/html")
        self.assertEqual(r["outcome"], "unreadable")
        self.assertEqual(r["reason"], "unreadable: not a PDF (text/html)")

    def test_a_truncated_pdf_is_unreadable(self):
        data = pdf("Support answers within two business days.")
        r = self.refresh(data[:len(data) // 2])
        self.assertEqual(r["outcome"], "unreadable")
        self.assertIn("cut off", r["reason"])

    def test_a_malformed_pdf_is_unreadable(self):
        r = self.refresh(b"%PDF-1.4\nthis is not a PDF body\n%%EOF\n")
        self.assertEqual(r["outcome"], "unreadable")
        self.assertIn("cannot be read", r["reason"])

    def test_max_bytes_counts_the_downloaded_bytes(self):
        data = pdf("Support answers within two business days.")
        self.assertEqual(self.refresh(data, max_bytes=len(data))["outcome"], "unchanged")
        r = self.refresh(data, max_bytes=len(data) - 1)
        self.assertEqual(r["outcome"], "unreadable")
        self.assertIn("maxBytes", r["reason"])

    def test_a_quote_stored_as_table_cells_is_unreadable_on_a_pdf_never_changed(self):
        r = self.refresh(pdf("Support | answers within two business days."),
                         quote="| Support | answers within two business days. |")
        self.assertEqual(r["outcome"], "unreadable")
        self.assertIn("table cells", r["reason"])


class Hardening(unittest.TestCase):
    def test_an_empty_stored_quote_is_unreadable_never_unchanged(self):
        with GraphsCopy() as root:
            path = os.path.join(root, "vendors/example/graph/nodes/limit.example.burst.json")
            with open(path, encoding="utf-8") as f:
                node = json.load(f)
            node["attrs"]["quote"] = "   "
            with open(path, "w", encoding="utf-8") as f:
                json.dump(node, f)
            r = by_node(run(root=root)[0])["limit.example.burst"]
        self.assertEqual(r["outcome"], "unreadable")
        self.assertIn("empty", r["reason"])

    def test_a_host_where_every_quote_fails_is_distrusted(self):
        rec = exchanges()
        page = {"status": 200, "headers": {"content-type": "text/html"}, "file": "challenge.html"}
        rec["https://docs.example.com/limits"] = [dict(page)]
        rec["https://docs.example.com/plans"] = [dict(page)]
        report, _, _ = run(recorded=rec)
        r = by_node(report)
        for node in ("limit.example.burst", "rule.example.fair-use", "plan.example.free"):
            self.assertEqual(r[node]["outcome"], "unreadable", node)
            self.assertTrue(r[node]["reason"].startswith("blocked:"), node)
        self.assertFalse([x for x in report["results"] if x["outcome"] == "changed"])
        self.assertEqual(r["term.example.support"]["outcome"], "unchanged")  # another host is judged on its own

    def test_a_redirect_robots_txt_disallows_is_not_followed(self):
        rec = exchanges()
        rec["https://docs.example.com/limits"] = [{"status": 302, "headers": {"location": "/private/limits"}}]
        rec["https://docs.example.com/private/limits"] = [
            {"status": 200, "headers": {"content-type": "text/html"}, "file": "limits.html"}]
        report, t, _ = run(recorded=rec)
        self.assertNotIn("https://docs.example.com/private/limits", t.urls())
        r = by_node(report)["limit.example.burst"]
        self.assertEqual(r["outcome"], "unreadable")
        self.assertIn("disallows", r["reason"])

    def test_a_redirect_to_a_listed_host_whose_robots_txt_was_not_read_is_not_followed(self):
        rec = exchanges()
        rec["https://docs.example.com/limits"] = [{"status": 302, "headers": {"location": "https://status.example.com/limits"}}]
        report, t, _ = run(recorded=rec)
        self.assertFalse([u for u in t.urls() if "status.example.com" in u])
        r = by_node(report)["limit.example.burst"]
        self.assertEqual(r["outcome"], "unreadable")
        self.assertIn("was not read", r["reason"])

    def test_a_redirect_to_a_url_that_is_not_plain_https_is_not_followed(self):
        rec = exchanges()
        rec["https://docs.example.com/limits"] = [{"status": 302, "headers": {"location": "http://docs.example.com/limits"}}]
        rec["http://docs.example.com/limits"] = [{"status": 200, "headers": {"content-type": "text/html"}, "file": "limits.html"}]
        report, t, _ = run(recorded=rec)
        self.assertNotIn("http://docs.example.com/limits", t.urls())
        self.assertIn("not a plain https URL", by_node(report)["limit.example.burst"]["reason"])

    def test_a_robots_txt_redirect_to_an_unlisted_host_is_not_followed(self):
        rec = exchanges()
        rec["https://docs.example.com/robots.txt"] = [{"status": 301, "headers": {"location": "https://evil.example.net/robots.txt"}}]
        rec["https://evil.example.net/robots.txt"] = [{"status": 200, "body": "User-agent: *\nAllow: /\n"}]
        report, t, _ = run(recorded=rec)
        self.assertNotIn("https://evil.example.net/robots.txt", t.urls())
        self.assertIn("aborted", report)
        self.assertEqual(report["robots"][0]["verdict"], "unreachable")
        self.assertNotIn("httpStatus", report["robots"][0])  # an unreachable record may carry only 429 or a 5xx
        self.assertEqual(report["fetches"][0]["httpStatus"], 301)  # the fetch keeps what the host answered

    def test_a_robots_txt_redirect_on_the_same_host_is_followed(self):
        rec = exchanges()
        rec["https://docs.example.com/robots.txt"] = [{"status": 301, "headers": {"location": "/robots-v2.txt"}}]
        rec["https://docs.example.com/robots-v2.txt"] = [{"status": 200, "file": "robots-allow.txt"}]
        report, _, _ = run(recorded=rec)
        self.assertNotIn("aborted", report)
        self.assertEqual(report["robots"][0]["verdict"], "allowed")

    def test_redirects_stop_after_max_hops(self):
        rec = exchanges()
        chain = ["https://docs.example.com/limits"] + [f"https://docs.example.com/hop{i}" for i in range(1, 9)]
        for here, there in zip(chain, chain[1:]):
            rec[here] = [{"status": 301, "headers": {"location": there}}]
        report, t, _ = run(recorded=rec)
        self.assertEqual(sum(1 for u in t.urls() if u in chain), 6)  # the first request and five redirects
        self.assertIn("more than 5 redirects", by_node(report)["limit.example.burst"]["reason"])

    def test_retry_after_as_an_http_date_is_honoured(self):
        rec = exchanges()
        rec["https://docs.example.com/plans"] = [
            {"status": 429, "headers": {"retry-after": "Sat, 31 Oct 2026 12:00:40 GMT"}},
            {"status": 200, "headers": {"content-type": "text/html"}, "file": "plans.html"}]
        report, t, clock = run(recorded=rec)
        self.assertEqual(t.urls().count("https://docs.example.com/plans"), 2)
        self.assertTrue(any(30 <= s <= 40 for s in clock.slept), clock.slept)
        self.assertEqual(by_node(report)["plan.example.free"]["outcome"], "changed")


class Safety(unittest.TestCase):
    def test_a_robots_txt_cut_at_max_bytes_aborts(self):
        rec = exchanges()
        long_robots = "User-agent: *\n" + "Allow: /allowed\n" * 400 + "Disallow: /plans\n"
        rec["https://docs.example.com/robots.txt"] = [{"status": 200, "body": long_robots}]
        report, t, _ = run(recorded=rec)
        self.assertGreater(len(long_robots), 4096)  # maxBytes of docs.example.com in the fixture
        self.assertTrue(all(u.endswith("/robots.txt") for u in t.urls()))
        self.assertIn("aborted", report)
        self.assertEqual(report["robots"][0]["verdict"], "unreachable")
        self.assertNotIn("httpStatus", report["robots"][0])
        self.assertIn("maxBytes", report["aborted"]["reason"])

    def test_a_source_with_a_port_or_userinfo_is_blocked_and_kept_out_of_the_report(self):
        with GraphsCopy() as root:
            for node_id, src in (("limit.example.burst", "https://docs.example.com:8443/limits"),
                                 ("plan.example.free", "https://reader@docs.example.com/plans")):
                path = os.path.join(root, f"vendors/example/graph/nodes/{node_id}.json")
                with open(path, encoding="utf-8") as f:
                    node = json.load(f)
                node["source"] = src
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(node, f)
            clock = FakeClock()
            t = Replay(exchanges(), clock)
            refresher = Refresher(load_policy(root), t, clock)
            report = refresher.refresh_graph(root, "vendors/example", COMMIT, 7, RUN_URL)
        self.assertFalse([u for u in t.urls() if ":8443" in u or "reader@" in u])
        self.assertNotIn("limit.example.burst", by_node(report))
        self.assertNotIn("plan.example.free", by_node(report))
        self.assertEqual(sorted(n for _, n, _ in refresher.skipped), ["limit.example.burst", "plan.example.free"])
        self.assertTrue(all(why.startswith("blocked:") for _, _, why in refresher.skipped))
        self.assertTrue(all(plain_url(r["source"]) for r in report["results"]))


class SchemaUrl(unittest.TestCase):
    def skipped_for(self, src):
        with GraphsCopy() as root:
            path = os.path.join(root, "vendors/example/graph/nodes/limit.example.burst.json")
            with open(path, encoding="utf-8") as f:
                node = json.load(f)
            node["source"] = src
            with open(path, "w", encoding="utf-8") as f:
                json.dump(node, f)
            clock = FakeClock()
            t = Replay(exchanges(), clock)
            refresher = Refresher(load_policy(root), t, clock)
            report = refresher.refresh_graph(root, "vendors/example", COMMIT, 7, RUN_URL)
        self.assertNotIn(src, t.urls())
        self.assertNotIn("limit.example.burst", by_node(report))
        self.assertEqual([n for _, n, _ in refresher.skipped], ["limit.example.burst"])
        self.assertTrue(all(plain_url(r["source"]) for r in report["results"]))

    def test_a_source_longer_than_the_schema_allows_is_blocked(self):
        src = "https://docs.example.com/" + "a" * 2000
        self.assertGreater(len(src), 2000)
        self.skipped_for(src)

    def test_a_source_with_a_trailing_newline_is_blocked(self):
        self.skipped_for("https://docs.example.com/limits\n")

    def test_a_url_one_character_over_the_schema_length_is_not_plain(self):
        src = "https://docs.example.com/" + "a" * (2001 - len("https://docs.example.com/"))
        self.assertEqual(len(src), 2001)
        self.assertFalse(plain_url(src))

    def test_a_robots_txt_redirect_to_a_url_that_is_not_plain_https_is_not_followed(self):
        rec = exchanges()
        rec["https://docs.example.com/robots.txt"] = [{"status": 301, "headers": {"location": "http://docs.example.com/robots.txt"}}]
        rec["http://docs.example.com/robots.txt"] = [{"status": 200, "body": "User-agent: *\nAllow: /\n"}]
        report, t, _ = run(recorded=rec)
        self.assertNotIn("http://docs.example.com/robots.txt", t.urls())
        self.assertIn("aborted", report)
        self.assertEqual(report["robots"][0]["verdict"], "unreachable")

    def test_a_url_of_exactly_the_schema_length_is_plain(self):
        src = "https://docs.example.com/" + "a" * (2000 - len("https://docs.example.com/"))
        self.assertEqual(len(src), 2000)
        self.assertTrue(plain_url(src))


class TableQuotes(unittest.TestCase):
    def run_row(self, stored, page):
        with GraphsCopy() as root:
            path = os.path.join(root, "vendors/example/graph/nodes/plan.example.free.json")
            with open(path, encoding="utf-8") as f:
                node = json.load(f)
            node["attrs"]["quote"] = stored
            with open(path, "w", encoding="utf-8") as f:
                json.dump(node, f)
            rec = exchanges()
            rec["https://docs.example.com/plans"] = [{"status": 200, "headers": {"content-type": "text/html"}, "body": page}]
            return by_node(run(root=root, recorded=rec)[0])["plan.example.free"]

    def test_a_stored_markdown_row_is_found_as_cells_of_a_table_row(self):
        r = self.run_row("| Free | 1,000 calls |", "<table><tr><td>Free</td><td>1,000 <b>calls</b></td></tr></table>")
        self.assertEqual(r["outcome"], "unchanged")

    def test_a_stored_markdown_row_with_a_changed_cell_is_changed(self):
        r = self.run_row("| Free | 1,000 calls |", "<table><tr><td>Free</td><td>1,500 calls</td></tr></table>")
        self.assertEqual(r["outcome"], "changed")

    def test_a_stored_markdown_row_is_not_found_in_running_text(self):
        r = self.run_row("| Free | 1,000 calls |", "<p>Free 1,000 calls</p>")
        self.assertEqual(r["outcome"], "changed")


class Pacing(unittest.TestCase):
    def test_every_request_sends_the_listed_user_agent(self):
        _, t, _ = run()
        self.assertTrue(t.calls)
        self.assertTrue(all(c[1].get("User-Agent") == UA for c in t.calls))

    def test_requests_to_one_host_are_paced(self):
        _, t, _ = run(pace=2.0)
        last = {}
        for url, _h, at in t.calls:
            host = url.split("/")[2]
            if host in last:
                self.assertGreaterEqual((at - last[host]).total_seconds(), 2.0, url)
            last[host] = at

    def test_facts_sharing_a_source_share_one_request(self):
        report, t, _ = run()
        self.assertEqual(t.urls().count("https://docs.example.com/limits"), 1)
        self.assertEqual(by_node(report)["rule.example.fair-use"]["outcome"], "unchanged")

    def test_recently_read_facts_are_not_due(self):
        report, t, _ = run()
        self.assertNotIn("https://docs.example.com/features", t.urls())
        self.assertNotIn("feature.example.fresh", by_node(report))

    def test_run_cap_bounds_requests_and_takes_the_oldest_first(self):
        with GraphsCopy() as root:
            edit_policy(root, lambda p: p.update(maxRequestsPerRun=3))
            report, t, _ = run(root=root)
        self.assertEqual(len(t.calls), 3)
        self.assertEqual(report["requests"], 3)
        # two robots.txt, then the oldest fact's page
        self.assertEqual(t.urls()[2], "https://docs.example.com/limits")
        self.assertNotIn("plan.example.free", by_node(report))

    def test_run_cap_is_shared_by_every_graph_of_the_run(self):
        with GraphsCopy() as root:
            edit_policy(root, lambda p: p.update(maxRequestsPerRun=6))
            clock = FakeClock()
            t = Replay(exchanges(), clock)
            refresher = Refresher(load_policy(root), t, clock)
            refresher.refresh_graph(root, "vendors/example", COMMIT, 7, RUN_URL)
            other = refresher.refresh_graph(root, "vendors/other", COMMIT, 7, RUN_URL)
        self.assertEqual(len(t.calls), 6)
        self.assertEqual(other["requests"], 0)
        self.assertEqual(other["robots"], [])

    def test_host_cap_bounds_requests_to_that_host(self):
        with GraphsCopy() as root:
            edit_policy(root, lambda p: p["hosts"][0].update(maxRequestsPerRun=2))
            report, t, _ = run(root=root)
        self.assertEqual(sum(1 for u in t.urls() if "docs.example.com" in u), 2)
        self.assertEqual(by_node(report)["term.example.support"]["outcome"], "unchanged")


class IgnoreInterval(unittest.TestCase):
    """--ignore-interval: every fact is due whatever minIntervalDays; caps, robots.txt and pacing still hold.
    The run starts on 2026-10-31; feature.example.fresh was read on 2026-10-30 and its host's minIntervalDays is 7."""

    FEATURES = "https://docs.example.com/features"

    def run_with(self, ignore_interval, root=GRAPHS, measured_at=None):
        recorded = exchanges()
        recorded[self.FEATURES] = [{"status": 200, "headers": {"content-type": "text/html"},
                                    "body": "<p>Webhooks are available on every plan.</p>"}]
        # the recorded 503 on /pricing stops docs.example.com for the run; a 404 leaves it open for /features
        recorded["https://docs.example.com/pricing"] = [{"status": 404, "body": ""}]
        if measured_at is not None:
            path = os.path.join(root, "vendors/example/graph/nodes/feature.example.fresh.json")
            with open(path, encoding="utf-8") as f:
                node = json.load(f)
            node["measuredAt"] = measured_at
            with open(path, "w", encoding="utf-8") as f:
                json.dump(node, f)
        clock = FakeClock()
        t = Replay(recorded, clock)
        refresher = Refresher(load_policy(root), t, clock, ignore_interval=ignore_interval)
        return refresher.refresh_graph(root, "vendors/example", COMMIT, 7, RUN_URL), t

    def test_a_fact_read_yesterday_is_due(self):
        report, t = self.run_with(True)
        self.assertIn(self.FEATURES, t.urls())
        self.assertEqual(by_node(report)["feature.example.fresh"]["outcome"], "unchanged")
        # robots.txt still comes first, and pages of one host are still 2 s apart
        self.assertEqual(t.urls()[0], "https://docs.example.com/robots.txt")
        docs = [at for url, _h, at in t.calls if url.startswith("https://docs.example.com/")]
        self.assertTrue(all((b - a).total_seconds() >= 2.0 for a, b in zip(docs, docs[1:])))

    def test_without_the_flag_the_7_and_6_day_boundary_holds(self):
        report, t = self.run_with(False)  # read yesterday: not due
        self.assertNotIn(self.FEATURES, t.urls())
        self.assertNotIn("feature.example.fresh", by_node(report))
        for measured_at, due in (("2026-10-24", True), ("2026-10-25", False)):  # 7 days, 6 days
            with GraphsCopy() as root:
                report, t = self.run_with(False, root=root, measured_at=measured_at)
            self.assertEqual(self.FEATURES in t.urls(), due, measured_at)
            self.assertEqual("feature.example.fresh" in by_node(report), due, measured_at)

    def test_the_run_cap_still_limits_the_run(self):
        with GraphsCopy() as root:
            edit_policy(root, lambda p: p.update(maxRequestsPerRun=3))
            report, t = self.run_with(True, root=root)
        self.assertEqual(len(t.calls), 3)
        self.assertEqual(report["requests"], 3)
        self.assertNotIn(self.FEATURES, t.urls())  # the newest fact waits for the next run

    def test_the_host_cap_still_limits_the_run(self):
        with GraphsCopy() as root:
            edit_policy(root, lambda p: p["hosts"][0].update(maxRequestsPerRun=2))
            report, t = self.run_with(True, root=root)
        self.assertEqual(sum(1 for u in t.urls() if "docs.example.com" in u), 2)


if __name__ == "__main__":
    unittest.main()
