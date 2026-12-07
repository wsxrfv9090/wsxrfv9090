#!/usr/bin/env python3
"""Unit tests for scripts/generate_commits_chart.py."""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import xml.etree.ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import generate_commits_chart as chart  # noqa: E402


class MonthWindowTests(unittest.TestCase):
    def test_leap_year_and_current_month_clamping(self) -> None:
        end_dt = dt.datetime(2024, 3, 15, 10, 30, 0, tzinfo=dt.timezone.utc)
        windows = chart.build_month_windows(2024, 1, end_dt)
        self.assertEqual(len(windows), 3)
        self.assertEqual(windows[0], (2024, 1, "2024-01-01T00:00:00Z", "2024-01-31T23:59:59Z"))
        self.assertEqual(windows[1], (2024, 2, "2024-02-01T00:00:00Z", "2024-02-29T23:59:59Z"))
        self.assertEqual(windows[2], (2024, 3, "2024-03-01T00:00:00Z", "2024-03-15T10:30:00Z"))

    def test_trim_leading_pre_creation_zeros_keeps_backdated_commits(self) -> None:
        created = dt.datetime(2023, 5, 10, 0, 0, 0, tzinfo=dt.timezone.utc)
        months = [
            chart.MonthCount(2022, 1, 0),
            chart.MonthCount(2022, 2, 4),
            chart.MonthCount(2022, 3, 0),
            chart.MonthCount(2023, 5, 0),
        ]
        trimmed = chart.trim_leading_pre_creation_zeros(months, created)
        self.assertEqual([m.ym for m in trimmed], ["2022-02", "2022-03", "2023-05"])

    def test_trim_leading_pre_creation_zeros_keeps_from_created_month_even_if_zero(self) -> None:
        created = dt.datetime(2023, 5, 10, 0, 0, 0, tzinfo=dt.timezone.utc)
        months = [
            chart.MonthCount(2023, 3, 0),
            chart.MonthCount(2023, 4, 0),
            chart.MonthCount(2023, 5, 0),
            chart.MonthCount(2023, 6, 7),
        ]
        trimmed = chart.trim_leading_pre_creation_zeros(months, created)
        self.assertEqual([m.ym for m in trimmed], ["2023-05", "2023-06"])


class GraphQLFetcherTests(unittest.TestCase):
    def test_fetch_all_time_combines_commits_and_restricted_counts(self) -> None:
        responses = [
            # detect_use_viewer
            {"viewer": {"login": "wsxrfv9090"}},
            # fetch_user_profile_span
            {
                "viewer": {
                    "login": "wsxrfv9090",
                    "createdAt": "2026-10-03T12:00:00Z",
                    "contributionsCollection": {"contributionYears": [2026]},
                }
            },
            # monthly batch (3 months: Oct, Nov, Dec 2026)
            {
                "viewer": {
                    "m0": {"totalCommitContributions": 20, "restrictedContributionsCount": 5},
                    "m1": {"totalCommitContributions": 42, "restrictedContributionsCount": 0},
                    "m2": {"totalCommitContributions": 11, "restrictedContributionsCount": 3},
                }
            },
        ]

        with mock.patch.object(chart, "graphql_request", side_effect=responses) as mock_req:
            login, months = chart.fetch_all_time_monthly_commits(
                "fake-token",
                "wsxrfv9090",
                now=dt.datetime(2026, 12, 7, 1, 0, 0, tzinfo=dt.timezone.utc),
                batch_size=6,
            )

        self.assertEqual(login, "wsxrfv9090")
        self.assertEqual(mock_req.call_count, 3)
        self.assertEqual([(m.ym, m.commits) for m in months], [("2026-10", 25), ("2026-11", 42), ("2026-12", 14)])

    def test_fetch_monthly_batch_splits_on_splittable_timeout_only(self) -> None:
        batch = chart.build_month_windows(
            2026, 1, dt.datetime(2026, 2, 28, 23, 59, 59, tzinfo=dt.timezone.utc)
        )
        side_effects = [
            chart.GitHubAPIError("HTTP 502: timeout", splittable=True),
            {"user": {"m0": {"totalCommitContributions": 10, "restrictedContributionsCount": 2}}},
            {"user": {"m0": {"totalCommitContributions": 7, "restrictedContributionsCount": 0}}},
        ]
        with mock.patch.object(chart, "graphql_request", side_effect=side_effects):
            result = chart.fetch_monthly_batch(
                "fake-token",
                "wsxrfv9090",
                batch,
                use_viewer=False,
                include_restricted=True,
            )
        self.assertEqual([r.commits for r in result], [12, 7])

    def test_fetch_monthly_batch_does_not_split_on_auth_error(self) -> None:
        batch = chart.build_month_windows(
            2026, 1, dt.datetime(2026, 4, 30, 23, 59, 59, tzinfo=dt.timezone.utc)
        )
        with mock.patch.object(
            chart,
            "graphql_request",
            side_effect=chart.GitHubAPIError("HTTP 401: Bad credentials", splittable=False),
        ) as mock_req:
            with self.assertRaises(chart.GitHubAPIError):
                chart.fetch_monthly_batch(
                    "bad-token",
                    "wsxrfv9090",
                    batch,
                    use_viewer=False,
                    include_restricted=True,
                )
        self.assertEqual(mock_req.call_count, 1)


class ChartMathAndSvgTests(unittest.TestCase):
    def test_compute_y_ticks_clean_and_covers_max(self) -> None:
        for peak in (0, 1, 3, 7, 19, 48, 105, 186, 432, 1250, 14200):
            ticks = chart.compute_y_ticks(peak)
            self.assertEqual(ticks[0], 0)
            self.assertGreaterEqual(ticks[-1], peak)
            self.assertTrue(all(ticks[i] < ticks[i + 1] for i in range(len(ticks) - 1)))

    def test_monotone_cubic_never_overshoots_bounds(self) -> None:
        # Sharp spike surrounded by zeros (classic Catmull-Rom overshoot trap).
        points = [(0.0, 264.0), (50.0, 264.0), (100.0, 112.0), (150.0, 264.0), (200.0, 264.0)]
        path = chart.monotone_cubic_path(points, y_min=112.0, y_max=264.0)
        self.assertTrue(path.startswith("M 0.00,264.00"))
        # Every y coordinate in path must stay within [112.0, 264.0].
        tokens = [tok for tok in path.split() if "," in tok]
        for tok in tokens:
            _, y_str = tok.split(",", 1)
            y_val = float(y_str)
            self.assertGreaterEqual(y_val, 112.0)
            self.assertLessEqual(y_val, 264.0)

    def test_render_svg_valid_xml_across_edge_cases(self) -> None:
        scenarios = [
            [],
            [chart.MonthCount(2026, 12, 0)],
            [chart.MonthCount(2026, 12, 37)],
            [chart.MonthCount(2026, m, (m * 17) % 90) for m in range(1, 13)],
            [
                chart.MonthCount(2022 + i // 12, (i % 12) + 1, (i * 29 + 13) % 210)
                for i in range(55)
            ],
        ]
        for months in scenarios:
            for theme in (chart.LIGHT_THEME, chart.DARK_THEME):
                svg = chart.render_svg("wsxrfv9090", months, theme)
                root = ET.fromstring(svg)
                self.assertTrue(root.tag.endswith("svg"))
                # Deterministic rendering
                self.assertEqual(svg, chart.render_svg("wsxrfv9090", months, theme))

    def test_cli_with_input_json_writes_both_svgs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            data_path = tmp / "sample.json"
            data_path.write_text(
                json.dumps(
                    {
                        "username": "wsxrfv9090",
                        "months": [
                            {"ym": "2025-11", "commits": 32},
                            {"ym": "2025-12", "commits": 88},
                            {"ym": "2026-01", "commits": 54},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            out_dir = tmp / "out"
            rc = chart.main(["--input-json", str(data_path), "--output-dir", str(out_dir)])
            self.assertEqual(rc, 0)
            light = out_dir / "commits-over-time-light.svg"
            dark = out_dir / "commits-over-time-dark.svg"
            self.assertTrue(light.exists())
            self.assertTrue(dark.exists())
            self.assertIn("174", light.read_text(encoding="utf-8"))
            self.assertIn("88", dark.read_text(encoding="utf-8"))

    def test_resolve_gh_cli_token(self) -> None:
        fake_proc = mock.Mock(stdout="gho_example_token\n")
        with mock.patch.object(chart.subprocess, "run", return_value=fake_proc):
            self.assertEqual(chart.resolve_gh_cli_token(), "gho_example_token")


if __name__ == "__main__":
    unittest.main()
