"""JSON quote matching through recorded responses, without fetching a source."""
import hashlib
import json
import os
import unittest

from factrefresh import plugin
from tests.support import GraphsCopy, edit_policy, exchanges
from tests.test_refresh import by_node, run


class JsonPages(unittest.TestCase):
    URL = "https://help.example.com/support.txt"
    NODE = "term.example.support"

    def refresh(self, body, quote, fmt="json", max_bytes=None):
        with GraphsCopy() as root:
            def change(policy):
                host = next(h for h in policy["hosts"] if h["host"] == "help.example.com")
                host["format"] = fmt
                if max_bytes is not None:
                    host["maxBytes"] = max_bytes
            edit_policy(root, change)
            path = os.path.join(root, "vendors/example/graph/nodes", self.NODE + ".json")
            with open(path, encoding="utf-8") as f:
                node = json.load(f)
            node["attrs"]["quote"] = quote
            with open(path, "w", encoding="utf-8") as f:
                json.dump(node, f)
            rec = exchanges()
            rec[self.URL] = [{"status": 200, "headers": {"content-type": "application/json"}, "body": body}]
            return by_node(run(root=root, recorded=rec)[0])[self.NODE]

    def test_quote_at_start_of_an_escaped_line_is_found(self):
        for separator in ("\n", "\r\n", "\t"):
            with self.subTest(separator=separator):
                body = json.dumps({"body": "Supported versions:" + separator + "Go SDK v1.46.0 |  Java SDK v1.36.1"})
                self.assertEqual(self.refresh(body, "Go SDK v1.46.0 |  Java SDK v1.36.1")["outcome"], "unchanged")

    def test_escaped_quotes_backslashes_and_unicode_are_decoded(self):
        quote = 'Use "SDK" at C:\\tools\\café.'
        self.assertEqual(self.refresh(json.dumps({"body": quote}), quote)["outcome"], "unchanged")

    def test_nested_values_and_a_top_level_string_are_searched(self):
        quote = "Support answers within two business days."
        for value in ("header\n" + quote, [None, False, 3, {"release": ["header\n" + quote]}]):
            with self.subTest(value=value):
                self.assertEqual(self.refresh(json.dumps(value), quote)["outcome"], "unchanged")

    def test_raw_quotes_and_the_raw_text_hash_remain_compatible(self):
        body = json.dumps({"body": 'Use "SDK"\\tools'})
        for quote in ('"body":', r'Use \"SDK\"\\tools'):
            with self.subTest(quote=quote):
                result = self.refresh(body, quote)
                self.assertEqual(result["outcome"], "unchanged")
                self.assertEqual(result["sha256"], hashlib.sha256(body.encode()).hexdigest())

    def test_a_quote_cannot_join_separate_values_or_keys(self):
        for value, quote in ((["one", "two"], "one two"), (["one", "two"], "two one"), ({"one": "two"}, "one two")):
            with self.subTest(value=value):
                self.assertEqual(self.refresh(json.dumps(value), quote)["outcome"], "changed")

    def test_decoding_retains_whole_word_and_number_boundaries(self):
        for text, quote in (("\nunlimited", "limited"), ("\n$100 a month", "$10"), ("\n1,000 per month", "000 per month")):
            with self.subTest(text=text):
                self.assertEqual(self.refresh(json.dumps({"body": text}), quote)["outcome"], "changed")

    def test_malformed_json_is_unreadable_even_when_the_raw_quote_matches(self):
        for body in ('', '{"body": "Support"', '{"body": "bad\\q Support"}', '{"body": "Support"}\nextra'):
            with self.subTest(body=body):
                result = self.refresh(body, "Support")
                self.assertEqual(result["outcome"], "unreadable")
                self.assertTrue(result["reason"].startswith("unreadable: cannot read JSON"))

    def test_non_json_constants_are_unreadable(self):
        for constant in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(constant=constant):
                body = '{"body":"header\\nSupport answers", "number":' + constant + '}'
                self.assertEqual(self.refresh(body, "Support answers")["outcome"], "unreadable")

    def test_duplicate_keys_are_unreadable_in_either_order_and_when_nested(self):
        values = ['"body":"header\\nSupport answers", "body":"other"',
                  '"body":"other", "body":"header\\nSupport answers"']
        for value in values:
            for body in ('{' + value + '}', '{"nested":{' + value + '}}'):
                with self.subTest(body=body):
                    self.assertEqual(self.refresh(body, "Support answers")["outcome"], "unreadable")

    def test_duplicate_errors_keep_the_first_duplicate_name(self):
        for body, name in (('{"a":0,"z":1,"z":2}', "z"),
                           ('{"":1,"":2}', ""),
                           ('{"z":1,"z":2,"a":1,"a":2,"a":3}', "a")):
            with self.subTest(body=body), self.assertRaises(plugin.Refused) as caught:
                plugin.parse(body)
            self.assertIn(f"a JSON object has the key {name!r} twice", str(caught.exception))

    def test_text_sources_do_not_decode_json_escapes(self):
        body = json.dumps({"body": "header\nSupport answers"})
        self.assertEqual(self.refresh(body, "Support answers", fmt="text")["outcome"], "changed")

    def test_blank_quote_is_unreadable(self):
        self.assertEqual(self.refresh('{"body": "hello"}', " \n\t ")["outcome"], "unreadable")

    def test_original_response_byte_limit_still_applies(self):
        body = json.dumps({"body": "header\nSupport answers"})
        for cap, expected in ((len(body)-1, "unreadable"), (len(body), "unchanged"), (len(body)+1, "unchanged")):
            with self.subTest(cap=cap):
                self.assertEqual(self.refresh(body, "Support answers", max_bytes=cap)["outcome"], expected)
