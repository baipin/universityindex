"""Offline regression checks for automated publication safeguards."""
import copy
import gzip
import hashlib
import io
import json
from pathlib import Path
import sys
import unittest
import tempfile
import zlib
import yaml
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from collect_admissions import review_is_current
from discover_editions import qs_edition_matches, subject_paths, usnews_edition, discover
from update_data import ranking_signature, validate_candidate
from fetch_sources import decode_response, fetch
from import_rankings import the_source, us_source, parse_us_rows, us_pages


class DownloadTests(unittest.TestCase):
    def test_plain_gzip_and_deflate_preserve_json_text(self):
        raw = '<script id="__NEXT_DATA__">{"school":"臺灣"}</script>'.encode('utf-8')
        for payload, encoding in [(raw, None), (gzip.compress(raw), 'gzip'),
                                  (gzip.compress(raw), None), (zlib.compress(raw), 'deflate')]:
            with self.subTest(encoding=encoding):
                self.assertEqual(decode_response(payload, encoding), raw.decode('utf-8'))

    def test_corrupt_gzip_cache_is_refetched_and_repaired(self):
        url = 'https://example.edu/rankings'
        raw = b'<script id="__NEXT_DATA__">{"year":"2027"}</script>'
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            path = cache / (hashlib.sha256(url.encode()).hexdigest() + '.html')
            path.write_text(gzip.compress(raw).decode('utf-8', errors='replace'), encoding='utf-8')
            response = io.BytesIO(gzip.compress(raw))
            response.headers = {'Content-Encoding': 'gzip'}
            with patch('fetch_sources.CACHE', cache), patch('fetch_sources.urllib.request.urlopen', return_value=response) as request:
                self.assertEqual(fetch(url), raw.decode())
                request.assert_called_once()
            self.assertEqual(path.read_text(encoding='utf-8'), raw.decode())


class TheSourceTests(unittest.TestCase):
    def test_challenge_missing_payload_and_incomplete_table_retain_original_evidence(self):
        path = ROOT / 'data/rankings/the.json'
        expected = json.loads(path.read_text(encoding='utf-8'))
        for content in ['<title>Just a moment</title>', '<html>Changed layout</html>',
                        '<script id="__NEXT_DATA__">{"rankingsTableConfig":{"year":"2027","rankingsData":{"data":[]}}}</script>']:
            with self.subTest(content=content), patch('import_rankings.fetch', return_value=content):
                config, raw, retained, warning = the_source('https://example.edu/the', '2027', path)
                self.assertIsNone(config)
                self.assertIsNone(raw)
                self.assertEqual(retained, expected)
                self.assertIn('preserved verified snapshot', warning)

    def test_valid_live_payload_is_used(self):
        rows = [dict(rank=str(i), nid=str(i), name='School '+str(i), location='UK', url='/school-'+str(i)) for i in range(1, 151)]
        config = dict(year='2028', jsonUrl='https://example.edu/data', rankingsData={'data': rows})
        raw = '<script id="__NEXT_DATA__">'+json.dumps({'rankingsTableConfig': config})+'</script>'
        with patch('import_rankings.fetch', return_value=raw):
            actual, evidence, retained, warning = the_source('https://example.edu/the', '2028', ROOT / 'nonexistent-snapshot.json')
        self.assertEqual(actual, config)
        self.assertEqual(evidence, raw)
        self.assertIsNone(retained)
        self.assertIsNone(warning)

    def test_outage_without_snapshot_remains_a_failure(self):
        with patch('import_rankings.fetch', side_effect=OSError('offline')):
            with self.assertRaises(FileNotFoundError):
                the_source('https://example.edu/the', '2028', ROOT / 'nonexistent-snapshot.json')


class UsSourceTests(unittest.TestCase):
    def test_blocked_page_stops_further_pagination(self):
        with patch('import_rankings.fetch', return_value='Title: Verification required') as request:
            with self.assertRaisesRegex(ValueError, 'no usable ranking entries'):
                us_pages(True)
            request.assert_called_once()

    def test_empty_and_partial_live_lists_preserve_exact_snapshot(self):
        path = ROOT / 'data/rankings/usnews.json'
        expected = json.loads(path.read_text(encoding='utf-8'))
        for text in ['', '## [Harvard](https://www.usnews.com/education/best-global-universities/harvard-university-166027)\n) United States|\n[**#1** in**Best Global Universities**']:
            with self.subTest(text=text), patch('import_rankings.us_pages', return_value=[('https://example.edu/list', text)]):
                rows, raw, retained, warning = us_source({'year': '2027–2028'}, True, path)
                self.assertEqual(rows, [])
                self.assertIsNone(raw)
                self.assertEqual(retained, expected)
                self.assertIn('Incomplete US News import:', warning)

    def test_complete_list_and_duplicate_page(self):
        raw = '\n'.join('## [School '+str(i)+'](https://www.usnews.com/education/best-global-universities/school-'+str(i)+')\n) United States|\n[**#'+str(i)+'** in**Best Global Universities**' for i in range(1, 151))
        rows = parse_us_rows([('https://example.edu/list', raw)] * 2)
        self.assertEqual(len(rows), 150)
        self.assertEqual(rows[0]['rank'], 1)
        self.assertEqual(rows[-1]['rank'], 150)


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.url = "https://example.edu/admissions"
        self.entry = {"fieldSources": {"english": self.url}, "sourceFingerprints": {self.url: {"sha256": "old", "contentSha256": "same"}}}

    def test_unchanged_text_keeps_review_even_when_html_changes(self):
        self.assertTrue(review_is_current(self.entry, {self.url: {"sha256": "new", "contentSha256": "same"}}))

    def test_changed_text_invalidates_previous_review(self):
        self.assertFalse(review_is_current(self.entry, {self.url: {"sha256": "new", "contentSha256": "changed"}}))

    def test_unavailable_or_missing_baseline_does_not_recertify(self):
        self.assertFalse(review_is_current(self.entry, {}))
        self.entry["sourceFingerprints"] = {}
        self.assertFalse(review_is_current(self.entry, {self.url: {"sha256": "new"}}))


class EditionTests(unittest.TestCase):
    def test_http_success_or_link_alone_cannot_confirm_edition(self):
        old = '<title>QS Rankings 2027</title><a href="/2028">2028</a><script>"rank_url":"/data.txt"</script>'
        self.assertTrue(qs_edition_matches(old, "2027"))
        self.assertFalse(qs_edition_matches(old, "2028"))
        self.assertFalse(qs_edition_matches("<title>QS Rankings 2028</title>", "2028"))

    def test_subject_hub_uses_only_requested_year(self):
        raw = '<a href="/university-rankings/university-subject-rankings/2026/law">law</a><a href="/university-rankings/university-subject-rankings/2027/law">law</a>'
        self.assertEqual(len(subject_paths(raw, 2027)), 1)
        self.assertIn("/2027/", subject_paths(raw, 2027)[0])

    def test_usnews_requires_explicit_edition(self):
        self.assertEqual(usnews_edition("Title: Latest\nMarkdown Content:\n2027-2028 Best Global Universities"), "2027–2028")
        with self.assertRaises(ValueError):
            usnews_edition("Published 2027, Best Global Universities")
        with self.assertRaises(ValueError):
            usnews_edition("2027–2030 Best Global Universities")

    def test_unverified_future_pages_do_not_advance_year(self):
        current = json.loads((ROOT / "data/ranking-editions.json").read_text(encoding="utf-8"))
        def page(url):
            if "usnews.com" in url:
                return "Title: Publication\nMarkdown Content:\n" + current["usnews"]["year"] + " Best Global Universities"
            return "<title>Not found</title>"
        with patch("discover_editions.fetch", side_effect=page):
            result, warnings = discover(current)
        self.assertEqual(result, current)

    def test_usnews_outage_does_not_invent_an_edition(self):
        current = json.loads((ROOT / "data/ranking-editions.json").read_text(encoding="utf-8"))
        with patch("discover_editions.fetch", side_effect=OSError("temporary outage")):
            result, warnings = discover(current)
        self.assertEqual(result["usnews"]["year"], current["usnews"]["year"])
        self.assertIn("unavailable", result["usnews"])
        self.assertTrue(warnings)


class CandidateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads((ROOT / "data/universities.json").read_text(encoding="utf-8"))
        cls.checks = json.loads((ROOT / "data/admissions/checks.json").read_text(encoding="utf-8"))["sources"]

    def test_published_snapshot_passes(self):
        validate_candidate(self.data, self.data, self.checks)

    def test_partial_rankings_and_mass_outage_are_rejected(self):
        broken = copy.deepcopy(self.data)
        broken["schools"] = broken["schools"][:10]
        with self.assertRaises(ValueError):
            validate_candidate(self.data, broken, self.checks)
        with self.assertRaises(ValueError):
            validate_candidate(self.data, self.data, [])

    def test_edition_regression_is_rejected(self):
        broken = copy.deepcopy(self.data)
        broken["meta"]["rankings"][0]["year"] = "2000"
        with self.assertRaises(ValueError):
            validate_candidate(self.data, broken, self.checks)

    def test_timestamps_do_not_cause_daily_noop_commits(self):
        other = copy.deepcopy(self.data)
        other["meta"]["generatedAt"] = "2099-01-01T00:00:00Z"
        other["meta"]["rankings"][0]["checkedAt"] = "2099-01-01"
        other["meta"]["rankings"][0]["sha256"] = "different-html"
        self.assertEqual(ranking_signature(self.data), ranking_signature(other))


class WorkflowTests(unittest.TestCase):
    def test_workflow_yaml_and_schedule(self):
        path = ROOT / ".github/workflows/update-data.yml"
        config = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        self.assertEqual(config["permissions"]["contents"], "write")
        self.assertEqual([s["cron"] for s in config["on"]["schedule"]], ["17 2 1 * *"])
        self.assertEqual(config['on']['workflow_dispatch']['inputs']['mode']['default'], 'all')
        mode = next(s for s in config['jobs']['update']['steps'] if s.get('id') == 'mode')
        self.assertIn('mode="${REQUESTED:-all}"', mode['run'])
        self.assertIn('then mode=all', mode['run'])
        self.assertEqual(config["concurrency"]["cancel-in-progress"], "false")
        self.assertIn("workflow_dispatch", config["on"])
        self.assertEqual(config["on"]["workflow_dispatch"]["inputs"]["mode"]["options"], ["rankings", "admissions", "all", "validate"])
        check = yaml.load((ROOT / ".github/workflows/checks.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        self.assertIn("push", check["on"])


if __name__ == "__main__":
    unittest.main()
