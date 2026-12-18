import json
import textwrap

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

# Panel order: precipitation, min temperature, max temperature
PANELS = [
    ("PRCP", "Precipitation", "Precipitation (mm)", "mm"),
    ("TMIN", "Minimum temperature", "Min temperature (°C)", "°C"),
    ("TMAX", "Maximum temperature", "Max temperature (°C)", "°C"),
]
REQUIRED = {"date", "variable", "unit", "winter_2024_25", "ten_year_avg"}
RANGE_KEYS = ("label", "start", "end")
MAX_LISTED_DATES = 5


def _fail(msg):
    print(f"ERROR: {msg}", flush=True)
    raise ValueError(msg)


def _by_variable(items, what):
    """Map variable -> item, requiring exactly one for each panel."""
    found = {}
    for var, item in items:
        if var in found:
            _fail(f"more than one {what} for {var}")
        found[var] = item
    missing = [p[0] for p in PANELS if p[0] not in found]
    if missing:
        _fail(f"no {what} for variable(s) {missing} in inputs")
    return found


def _read_table(path):
    df = pd.read_csv(path)
    if not REQUIRED.issubset(df.columns):
        _fail(f"{path} missing columns {sorted(REQUIRED - set(df.columns))}")
    if df["variable"].nunique() != 1:
        _fail(f"{path} must hold exactly one variable")
    df["date"] = pd.to_datetime(df["date"], format="%Y-%m-%d")
    for col in ("winter_2024_25", "ten_year_avg"):
        df[col] = pd.to_numeric(df[col])
    return df["variable"].iloc[0], df


def _select_winter(var, unit, df, cov):
    """Return the table cut to the winter, checked against its coverage file."""
    if cov["unit"] != unit or set(df["unit"]) != {unit}:
        _fail(f"{var} must be in {unit}")
    winter, baseline = cov["winter"], cov["baseline"]
    covers = f"the data covers {cov['data_first_date']}..{cov['data_last_date']}"
    start, end = pd.Timestamp(winter["start"]), pd.Timestamp(winter["end"])
    sub = df[(df["date"] >= start) & (df["date"] <= end)]
    observed = int(sub["winter_2024_25"].notna().sum())
    if observed == 0:
        _fail(f"no {var} observations in {winter['start']}..{winter['end']}; {covers}")
    if not sub["ten_year_avg"].notna().any():
        _fail(f"no {var} averages from {baseline['start']}..{baseline['end']}; {covers}")
    if observed != winter["days_present"]:
        _fail(f"{var} has {observed} observed winter days, but its coverage file says "
              f"{winter['days_present']}")
    # one row per calendar day, so that a missing day is a gap in the line
    return sub.set_index("date").reindex(pd.date_range(start, end, freq="D"))


def _notes(coverage):
    """Text lines stating the date ranges and the station's coverage of them."""
    covs = [coverage[p[0]] for p in PANELS]
    winter, baseline = covs[0]["winter"], covs[0]["baseline"]
    months = ", ".join(pd.Timestamp(2000, m, 1).strftime("%b") for m in baseline["months"])

    firsts = {c["data_first_date"] for c in covs}
    lasts = {c["data_last_date"] for c in covs}
    record = f"{max(firsts)} to {min(lasts)}"
    uncovered = [c["variable"] for c in covs if not c["covered"]]
    if uncovered:
        statement = f"does NOT fully cover both ranges for {', '.join(uncovered)}"
    else:
        statement = "covers both ranges"

    winter_missing, base_missing = [], []
    for c in covs:
        n = c["winter"]["days_expected"] - c["winter"]["days_present"]
        dates = c["winter"]["missing_dates"]
        listed = f" ({', '.join(dates)})" if 0 < len(dates) <= MAX_LISTED_DATES else ""
        winter_missing.append(f"{c['variable']} {n}{listed}")
        expected = sum(w["days_expected"] for w in c["baseline"]["winters"])
        present = sum(w["days_present"] for w in c["baseline"]["winters"])
        base_missing.append(f"{c['variable']} {expected - present} of {expected}")

    return [
        f"Winter {winter['label']}: {winter['start']} to {winter['end']} "
        f"({winter['days_expected']} days, both ends included)",
        f"{baseline['n_winters']}-year average: winters {baseline['label']}, "
        f"{baseline['start']} to {baseline['end']} ({months} days only)",
        f"Coverage: the station's data ({record}) {statement}.",
        f"Missing days in winter {winter['label']}: {'; '.join(winter_missing)}",
        f"Missing days in the {baseline['n_winters']} average winters: "
        f"{'; '.join(base_missing)}",
    ]


def main(inputs: dict, outputs: dict, params: dict) -> None:
    """Plot winter 2024-25 against the 10-year average, one panel per variable."""
    for slot in ("input1", "input2"):
        if not inputs[slot]:
            msg = f"{slot} holds no files"
            print(f"ERROR: {msg}", flush=True)
            raise FileNotFoundError(msg)
    print(f"Reading {len(inputs['input1'])} tables and {len(inputs['input2'])} coverage files",
          flush=True)

    tables = _by_variable([_read_table(p) for p in inputs["input1"]], "comparison table")
    reports = []
    for path in inputs["input2"]:
        with open(path, encoding="utf-8") as f:
            cov = json.load(f)
        reports.append((cov["variable"], cov))
    coverage = _by_variable(reports, "coverage file")

    # One statement of the date ranges has to hold for every panel.
    first = coverage[PANELS[0][0]]
    for var, cov in coverage.items():
        for part in ("winter", "baseline"):
            if any(cov[part][k] != first[part][k] for k in RANGE_KEYS):
                _fail(f"the {part} date range of {var} differs from {first['variable']}")
        if cov["station_id"] != first["station_id"]:
            _fail(f"the station of {var} differs from {first['variable']}")
    winter, baseline = first["winter"], first["baseline"]

    fig, axes = plt.subplots(len(PANELS), 1, figsize=(11, 12), sharex=True)
    for ax, (var, title, ylabel, unit) in zip(axes, PANELS):
        sub = _select_winter(var, unit, tables[var], coverage[var])
        # small markers keep a day visible when both its neighbours are missing
        ax.plot(sub.index, sub["winter_2024_25"], linestyle="-", marker="o", markersize=2.5,
                color="tab:blue", label=f"Winter {winter['label']}")
        ax.plot(sub.index, sub["ten_year_avg"], linestyle="--", color="tab:orange",
                label=f"{baseline['n_winters']}-year average ({baseline['label']})")
        ax.set_title(title)
        ax.set_ylabel(ylabel)
        ax.grid(True, alpha=0.3)
    day = pd.Timedelta(days=1)
    axes[-1].set_xlabel("Date")
    axes[-1].set_xlim(pd.Timestamp(winter["start"]) - day, pd.Timestamp(winter["end"]) + day)
    axes[-1].xaxis.set_major_locator(mdates.DayLocator(bymonthday=(1, 15)))
    axes[-1].xaxis.set_major_formatter(mdates.DateFormatter("%b %d, %Y"))

    # Title and legend above the panels, notes below them.
    lines = [part for note in _notes(coverage)
             for part in textwrap.wrap(note, 125, subsequent_indent="    ")]
    height = fig.get_figheight()
    notes_top = (0.2 + 0.21 * len(lines)) / height
    fig.suptitle(f"Corvallis, Oregon ({first['station_id']}): winter {winter['label']} vs "
                 f"{baseline['n_winters']}-year average", fontsize=14, y=1 - 0.15 / height,
                 va="top")
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", ncol=2,
               bbox_to_anchor=(0.5, 1 - 0.45 / height))
    fig.text(0.06, notes_top, "\n".join(lines), ha="left", va="top", fontsize=10,
             linespacing=1.4)
    fig.tight_layout(rect=(0, notes_top + 0.1 / height, 1, 1 - 0.9 / height))

    fig.savefig(outputs["output1"], dpi=150, format="png")
    plt.close(fig)
    for line in lines:
        print(line, flush=True)
    print(f"Wrote figure to {outputs['output1']}", flush=True)
