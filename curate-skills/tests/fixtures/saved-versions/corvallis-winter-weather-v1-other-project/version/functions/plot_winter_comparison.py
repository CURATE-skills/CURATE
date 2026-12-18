import json
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

STATION_ID = "USC00351862"
STATION_NAME = "Corvallis, OR"

WINTER_START = pd.Timestamp("2024-12-01")
WINTER_END = pd.Timestamp("2025-02-28")
BASELINE_START = "2014-12-01"
BASELINE_END = "2024-02-29"
BASELINE_WINTERS = "2014-15 to 2023-24"

# Panel order, top to bottom: precipitation, min temperature, max temperature
PANELS = [
    ("PRCP", "Precipitation", "Precipitation (mm)", "mm"),
    ("TMIN", "Minimum temperature", "Min temperature (°C)", "°C"),
    ("TMAX", "Maximum temperature", "Max temperature (°C)", "°C"),
]

REQUIRED_COLS = {"date", "variable", "units", "winter_2024_25", "ten_year_avg", "n_years"}
REQUIRED_KEYS = {
    "variable", "station_first_date", "station_last_date",
    "winter_days_expected", "winter_days_present", "winter_days_missing",
    "baseline_days_expected", "baseline_days_present", "baseline_days_missing",
    "covers_both",
}


def _fail(exc_type, msg):
    print(f"ERROR: {msg}", flush=True)
    raise exc_type(msg)


def _as_list(value, slot):
    paths = [value] if isinstance(value, str) else list(value or [])
    if not paths:
        _fail(FileNotFoundError, f"input {slot} holds no files")
    for p in paths:
        if not os.path.isfile(p) or os.path.getsize(p) == 0:
            _fail(FileNotFoundError, f"input {slot}: file {p} is missing or empty")
    return paths


def main(inputs: dict, outputs: dict, params: dict) -> None:
    csv_paths = _as_list(inputs.get("input1"), "input1")
    json_paths = _as_list(inputs.get("input2"), "input2")
    print(f"Reading {len(csv_paths)} comparison CSVs and {len(json_paths)} coverage JSONs",
          flush=True)

    # --- comparison tables, keyed by their own 'variable' column ---
    tables = {}
    for p in csv_paths:
        df = pd.read_csv(p, encoding="utf-8")
        missing_cols = REQUIRED_COLS - set(df.columns)
        if missing_cols:
            _fail(ValueError, f"{p} missing columns {sorted(missing_cols)}")
        if df.empty:
            _fail(ValueError, f"{p} has no rows")
        variables = df["variable"].dropna().unique().tolist()
        if len(variables) != 1:
            _fail(ValueError, f"{p} should hold exactly one variable, found {variables}")
        var = variables[0]
        if var in tables:
            _fail(ValueError, f"variable {var} appears in more than one comparison CSV")
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        df["winter_2024_25"] = pd.to_numeric(df["winter_2024_25"], errors="coerce")
        df["ten_year_avg"] = pd.to_numeric(df["ten_year_avg"], errors="coerce")
        df = df.dropna(subset=["date"])
        df = df[(df["date"] >= WINTER_START) & (df["date"] <= WINTER_END)].sort_values("date")
        tables[var] = df

    # --- coverage records ---
    coverage = {}
    for p in json_paths:
        with open(p, encoding="utf-8") as f:
            rec = json.load(f)
        missing_keys = REQUIRED_KEYS - set(rec)
        if missing_keys:
            _fail(ValueError, f"{p} missing keys {sorted(missing_keys)}")
        coverage[rec["variable"]] = rec

    for var, _, _, _ in PANELS:
        if var not in tables:
            _fail(ValueError, f"no comparison table for {var} in input1")
        if var not in coverage:
            _fail(ValueError, f"no coverage record for {var} in input2")

    first_dates = sorted({coverage[v]["station_first_date"] for v, _, _, _ in PANELS})
    last_dates = sorted({coverage[v]["station_last_date"] for v, _, _, _ in PANELS})
    data_span = f"{first_dates[0]}..{last_dates[-1]}"

    # --- observed counts before plotting; an empty range is an error ---
    stats = {}
    for var, _, _, units in PANELS:
        df = tables[var]
        w = df["winter_2024_25"].dropna()
        b = df["ten_year_avg"].dropna()
        if w.empty:
            _fail(ValueError, f"no {var} observations in {WINTER_START.date()}..{WINTER_END.date()}"
                              f" (winter 2024-25); the data covers {data_span}")
        if b.empty:
            _fail(ValueError, f"no {var} observations in {BASELINE_START}..{BASELINE_END}"
                              f" (10-year baseline); the data covers {data_span}")
        stats[var] = {
            "units": units,
            "n_days": len(df),
            "winter_mean": float(w.mean()),
            "winter_n": int(len(w)),
            "base_mean": float(b.mean()),
            "base_n": int(len(b)),
            "winter_total": float(w.sum()),
            "base_total": float(b.sum()),
        }

    covers_all = all(bool(coverage[v]["covers_both"]) for v, _, _, _ in PANELS)
    winter_range = f"{WINTER_START.date()} to {WINTER_END.date()}"
    baseline_range = (f"winters {BASELINE_WINTERS}, Dec 1 - Feb 28/29 "
                      f"({BASELINE_START} to {BASELINE_END})")

    # --- figure ---
    fig, axes = plt.subplots(len(PANELS), 1, figsize=(11, 10), sharex=True)
    handles = labels = None
    for ax, (var, title, ylabel, _) in zip(axes, PANELS):
        sub = tables[var]
        ax.plot(sub["date"], sub["winter_2024_25"], linestyle="-", color="tab:blue",
                label="Winter 2024-25")
        ax.plot(sub["date"], sub["ten_year_avg"], linestyle="--", color="tab:orange",
                label=f"10-year average (winters {BASELINE_WINTERS})")
        ax.set_title(title)
        ax.set_ylabel(ylabel)
        ax.grid(True, alpha=0.3)
        if handles is None:
            handles, labels = ax.get_legend_handles_labels()
    axes[-1].set_xlabel("Date")
    axes[-1].set_xlim(WINTER_START, WINTER_END)
    axes[-1].xaxis.set_major_locator(mdates.MonthLocator(bymonthday=(1, 15)))
    axes[-1].xaxis.set_major_formatter(mdates.DateFormatter("%b %d\n%Y"))
    fig.suptitle(f"{STATION_NAME} (GHCN {STATION_ID}): winter 2024-25 vs 10-year average")
    fig.tight_layout(rect=(0, 0, 1, 0.97))

    # One figure-level legend to the right of the axes, outside the plotting area.
    fig.legend(handles, labels, loc="center left", bbox_to_anchor=(1.0, 0.5), frameon=True)

    cover_txt = ("confirmed for PRCP, TMIN and TMAX" if covers_all
                 else "NOT confirmed for every variable (see summary)")
    caption = (
        f"Winter 2024-25: {winter_range} (90 days). "
        f"10-year average: {baseline_range}, per calendar day; Feb 29 excluded.\n"
        f"Station record {data_span}; coverage of both periods {cover_txt}. "
        "Days present (winter / baseline): "
        + "; ".join(f"{v} {coverage[v]['winter_days_present']}/{coverage[v]['winter_days_expected']}"
                    f" / {coverage[v]['baseline_days_present']}/"
                    f"{coverage[v]['baseline_days_expected']}" for v, _, _, _ in PANELS)
    )
    fig.text(0.5, -0.01, caption, ha="center", va="top", fontsize=9, wrap=False)

    fig.savefig(outputs["output1"], dpi=150, bbox_inches="tight")
    plt.close(fig)
    print(f"Wrote figure to {outputs['output1']}", flush=True)

    # --- summary text ---
    lines = [
        f"Station: {STATION_NAME}, GHCN-Daily {STATION_ID}",
        f"Winter 2024-25 date range: {winter_range} (both inclusive, 90 days)",
        f"10-year average date range: {baseline_range}, both inclusive; "
        "mean per calendar day (Dec 1 - Feb 28), Feb 29 excluded",
        f"Station record: first date {first_dates[0]}, last date {last_dates[-1]}",
        f"Station data covers both periods: {'yes' if covers_all else 'NO'}",
        "",
    ]
    for var, title, _, units in PANELS:
        c = coverage[var]
        s = stats[var]
        lines.append(f"{var} ({title}, {units}):")
        lines.append(f"  winter 2024-25: {c['winter_days_present']} of "
                     f"{c['winter_days_expected']} days present, "
                     f"{c['winter_days_missing']} missing")
        lines.append(f"  baseline: {c['baseline_days_present']} of "
                     f"{c['baseline_days_expected']} days present, "
                     f"{c['baseline_days_missing']} missing")
        lines.append(f"  coverage of both periods confirmed: "
                     f"{'yes' if c['covers_both'] else 'no'}")
        lines.append(f"  winter 2024-25 mean: {s['winter_mean']:.2f} {units} "
                     f"(over {s['winter_n']} of {s['n_days']} days observed)")
        lines.append(f"  10-year mean: {s['base_mean']:.2f} {units} "
                     f"(over {s['base_n']} of {s['n_days']} days with an average)")
        if var == "PRCP":
            lines.append(f"  season total winter 2024-25: {s['winter_total']:.1f} mm "
                         f"(sum of {s['winter_n']} observed days)")
            lines.append(f"  season total 10-year average: {s['base_total']:.1f} mm "
                         f"(sum of the {s['base_n']} daily 10-year averages)")
        lines.append("")
    with open(outputs["output2"], "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("\n".join(lines), flush=True)
    print(f"Wrote summary to {outputs['output2']}", flush=True)
