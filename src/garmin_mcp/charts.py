"""Static PNG charts (matplotlib) that MCP returns as image content.

Design rules (validated palette, light + dark):
- one y-axis per panel; different units become small multiples, never a dual axis
- 2px lines, end-dot >= 8px with a surface ring, area wash ~10%, hairline solid grid
- text in text inks, never the series colour; label the latest value, not every point
- sum-type metrics (distance, time, count) are bars, rate/level metrics are lines
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import logging

import matplotlib

matplotlib.use("Agg")
logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)

import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from matplotlib.colors import BoundaryNorm, ListedColormap  # noqa: E402
from matplotlib.ticker import FuncFormatter, MaxNLocator  # noqa: E402

from .analytics import Metric, Period, _rolling_window, get_metric  # noqa: E402


@dataclass(frozen=True)
class Theme:
    surface: str
    ink: str
    ink2: str
    grid: str
    axis: str
    empty_cell: str
    series: tuple[str, str, str]
    ramp: tuple[str, ...]  # sequential, light -> dark (for the calendar)


LIGHT = Theme(
    surface="#ffffff",
    ink="#191919",
    ink2="#666666",
    grid="#e7e7e7",
    axis="#c2c2c2",
    empty_cell="#efefef",
    series=("#257de0", "#f47230", "#00b894"),
    ramp=("#b6d5f8", "#84b9f3", "#519ced", "#2370cd", "#0e3d7e"),
)
DARK = Theme(
    surface="#191919",
    ink="#efefef",
    ink2="#9c9c9c",
    grid="#303030",
    axis="#474747",
    empty_cell="#2a2a2a",
    series=("#338ced", "#e76624", "#00a888"),
    ramp=("#0f4a96", "#1757ac", "#2370cd", "#519ced", "#9dc8f7"),
)


def get_theme(name: str) -> Theme:
    return DARK if name == "dark" else LIGHT


def _fmt_value(v: float) -> str:
    a = abs(v)
    if a >= 10_000:
        return f"{v / 1000:.1f}K"
    if a >= 100:
        return f"{v:,.0f}"
    if a >= 10:
        return f"{v:.1f}"
    return f"{v:.2f}"


def _tick_fmt(v: float, _pos: int) -> str:
    if abs(v) >= 10_000:
        return f"{v / 1000:.0f}K"
    if float(v).is_integer():
        return f"{int(v):,}"
    return f"{v:g}"


def _style_axes(ax: plt.Axes, t: Theme) -> None:
    ax.set_facecolor(t.surface)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(t.axis)
    ax.spines["bottom"].set_linewidth(1)
    ax.grid(axis="y", color=t.grid, linewidth=1, linestyle="-")
    ax.set_axisbelow(True)
    ax.tick_params(colors=t.ink2, labelsize=9, length=0, pad=6)
    ax.yaxis.set_major_formatter(FuncFormatter(_tick_fmt))
    ax.yaxis.set_major_locator(MaxNLocator(nbins=5, steps=[1, 2, 2.5, 5, 10]))


def _date_axis(ax: plt.Axes, period: Period) -> None:
    if period == "year":
        ax.xaxis.set_major_locator(mdates.YearLocator())
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    else:
        loc = mdates.AutoDateLocator(minticks=4, maxticks=8)
        ax.xaxis.set_major_locator(loc)
        ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(loc))


_BAR_DAYS = {"day": 1, "week": 7, "month": 30, "quarter": 91, "year": 365}


def draw_metric(
    ax: plt.Axes,
    df: pd.DataFrame,
    m: Metric,
    period: Period,
    t: Theme,
    color: str,
    title: str,
    show_rolling: bool = True,
) -> None:
    _style_axes(ax, t)
    x = pd.to_datetime(df["period"])
    y = df["value"].astype(float)
    as_bars = m.agg in ("sum", "count")
    win = _rolling_window(period)

    if as_bars:
        width = _BAR_DAYS[period] * 0.7
        ax.bar(x, y.fillna(0), width=width, color=color, align="edge", linewidth=0)
        if show_rolling and y.notna().sum() > win:
            avg = float(y.dropna().tail(win).mean())
            ax.axhline(avg, color=t.ink2, linewidth=1.5, linestyle=(0, (6, 4)), zorder=3)
            ax.annotate(
                f"{win}-{period}\navg {_fmt_value(avg)}",
                xy=(1, avg),
                xycoords=("axes fraction", "data"),
                xytext=(6, 0),
                textcoords="offset points",
                ha="left",
                va="center",
                fontsize=8.5,
                color=t.ink2,
                annotation_clip=False,
            )
        ax.set_ylim(bottom=0)
        ax.set_xlim(x.iloc[0] - pd.Timedelta(days=_BAR_DAYS[period] * 0.3), x.iloc[-1] + pd.Timedelta(days=_BAR_DAYS[period]))
    else:
        valid = y.notna()
        many = valid.sum() > win * 2 and show_rolling
        if many:
            # Raw values as a quiet line, rolling mean as the main 2px line.
            ax.plot(x[valid], y[valid], color=color, linewidth=1, alpha=0.35, solid_joinstyle="round")
            main = y.rolling(win, min_periods=max(1, win // 2)).mean()
        else:
            main = y
        mv = main.notna()
        ax.plot(x[mv], main[mv], color=color, linewidth=2, solid_capstyle="round", solid_joinstyle="round")
        lo = float(np.nanmin(main[mv])) if mv.any() else 0
        ax.fill_between(x[mv], main[mv], lo, color=color, alpha=0.10, linewidth=0)
        if mv.any():
            lx, ly = x[mv].iloc[-1], float(main[mv].iloc[-1])
            ax.scatter([lx], [ly], s=64, color=color, edgecolors=t.surface, linewidths=2, zorder=4)
            ax.annotate(
                _fmt_value(ly),
                xy=(lx, ly),
                xytext=(7, 0),
                textcoords="offset points",
                va="center",
                fontsize=9,
                color=t.ink,
                fontweight="bold",
            )
        ax.margins(x=0.04)

    sub = f"{m.unit} · per {period}"
    if not as_bars and show_rolling and y.notna().sum() > win * 2:
        sub += f" · line = {win}-{period} rolling avg"
    ax.set_title(title, loc="left", fontsize=11, color=t.ink, fontweight="bold", pad=18)
    ax.text(0, 1.02, sub, transform=ax.transAxes, fontsize=8.5, color=t.ink2, va="bottom")
    _date_axis(ax, period)


# Set by the server for charts drawn from a synthetic demo database.
CAPTION: str | None = None


def _save(fig: plt.Figure, t: Theme, out_path: Path | None) -> bytes:
    if CAPTION:
        fig.text(0.01, -0.01, CAPTION, fontsize=8.5, color=t.ink2, ha="left", va="top", style="italic")
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=144, facecolor=t.surface, bbox_inches="tight", pad_inches=0.25)
    plt.close(fig)
    data = buf.getvalue()
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
    return data


def _new_fig(t: Theme, rows: int, cols: int = 1, w: float = 8.0, h_each: float = 2.6) -> tuple[plt.Figure, np.ndarray]:
    plt.rcParams["font.family"] = ["Helvetica Neue", "Helvetica", "Arial", "DejaVu Sans"]
    fig, axes = plt.subplots(rows, cols, figsize=(w, h_each * rows + 0.4), squeeze=False)
    fig.patch.set_facecolor(t.surface)
    return fig, axes


def metrics_chart(
    panels: list[tuple[str, pd.DataFrame, str]],
    period: Period,
    theme: str = "light",
    out_path: Path | None = None,
    title: str | None = None,
) -> bytes:
    """Small multiples: one panel per (metric, series, panel title), shared time axis."""
    t = get_theme(theme)
    n = len(panels)
    cols = 1 if n <= 3 else 2
    rows = int(np.ceil(n / cols))
    fig, axes = _new_fig(t, rows, cols, w=8.0 if cols == 1 else 11.0)
    for i, (metric, df, ptitle) in enumerate(panels):
        ax = axes[i // cols][i % cols]
        draw_metric(ax, df, get_metric(metric), period, t, t.series[0], ptitle)
    for j in range(n, rows * cols):
        axes[j // cols][j % cols].set_visible(False)
    if title:
        fig.suptitle(title, x=0.01, ha="left", fontsize=13, color=t.ink, fontweight="bold")
    fig.tight_layout(h_pad=2.2, w_pad=2.5)
    return _save(fig, t, out_path)


def range_label(start: str, end: str) -> str:
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    if a.year == b.year:
        return f"{a:%-d %b} – {b:%-d %b %Y}"
    return f"{a:%-d %b %Y} – {b:%-d %b %Y}"


def comparison_chart(
    metric: str,
    a: pd.DataFrame,
    b: pd.DataFrame,
    label_a: str,
    label_b: str,
    theme: str = "light",
    out_path: Path | None = None,
) -> bytes:
    """Two periods overlaid on 'day N of the period', so different calendar ranges line up."""
    t = get_theme(theme)
    m = get_metric(metric)
    fig, axes = _new_fig(t, 1, h_each=3.2)
    ax = axes[0][0]
    _style_axes(ax, t)
    cumulative = m.agg in ("sum", "count")
    for df, label, color in ((a, label_a, t.series[0]), (b, label_b, t.series[1])):
        y = df["value"].astype(float)
        if cumulative:
            y = y.fillna(0).cumsum()  # running total reads better than spiky days
        x = np.arange(1, len(y) + 1)
        v = y.notna().to_numpy()
        ax.plot(x[v], y[v], color=color, linewidth=2, label=label, solid_capstyle="round", solid_joinstyle="round")
        if v.any():
            lx, ly = x[v][-1], float(y[v].iloc[-1])
            ax.scatter([lx], [ly], s=64, color=color, edgecolors=t.surface, linewidths=2, zorder=4)
            ax.annotate(_fmt_value(ly), xy=(lx, ly), xytext=(7, 0), textcoords="offset points",
                        va="center", fontsize=9, color=t.ink, fontweight="bold")
    if cumulative:
        ax.set_ylim(bottom=0)
    kind = "running total" if cumulative else "daily value"
    ax.set_title(f"{m.label}: two periods compared", loc="left", fontsize=11, color=t.ink, fontweight="bold", pad=18)
    ax.text(0, 1.02, f"{m.unit} · {kind} by day of period", transform=ax.transAxes, fontsize=8.5, color=t.ink2)
    ax.set_xlabel("day of period", color=t.ink2, fontsize=9)
    leg = ax.legend(frameon=False, fontsize=9, loc="upper left", handlelength=1.6)
    for txt in leg.get_texts():
        txt.set_color(t.ink2)
    ax.margins(x=0.06)
    fig.tight_layout()
    return _save(fig, t, out_path)


def calendar_heatmap(
    daily: pd.DataFrame,
    label: str,
    unit: str,
    end: date,
    days: int = 365,
    theme: str = "light",
    out_path: Path | None = None,
) -> bytes:
    """GitHub-style year grid: one cell per day, darker = more. `daily` has period/value columns."""
    t = get_theme(theme)
    start = end - timedelta(days=days - 1)
    start = start - timedelta(days=start.weekday())  # align to Monday
    idx = pd.date_range(start, end, freq="D")
    s = daily.set_index(pd.to_datetime(daily["period"]))["value"].reindex(idx)

    # Level 0 = no activity; levels 1..k = quantile bins of the active days.
    positive = s[s > 0].dropna()
    thresholds = np.unique(np.quantile(positive, [0.25, 0.5, 0.75, 0.95])) if len(positive) >= 5 else np.array([])
    k = len(thresholds) + 1
    ramp_idx = np.linspace(0, len(t.ramp) - 1, k).round().astype(int)
    cmap = ListedColormap([t.empty_cell, *[t.ramp[i] for i in ramp_idx]])
    norm = BoundaryNorm(np.arange(-0.5, k + 1.5), cmap.N)

    weeks = (len(idx) + 6) // 7
    grid = np.zeros((7, weeks))
    for i, (d, v) in enumerate(s.items()):
        if pd.notna(v) and v > 0:
            grid[d.weekday(), i // 7] = 1 + np.searchsorted(thresholds, v, side="right")

    plt.rcParams["font.family"] = ["Helvetica Neue", "Helvetica", "Arial", "DejaVu Sans"]
    fig, ax = plt.subplots(figsize=(max(6.0, weeks * 0.19), 2.3))
    fig.patch.set_facecolor(t.surface)
    ax.set_facecolor(t.surface)
    ax.pcolormesh(grid, cmap=cmap, norm=norm, edgecolors=t.surface, linewidth=2)
    ax.set_aspect("equal")
    ax.invert_yaxis()
    ax.set_yticks([0.5, 2.5, 4.5], ["Mon", "Wed", "Fri"])
    month_ticks, month_labels, seen = [], [], set()
    for w in range(weeks):
        d = idx[min(w * 7, len(idx) - 1)]
        key = (d.year, d.month)
        if key not in seen and d.day <= 7:
            seen.add(key)
            month_ticks.append(w + 0.5)
            month_labels.append(d.strftime("%b"))
    ax.set_xticks(month_ticks, month_labels)
    ax.tick_params(colors=t.ink2, labelsize=8, length=0)
    for sp in ax.spines.values():
        sp.set_visible(False)
    active = int((s > 0).sum())
    total = float(s.fillna(0).sum())
    ax.set_title(label, loc="left", fontsize=11, color=t.ink, fontweight="bold", pad=20)
    ax.text(
        0, 1.04,
        f"{active} active days · total {_fmt_value(total)} {unit} · darker = more",
        transform=ax.transAxes, fontsize=8.5, color=t.ink2,
    )
    fig.tight_layout()
    return _save(fig, t, out_path)


def breakdown_chart(
    rows: list[tuple[str, float]],
    title: str,
    unit: str,
    theme: str = "light",
    out_path: Path | None = None,
) -> bytes:
    """Horizontal bars, largest first, value at the bar tip."""
    t = get_theme(theme)
    rows = sorted(rows, key=lambda r: r[1], reverse=True)[:10]
    plt.rcParams["font.family"] = ["Helvetica Neue", "Helvetica", "Arial", "DejaVu Sans"]
    fig, ax = plt.subplots(figsize=(7.5, 0.42 * len(rows) + 1.0))
    fig.patch.set_facecolor(t.surface)
    ax.set_facecolor(t.surface)
    labels = [r[0].replace("_", " ") for r in rows]
    vals = [r[1] for r in rows]
    y = np.arange(len(rows))
    ax.barh(y, vals, height=0.55, color=t.series[0], linewidth=0)
    for yi, v in zip(y, vals, strict=True):
        ax.annotate(_fmt_value(v), xy=(v, yi), xytext=(5, 0), textcoords="offset points",
                    va="center", fontsize=9, color=t.ink)
    ax.set_yticks(y, labels)
    ax.invert_yaxis()
    ax.tick_params(colors=t.ink2, labelsize=9, length=0)
    ax.xaxis.set_visible(False)
    for sp in ("top", "right", "bottom"):
        ax.spines[sp].set_visible(False)
    ax.spines["left"].set_color(t.axis)
    ax.set_xlim(0, max(vals) * 1.15 if vals else 1)
    ax.set_title(title, loc="left", fontsize=11, color=t.ink, fontweight="bold", pad=22)
    ax.text(0, 1.04, unit, transform=ax.transAxes, fontsize=8.5, color=t.ink2)
    fig.tight_layout()
    return _save(fig, t, out_path)
