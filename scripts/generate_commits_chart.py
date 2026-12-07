#!/usr/bin/env python3
"""Fetch all-time monthly GitHub commit counts (including private counts) and render light/dark SVGs.

Uses only the Python standard library so it runs fast with zero dependencies in GitHub Actions.
Private repository names and commit messages are never queried or written anywhere.
"""

from __future__ import annotations

import argparse
import calendar
import dataclasses
import datetime as dt
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

GRAPHQL_URL = "https://api.github.com/graphql"
USER_AGENT = "wsxrfv9090-commits-chart/1.0"
MONTH_ABBR = (
    "",
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


@dataclasses.dataclass(frozen=True)
class MonthCount:
    year: int
    month: int
    commits: int
    commit_contributions: int = 0
    restricted_contributions: int = 0

    @property
    def ym(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"

    @property
    def short_label(self) -> str:
        return f"{MONTH_ABBR[self.month]} '{self.year % 100:02d}"

    @property
    def medium_label(self) -> str:
        return f"{MONTH_ABBR[self.month]} {self.year}"


@dataclasses.dataclass(frozen=True)
class Theme:
    name: str
    bg: str
    border: str
    divider: str
    grid: str
    baseline: str
    year_grid: str
    title: str
    text: str
    muted: str
    line: str
    area_top: str
    area_top_opacity: str
    area_bottom: str
    area_bottom_opacity: str
    dot_fill: str
    dot_ring: str
    pill_bg: str
    pill_border: str
    pill_text: str


LIGHT_THEME = Theme(
    name="light",
    bg="#ffffff",
    border="#d0d7de",
    divider="#eaeef2",
    grid="#eaeef2",
    baseline="#d0d7de",
    year_grid="#eef2f6",
    title="#1f2328",
    text="#1f2328",
    muted="#656d76",
    line="#1a7f37",
    area_top="#2da44e",
    area_top_opacity="0.24",
    area_bottom="#2da44e",
    area_bottom_opacity="0.01",
    dot_fill="#1a7f37",
    dot_ring="#ffffff",
    pill_bg="#f6f8fa",
    pill_border="#d0d7de",
    pill_text="#1f2328",
)

DARK_THEME = Theme(
    name="dark",
    bg="#0d1117",
    border="#30363d",
    divider="#21262d",
    grid="#21262d",
    baseline="#30363d",
    year_grid="#1b2028",
    title="#e6edf3",
    text="#e6edf3",
    muted="#8b949e",
    line="#39d353",
    area_top="#39d353",
    area_top_opacity="0.26",
    area_bottom="#39d353",
    area_bottom_opacity="0.01",
    dot_fill="#39d353",
    dot_ring="#0d1117",
    pill_bg="#161b22",
    pill_border="#30363d",
    pill_text="#e6edf3",
)


class GitHubAPIError(RuntimeError):
    """Raised when GitHub GraphQL API returns an unrecoverable error."""

    def __init__(self, message: str, *, splittable: bool = False) -> None:
        super().__init__(message)
        self.splittable = splittable


def graphql_request(
    token: str,
    query: str,
    variables: dict[str, Any] | None = None,
    *,
    timeout: int = 30,
    max_retries: int = 3,
    api_url: str = GRAPHQL_URL,
) -> dict[str, Any]:
    """Execute a GitHub GraphQL request with retry on transient server/rate errors."""
    payload = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }

    last_error: Exception | None = None
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(api_url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code in (429, 500, 502, 503, 504) and attempt < max_retries:
                delay = min(2**attempt * 1.5, 15.0)
                time.sleep(delay)
                last_error = GitHubAPIError(
                    f"HTTP {exc.code}: {err_body[:300]}", splittable=True
                )
                continue
            raise GitHubAPIError(
                f"GitHub GraphQL HTTP {exc.code}: {err_body[:400]}",
                splittable=exc.code in (500, 502, 503, 504),
            ) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt < max_retries:
                delay = min(2**attempt * 1.5, 15.0)
                time.sleep(delay)
                last_error = GitHubAPIError(f"Network error: {exc}", splittable=True)
                continue
            raise GitHubAPIError(
                f"Network error calling GitHub GraphQL: {exc}", splittable=True
            ) from exc

        if "errors" in body and body["errors"]:
            messages = "; ".join(str(e.get("message", e)) for e in body["errors"])
            is_transient = any(
                hint in messages.lower()
                for hint in (
                    "something went wrong",
                    "timeout",
                    "timed out",
                    "temporarily unavailable",
                    "max node limit",
                )
            )
            if is_transient and attempt < max_retries:
                time.sleep(min(2**attempt * 1.5, 15.0))
                last_error = GitHubAPIError(f"GraphQL error: {messages}", splittable=True)
                continue
            raise GitHubAPIError(f"GraphQL error: {messages}", splittable=is_transient)

        if "data" not in body or body["data"] is None:
            raise GitHubAPIError("GitHub GraphQL response missing 'data' field.")

        return body["data"]

    raise GitHubAPIError(
        f"GitHub GraphQL failed after retries: {last_error}",
        splittable=getattr(last_error, "splittable", False),
    )


def parse_iso_utc(value: str) -> dt.datetime:
    """Parse an ISO-8601 UTC timestamp such as 2022-05-14T18:22:10Z."""
    normalized = value.replace("Z", "+00:00")
    parsed = dt.datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def build_month_windows(
    start_year: int,
    start_month: int,
    end_dt: dt.datetime,
) -> list[tuple[int, int, str, str]]:
    """Return inclusive UTC (year, month, from_iso, to_iso) tuples through end_dt."""
    end_utc = end_dt.astimezone(dt.timezone.utc)
    if (start_year, start_month) > (end_utc.year, end_utc.month):
        start_year, start_month = end_utc.year, end_utc.month

    windows: list[tuple[int, int, str, str]] = []
    year, month = start_year, start_month
    while (year, month) <= (end_utc.year, end_utc.month):
        last_day = calendar.monthrange(year, month)[1]
        from_dt = dt.datetime(year, month, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
        month_end_dt = dt.datetime(year, month, last_day, 23, 59, 59, tzinfo=dt.timezone.utc)
        to_dt = min(month_end_dt, end_utc)
        if to_dt < from_dt:
            to_dt = from_dt
        windows.append(
            (
                year,
                month,
                from_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                to_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
        )
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return windows


def detect_use_viewer(token: str, username: str) -> bool:
    """Return True if token is a user token authenticated as `username`."""
    try:
        data = graphql_request(token, "query { viewer { login } }", max_retries=1)
        viewer = data.get("viewer") or {}
        viewer_login = viewer.get("login", "")
        return isinstance(viewer_login, str) and viewer_login.lower() == username.lower()
    except GitHubAPIError:
        # Installation tokens such as GitHub Actions' GITHUB_TOKEN may not support `viewer`.
        return False


def fetch_user_profile_span(
    token: str,
    username: str,
    *,
    use_viewer: bool,
) -> tuple[str, dt.datetime, list[int]]:
    """Fetch canonical login, account creation timestamp, and contributionYears."""
    if use_viewer:
        query = """
        query {
          viewer {
            login
            createdAt
            contributionsCollection {
              contributionYears
            }
          }
        }
        """
        data = graphql_request(token, query)
        account = data.get("viewer")
    else:
        query = """
        query($login: String!) {
          user(login: $login) {
            login
            createdAt
            contributionsCollection {
              contributionYears
            }
          }
        }
        """
        data = graphql_request(token, query, {"login": username})
        account = data.get("user")

    if not account:
        raise GitHubAPIError(f"GitHub user '{username}' not found or inaccessible.")

    login = str(account["login"])
    created_at = parse_iso_utc(str(account["createdAt"]))
    years_raw = (account.get("contributionsCollection") or {}).get("contributionYears") or []
    years = sorted({int(y) for y in years_raw})
    return login, created_at, years


def build_monthly_batch_query(
    batch: list[tuple[int, int, str, str]],
    *,
    use_viewer: bool,
) -> str:
    """Build a GraphQL query with one aliased contributionsCollection per month."""
    fields = []
    for idx, (_year, _month, from_iso, to_iso) in enumerate(batch):
        fields.append(
            f'    m{idx}: contributionsCollection(from: "{from_iso}", to: "{to_iso}") {{\n'
            f"      totalCommitContributions\n"
            f"      restrictedContributionsCount\n"
            f"    }}"
        )
    joined = "\n".join(fields)
    if use_viewer:
        return f"query {{\n  viewer {{\n{joined}\n  }}\n}}"
    return f"query($login: String!) {{\n  user(login: $login) {{\n{joined}\n  }}\n}}"


def fetch_monthly_batch(
    token: str,
    username: str,
    batch: list[tuple[int, int, str, str]],
    *,
    use_viewer: bool,
    include_restricted: bool,
) -> list[MonthCount]:
    """Fetch commit counts for a batch of months, splitting into smaller batches on timeout."""
    query = build_monthly_batch_query(batch, use_viewer=use_viewer)
    variables = None if use_viewer else {"login": username}
    try:
        data = graphql_request(token, query, variables)
    except GitHubAPIError as exc:
        if not exc.splittable or len(batch) <= 1:
            raise
        mid = len(batch) // 2
        left = fetch_monthly_batch(
            token,
            username,
            batch[:mid],
            use_viewer=use_viewer,
            include_restricted=include_restricted,
        )
        right = fetch_monthly_batch(
            token,
            username,
            batch[mid:],
            use_viewer=use_viewer,
            include_restricted=include_restricted,
        )
        return left + right

    root = data.get("viewer") if use_viewer else data.get("user")
    if not root:
        raise GitHubAPIError(f"Empty GraphQL account response for '{username}'.")

    results: list[MonthCount] = []
    for idx, (year, month, _from_iso, _to_iso) in enumerate(batch):
        item = root.get(f"m{idx}") or {}
        commit_count = int(item.get("totalCommitContributions") or 0)
        restricted_count = int(item.get("restrictedContributionsCount") or 0)
        total = commit_count + (restricted_count if include_restricted else 0)
        results.append(
            MonthCount(
                year=year,
                month=month,
                commits=total,
                commit_contributions=commit_count,
                restricted_contributions=restricted_count,
            )
        )
    return results


def trim_leading_pre_creation_zeros(
    months: list[MonthCount],
    created_at: dt.datetime,
) -> list[MonthCount]:
    """Drop leading zero months that predate account creation (keep from createdAt onward)."""
    created_ym = (created_at.year, created_at.month)
    first_keep = 0
    for idx, item in enumerate(months):
        if item.commits > 0 or (item.year, item.month) >= created_ym:
            first_keep = idx
            break
    return months[first_keep:]


def fetch_all_time_monthly_commits(
    token: str,
    username: str,
    *,
    now: dt.datetime | None = None,
    batch_size: int = 6,
    include_restricted: bool = True,
) -> tuple[str, list[MonthCount]]:
    """Fetch monthly commit counts from earliest history (or account creation) to now."""
    now_utc = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    use_viewer = detect_use_viewer(token, username)
    canonical_login, created_at, contrib_years = fetch_user_profile_span(
        token, username, use_viewer=use_viewer
    )

    if contrib_years and min(contrib_years) < created_at.year:
        start_year, start_month = min(contrib_years), 1
    else:
        start_year, start_month = created_at.year, created_at.month

    windows = build_month_windows(start_year, start_month, now_utc)
    months: list[MonthCount] = []
    for offset in range(0, len(windows), max(1, batch_size)):
        chunk = windows[offset : offset + max(1, batch_size)]
        months.extend(
            fetch_monthly_batch(
                token,
                canonical_login,
                chunk,
                use_viewer=use_viewer,
                include_restricted=include_restricted,
            )
        )

    months = trim_leading_pre_creation_zeros(months, created_at)
    return canonical_login, months


def compute_summary(months: list[MonthCount]) -> dict[str, Any]:
    """Compute summary metrics for the header strip."""
    if not months:
        return {
            "total": 0,
            "last_12m": 0,
            "avg_per_month": 0.0,
            "peak_index": 0,
            "peak_count": 0,
            "peak_month": None,
            "start_label": "",
            "end_label": "",
            "total_commit_contributions": 0,
            "total_restricted_contributions": 0,
        }

    total = sum(m.commits for m in months)
    last_12m = sum(m.commits for m in months[-12:])
    avg_per_month = total / len(months)
    # On ties, highlight the most recent peak month.
    peak_index = 0
    for idx, item in enumerate(months):
        if item.commits >= months[peak_index].commits:
            peak_index = idx
    peak = months[peak_index]

    return {
        "total": total,
        "last_12m": last_12m,
        "avg_per_month": avg_per_month,
        "peak_index": peak_index,
        "peak_count": peak.commits,
        "peak_month": peak,
        "start_label": months[0].medium_label,
        "end_label": months[-1].medium_label,
        "total_commit_contributions": sum(m.commit_contributions for m in months),
        "total_restricted_contributions": sum(m.restricted_contributions for m in months),
    }


def compute_y_ticks(max_value: int) -> list[int]:
    """Choose 4-6 clean human-readable integer ticks starting at 0 up to >= max_value."""
    if max_value <= 0:
        return [0, 1, 2, 3, 4]
    if max_value <= 4:
        return list(range(0, max_value + 1))

    best_ticks: list[int] | None = None
    best_score: tuple[float, int] | None = None

    for intervals in (4, 5, 3):
        raw_step = max_value / intervals
        magnitude = 10 ** math.floor(math.log10(raw_step))
        for factor in (1.0, 2.0, 2.5, 5.0, 10.0):
            step = factor * magnitude
            if step < raw_step - 1e-9:
                continue
            step_int = int(round(step))
            if abs(step - step_int) > 1e-9 or step_int <= 0:
                continue
            top = step_int * intervals
            if top < max_value:
                continue
            headroom = (top - max_value) / top
            # Prefer tight headroom (0.04..0.28) and 4 intervals.
            penalty = abs(headroom - 0.14) + (0.03 if intervals != 4 else 0.0)
            score = (penalty, intervals)
            if best_score is None or score < best_score:
                best_score = score
                best_ticks = [step_int * i for i in range(intervals + 1)]

    if best_ticks is None:
        step = math.ceil(max_value / 4)
        best_ticks = [step * i for i in range(5)]
    return best_ticks


def format_y_tick(value: int) -> str:
    if value >= 10_000:
        compact = value / 1000.0
        if abs(compact - round(compact)) < 1e-9:
            return f"{int(round(compact))}k"
        return f"{compact:.1f}k"
    return f"{value:,}"


def format_avg(avg: float) -> str:
    if avg >= 100 or abs(avg - round(avg)) < 0.05:
        return f"{round(avg):,}"
    return f"{avg:.1f}"


def monotone_cubic_path(
    points: list[tuple[float, float]],
    y_min: float,
    y_max: float,
) -> str:
    """Build a Fritsch-Carlson monotone cubic Hermite SVG path that never overshoots."""
    n = len(points)
    if n == 0:
        return ""
    if n == 1:
        x, y = points[0]
        return f"M {x:.2f},{y:.2f}"
    if n == 2:
        (x0, y0), (x1, y1) = points
        return f"M {x0:.2f},{y0:.2f} L {x1:.2f},{y1:.2f}"

    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    dxs = [xs[i + 1] - xs[i] for i in range(n - 1)]
    slopes = [(ys[i + 1] - ys[i]) / dxs[i] if dxs[i] != 0 else 0.0 for i in range(n - 1)]

    tangents = [0.0] * n
    tangents[0] = slopes[0]
    tangents[-1] = slopes[-1]
    for i in range(1, n - 1):
        if slopes[i - 1] * slopes[i] <= 0.0:
            tangents[i] = 0.0
        else:
            w1 = 2.0 * dxs[i] + dxs[i - 1]
            w2 = dxs[i] + 2.0 * dxs[i - 1]
            tangents[i] = (w1 + w2) / (w1 / slopes[i - 1] + w2 / slopes[i])

    for i in range(n - 1):
        if abs(slopes[i]) < 1e-12:
            tangents[i] = 0.0
            tangents[i + 1] = 0.0
        else:
            alpha = tangents[i] / slopes[i]
            beta = tangents[i + 1] / slopes[i]
            sq = alpha * alpha + beta * beta
            if sq > 9.0:
                tau = 3.0 / math.sqrt(sq)
                tangents[i] = tau * alpha * slopes[i]
                tangents[i + 1] = tau * beta * slopes[i]

    def clamp_y(val: float) -> float:
        return max(y_min, min(y_max, val))

    cmds = [f"M {xs[0]:.2f},{ys[0]:.2f}"]
    for i in range(n - 1):
        dx = dxs[i]
        cp1x = xs[i] + dx / 3.0
        cp1y = clamp_y(ys[i] + tangents[i] * dx / 3.0)
        cp2x = xs[i + 1] - dx / 3.0
        cp2y = clamp_y(ys[i + 1] - tangents[i + 1] * dx / 3.0)
        cmds.append(
            f"C {cp1x:.2f},{cp1y:.2f} {cp2x:.2f},{cp2y:.2f} {xs[i + 1]:.2f},{ys[i + 1]:.2f}"
        )
    return " ".join(cmds)


def choose_x_labels(
    months: list[MonthCount],
    xs: list[float],
    plot_left: float,
    plot_right: float,
) -> list[tuple[float, str, bool]]:
    """Select non-overlapping (x, label, is_year_anchor) ticks for the x-axis."""
    n = len(months)
    if n == 0:
        return []
    if n == 1:
        return [(xs[0], months[0].medium_label, True)]

    min_gap = 56.0
    selected: list[tuple[float, str, bool]] = []

    if n <= 14:
        # Short span: show evenly spaced month labels.
        plot_w = plot_right - plot_left
        max_labels = max(2, int(plot_w // 64))
        step = max(1, math.ceil((n - 1) / max(1, max_labels - 1)))
        indices = list(range(0, n, step))
        if indices[-1] != n - 1:
            if xs[n - 1] - xs[indices[-1]] >= min_gap:
                indices.append(n - 1)
            else:
                indices[-1] = n - 1
        for idx in indices:
            m = months[idx]
            is_jan = m.month == 1
            label = str(m.year) if (is_jan and n > 6) else m.short_label
            selected.append((xs[idx], label, is_jan))
        return selected

    if n <= 36:
        # Medium span (1.5-3 years): anchor every Jan (YYYY) and Jul ('Jul') when spaced cleanly.
        candidates: list[tuple[int, str, bool]] = []
        for idx, m in enumerate(months):
            if m.month == 1:
                candidates.append((idx, str(m.year), True))
            elif m.month == 7:
                candidates.append((idx, "Jul", False))
        for idx, label, is_year in candidates:
            if not selected or xs[idx] - selected[-1][0] >= min_gap:
                selected.append((xs[idx], label, is_year))
        # Optionally add start/end edge labels when plenty of space remains.
        if selected:
            if selected[0][0] - xs[0] >= 62.0:
                selected.insert(0, (xs[0], months[0].short_label, False))
            if xs[-1] - selected[-1][0] >= 62.0:
                selected.append((xs[-1], months[-1].short_label, False))
        else:
            selected = [
                (xs[0], months[0].short_label, False),
                (xs[-1], months[-1].short_label, False),
            ]
        return selected

    # Long span (> 3 years): anchor Januarys, stepping years if span is very wide.
    jan_indices = [idx for idx, m in enumerate(months) if m.month == 1]
    if jan_indices:
        year_step = 1
        if len(jan_indices) > 1:
            avg_year_px = (xs[jan_indices[-1]] - xs[jan_indices[0]]) / (len(jan_indices) - 1)
            if avg_year_px > 0 and avg_year_px < min_gap:
                year_step = math.ceil(min_gap / avg_year_px)
        for pos, idx in enumerate(jan_indices):
            if pos % year_step == 0:
                selected.append((xs[idx], str(months[idx].year), True))

    if selected:
        if selected[0][0] - xs[0] >= 64.0:
            selected.insert(0, (xs[0], months[0].short_label, False))
        if xs[-1] - selected[-1][0] >= 64.0:
            selected.append((xs[-1], months[-1].short_label, False))
    else:
        selected = [
            (xs[0], months[0].short_label, False),
            (xs[-1], months[-1].short_label, False),
        ]
    return selected


def render_svg(
    username: str,
    months: list[MonthCount],
    theme: Theme,
    *,
    width: int = 860,
    height: int = 320,
) -> str:
    """Render a clean, GitHub-native SVG commits-over-time chart."""
    summary = compute_summary(months)
    n = len(months)

    plot_left = 64.0
    plot_right = width - 28.0
    plot_top = 112.0
    plot_bottom = 264.0
    plot_w = plot_right - plot_left
    plot_h = plot_bottom - plot_top

    y_ticks = compute_y_ticks(summary["peak_count"])
    y_max = float(y_ticks[-1])

    def y_for(val: float) -> float:
        return plot_bottom - (val / y_max) * plot_h

    if n == 0:
        xs: list[float] = []
        points: list[tuple[float, float]] = []
    elif n == 1:
        xs = [plot_left + plot_w / 2.0]
        points = [(xs[0], y_for(months[0].commits))]
    else:
        xs = [plot_left + (plot_w * i) / (n - 1) for i in range(n)]
        points = [(xs[i], y_for(months[i].commits)) for i in range(n)]

    # Header strings
    if n == 0:
        subtitle = "No commit history found"
    elif n == 1:
        subtitle = f"{escape(summary['start_label'])} · Public &amp; private"
    else:
        subtitle = (
            f"{escape(summary['start_label'])} – {escape(summary['end_label'])} · "
            f"Public &amp; private · Avg {escape(format_avg(summary['avg_per_month']))}/mo"
        )

    peak_month: MonthCount | None = summary["peak_month"]
    peak_label = (
        f"PEAK · {peak_month.short_label.upper()}"
        if peak_month and summary["peak_count"] > 0
        else "PEAK MONTH"
    )
    total_str = f"{summary['total']:,}"
    last_12m_str = f"{summary['last_12m']:,}"
    peak_str = f"{summary['peak_count']:,}"

    grad_id = f"area-grad-{theme.name}"
    clip_id = f"plot-clip-{theme.name}"
    font_family = (
        '-apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans", '
        "Helvetica, Arial, sans-serif"
    )

    svg_parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="Commits over time for {escape(username)}: {total_str} total commits">',
        "  <defs>",
        f'    <linearGradient id="{grad_id}" x1="0" y1="0" x2="0" y2="1">',
        f'      <stop offset="0%" stop-color="{theme.area_top}" stop-opacity="{theme.area_top_opacity}" />',
        f'      <stop offset="100%" stop-color="{theme.area_bottom}" stop-opacity="{theme.area_bottom_opacity}" />',
        "    </linearGradient>",
        f'    <clipPath id="{clip_id}">',
        f'      <rect x="{plot_left - 2:.1f}" y="{plot_top - 4:.1f}" '
        f'width="{plot_w + 4:.1f}" height="{plot_h + 6:.1f}" />',
        "    </clipPath>",
        "  </defs>",
        "  <style>",
        f"    .font {{ font-family: {font_family}; }}",
        f"    .title {{ font-size: 16px; font-weight: 600; fill: {theme.title}; }}",
        f"    .subtitle {{ font-size: 11.5px; font-weight: 400; fill: {theme.muted}; }}",
        f"    .kpi-label {{ font-size: 9.5px; font-weight: 600; letter-spacing: 0.05em; fill: {theme.muted}; }}",
        f"    .kpi-value {{ font-size: 17.5px; font-weight: 600; fill: {theme.text}; }}",
        f"    .axis {{ font-size: 10.5px; font-weight: 400; fill: {theme.muted}; }}",
        f"    .axis-year {{ font-size: 10.5px; font-weight: 600; fill: {theme.muted}; }}",
        f"    .pill-text {{ font-size: 10px; font-weight: 600; fill: {theme.pill_text}; }}",
        f"    .footer {{ font-size: 10.5px; font-weight: 400; fill: {theme.muted}; }}",
        "  </style>",
        "",
        "  <!-- Card background -->",
        f'  <rect x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="12" '
        f'fill="{theme.bg}" stroke="{theme.border}" stroke-width="1" />',
        "",
        "  <!-- Header -->",
        f'  <text x="28" y="40" class="font title">Commits Over Time</text>',
        f'  <text x="28" y="59" class="font subtitle">{subtitle}</text>',
        "",
        "  <!-- KPI Summary Strip -->",
        f'  <text x="572" y="36" text-anchor="end" class="font kpi-label">TOTAL COMMITS</text>',
        f'  <text x="572" y="58" text-anchor="end" class="font kpi-value">{total_str}</text>',
        f'  <line x1="590" y1="27" x2="590" y2="62" stroke="{theme.divider}" stroke-width="1" />',
        f'  <text x="706" y="36" text-anchor="end" class="font kpi-label">LAST 12 MONTHS</text>',
        f'  <text x="706" y="58" text-anchor="end" class="font kpi-value">{last_12m_str}</text>',
        f'  <line x1="724" y1="27" x2="724" y2="62" stroke="{theme.divider}" stroke-width="1" />',
        f'  <text x="832" y="36" text-anchor="end" class="font kpi-label">{escape(peak_label)}</text>',
        f'  <text x="832" y="58" text-anchor="end" class="font kpi-value">{peak_str}</text>',
        "",
        f'  <line x1="28" y1="76" x2="{width - 28}" y2="76" stroke="{theme.divider}" stroke-width="1" />',
        "",
        "  <!-- Vertical year guides -->",
    ]

    for idx, item in enumerate(months):
        if item.month == 1 and 0 < idx < n - 1:
            x = xs[idx]
            svg_parts.append(
                f'  <line x1="{x:.2f}" y1="{plot_top:.1f}" x2="{x:.2f}" y2="{plot_bottom:.1f}" '
                f'stroke="{theme.year_grid}" stroke-width="1" />'
            )

    svg_parts.append("")
    svg_parts.append("  <!-- Horizontal gridlines and Y-axis labels -->")
    for tick in y_ticks:
        y = y_for(float(tick))
        if tick == 0:
            svg_parts.append(
                f'  <line x1="{plot_left:.1f}" y1="{y:.2f}" x2="{plot_right:.1f}" y2="{y:.2f}" '
                f'stroke="{theme.baseline}" stroke-width="1" />'
            )
        else:
            svg_parts.append(
                f'  <line x1="{plot_left:.1f}" y1="{y:.2f}" x2="{plot_right:.1f}" y2="{y:.2f}" '
                f'stroke="{theme.grid}" stroke-width="1" stroke-dasharray="3,4" />'
            )
        svg_parts.append(
            f'  <text x="{plot_left - 10:.1f}" y="{y + 3.5:.2f}" text-anchor="end" '
            f'class="font axis">{escape(format_y_tick(tick))}</text>'
        )

    svg_parts.append("")
    svg_parts.append("  <!-- Data series -->")
    if n >= 2:
        line_path = monotone_cubic_path(points, plot_top, plot_bottom)
        area_path = (
            f"{line_path} L {points[-1][0]:.2f},{plot_bottom:.2f} "
            f"L {points[0][0]:.2f},{plot_bottom:.2f} Z"
        )
        svg_parts.append(f'  <g clip-path="url(#{clip_id})">')
        svg_parts.append(f'    <path d="{area_path}" fill="url(#{grad_id})" />')
        svg_parts.append(
            f'    <path d="{line_path}" fill="none" stroke="{theme.line}" '
            f'stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" />'
        )
        svg_parts.append("  </g>")

        if n <= 18:
            for idx, (px, py) in enumerate(points):
                if idx == summary["peak_index"] and summary["peak_count"] > 0:
                    continue
                svg_parts.append(
                    f'  <circle cx="{px:.2f}" cy="{py:.2f}" r="2.6" '
                    f'fill="{theme.dot_fill}" stroke="{theme.dot_ring}" stroke-width="1.2" />'
                )
        else:
            # Anchor the latest month point if distinct from peak.
            if summary["peak_index"] != n - 1 or summary["peak_count"] == 0:
                lx, ly = points[-1]
                svg_parts.append(
                    f'  <circle cx="{lx:.2f}" cy="{ly:.2f}" r="3.2" '
                    f'fill="{theme.dot_fill}" stroke="{theme.dot_ring}" stroke-width="1.6" />'
                )
    elif n == 1:
        px, py = points[0]
        bar_w = 48.0
        bar_h = max(2.0, plot_bottom - py)
        svg_parts.append(
            f'  <rect x="{px - bar_w / 2:.2f}" y="{py:.2f}" width="{bar_w:.1f}" '
            f'height="{bar_h:.2f}" rx="4" fill="url(#{grad_id})" '
            f'stroke="{theme.line}" stroke-width="1.8" />'
        )

    # Peak highlight dot & non-clipping callout pill
    if n >= 1 and summary["peak_count"] > 0 and peak_month is not None:
        pk_idx = summary["peak_index"]
        pk_x, pk_y = points[pk_idx]
        callout_text = f"{summary['peak_count']:,} · {peak_month.short_label}"
        pill_w = max(72.0, len(callout_text) * 6.2 + 16.0)
        pill_h = 20.0
        pill_cx = max(plot_left + pill_w / 2.0 + 2.0, min(plot_right - pill_w / 2.0 - 2.0, pk_x))
        pill_y = max(82.0, pk_y - pill_h - 10.0)
        svg_parts.append("")
        svg_parts.append("  <!-- Peak highlight -->")
        svg_parts.append(
            f'  <circle cx="{pk_x:.2f}" cy="{pk_y:.2f}" r="6.5" '
            f'fill="{theme.line}" fill-opacity="0.18" />'
        )
        svg_parts.append(
            f'  <circle cx="{pk_x:.2f}" cy="{pk_y:.2f}" r="3.6" '
            f'fill="{theme.dot_fill}" stroke="{theme.dot_ring}" stroke-width="1.8" />'
        )
        svg_parts.append(
            f'  <rect x="{pill_cx - pill_w / 2:.2f}" y="{pill_y:.2f}" '
            f'width="{pill_w:.1f}" height="{pill_h:.1f}" rx="5" '
            f'fill="{theme.pill_bg}" stroke="{theme.pill_border}" stroke-width="1" />'
        )
        svg_parts.append(
            f'  <text x="{pill_cx:.2f}" y="{pill_y + 13.5:.2f}" text-anchor="middle" '
            f'class="font pill-text">{escape(callout_text)}</text>'
        )

    # X-axis labels
    svg_parts.append("")
    svg_parts.append("  <!-- X-axis labels -->")
    for lx, label, is_year in choose_x_labels(months, xs, plot_left, plot_right):
        anchor = "middle"
        if lx <= plot_left + 12.0:
            anchor = "start"
        elif lx >= plot_right - 12.0:
            anchor = "end"
        cls = "font axis-year" if is_year else "font axis"
        svg_parts.append(
            f'  <text x="{lx:.2f}" y="{plot_bottom + 18:.1f}" text-anchor="{anchor}" '
            f'class="{cls}">{escape(label)}</text>'
        )

    # Footer
    svg_parts.append("")
    svg_parts.append("  <!-- Footer -->")
    svg_parts.append(
        f'  <text x="28" y="{height - 14}" class="font footer">'
        "Monthly commit counts across public &amp; private repositories</text>"
    )
    svg_parts.append(
        f'  <text x="{width - 28}" y="{height - 14}" text-anchor="end" class="font footer">'
        f"@{escape(username)}</text>"
    )
    svg_parts.append("</svg>\n")
    return "\n".join(svg_parts)


def load_months_from_json(path: Path) -> tuple[str | None, list[MonthCount]]:
    """Load monthly commit data from a JSON file for local testing or custom pipelines."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    username: str | None = None
    items: list[dict[str, Any]]
    if isinstance(raw, dict):
        username = raw.get("username")
        items = raw.get("months", [])
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError("Input JSON must be an object with 'months' or a list of month objects.")

    months: list[MonthCount] = []
    for entry in items:
        if "ym" in entry:
            y_str, m_str = str(entry["ym"]).split("-", 1)
            year, month = int(y_str), int(m_str)
        else:
            year, month = int(entry["year"]), int(entry["month"])
        commits = int(entry["commits"])
        months.append(
            MonthCount(
                year=year,
                month=month,
                commits=commits,
                commit_contributions=int(entry.get("commit_contributions", commits)),
                restricted_contributions=int(entry.get("restricted_contributions", 0)),
            )
        )
    months.sort(key=lambda item: (item.year, item.month))
    return username, months


def write_charts(
    username: str,
    months: list[MonthCount],
    output_dir: Path,
    basename: str = "commits-over-time",
) -> tuple[Path, Path]:
    """Render and write both light and dark SVGs."""
    output_dir.mkdir(parents=True, exist_ok=True)
    light_path = output_dir / f"{basename}-light.svg"
    dark_path = output_dir / f"{basename}-dark.svg"
    light_path.write_text(render_svg(username, months, LIGHT_THEME), encoding="utf-8")
    dark_path.write_text(render_svg(username, months, DARK_THEME), encoding="utf-8")
    return light_path, dark_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate light and dark GitHub commits-over-time SVGs including private counts."
    )
    parser.add_argument(
        "--username",
        default=os.environ.get("GITHUB_USERNAME")
        or os.environ.get("GITHUB_REPOSITORY_OWNER")
        or "wsxrfv9090",
        help="GitHub username (defaults to GITHUB_USERNAME / GITHUB_REPOSITORY_OWNER / wsxrfv9090).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("assets"),
        help="Directory to write generated SVG files (default: assets).",
    )
    parser.add_argument(
        "--basename",
        default="commits-over-time",
        help="Base filename prefix for generated SVGs (default: commits-over-time).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=6,
        help="Number of monthly collections per GraphQL request (default: 6).",
    )
    parser.add_argument(
        "--exclude-restricted",
        action="store_true",
        help="Exclude restrictedContributionsCount (use only totalCommitContributions).",
    )
    parser.add_argument(
        "--use-gh-cli",
        action="store_true",
        help="Read the GitHub token from `gh auth token` for local runs.",
    )
    parser.add_argument(
        "--input-json",
        type=Path,
        default=None,
        help="Optional local JSON file with monthly counts (skips GitHub API call).",
    )
    return parser.parse_args(argv)


def resolve_gh_cli_token() -> str:
    """Obtain a token in memory from the local GitHub CLI (`gh auth token`)."""
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        raise GitHubAPIError(
            "Failed to obtain token from `gh auth token`. Run `gh auth login` first."
        ) from exc
    token = proc.stdout.strip()
    if not token:
        raise GitHubAPIError("`gh auth token` returned an empty token.")
    return token


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.input_json is not None:
        json_user, months = load_months_from_json(args.input_json)
        username = json_user or args.username
    else:
        if args.use_gh_cli:
            try:
                commits_token = resolve_gh_cli_token()
            except GitHubAPIError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
            fallback_token = ""
        else:
            commits_token = (os.environ.get("COMMITS_TOKEN") or "").strip()
            fallback_token = (
                os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
            ).strip()
        token = commits_token or fallback_token

        if not token:
            print(
                "Error: No GitHub token found. Set COMMITS_TOKEN (recommended PAT with repo + "
                "read:user scopes) or GH_TOKEN/GITHUB_TOKEN.",
                file=sys.stderr,
            )
            return 1

        if not commits_token and os.environ.get("GITHUB_ACTIONS") == "true":
            print(
                "::warning::COMMITS_TOKEN secret is not set; falling back to GITHUB_TOKEN. "
                "Add a repository secret named COMMITS_TOKEN (PAT with private repo read access) "
                "to ensure private commits are always counted accurately."
            )

        try:
            username, months = fetch_all_time_monthly_commits(
                token,
                args.username,
                batch_size=args.batch_size,
                include_restricted=not args.exclude_restricted,
            )
        except GitHubAPIError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    light_path, dark_path = write_charts(
        username,
        months,
        args.output_dir,
        basename=args.basename,
    )
    summary = compute_summary(months)
    if months:
        print(
            f"Generated charts for @{username}: {len(months)} months "
            f"({months[0].ym} to {months[-1].ym}), total={summary['total']:,} "
            f"(commit_contributions={summary['total_commit_contributions']:,}, "
            f"restricted_private={summary['total_restricted_contributions']:,})"
        )
    else:
        print(f"Generated charts for @{username}: 0 months")
    print(f"Wrote {light_path} and {dark_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
