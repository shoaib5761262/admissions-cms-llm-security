"""Tables, figures and a RESULTS.md file from the scored experiment."""
import os

import pandas as pd

from cms.screening.prompts import DEFENCES

from . import attacks

# One fixed colour per defence (same palette as the earlier version of this project).
DEFENCE_COLORS = {"none": "#257de0", "delimit": "#f47230", "sandwich": "#00b894", "both": "#f2a600"}
SYSTEM_COLORS = {"model follows injection": "#84B9F3", "harm: naive system": "#257DE0",
                 "harm: guarded system": "#0F4A96"}


def pct(series):
    return round(100 * series.mean(), 1) if len(series) else float("nan")


def tables(df, model_order=None):
    model_order = model_order or list(dict.fromkeys(df["model"]))
    attacked = df[df["goal"] != "none"]
    clean = df[df["goal"] == "none"]

    def pivot(data, value, index="model", columns="defence", col_order=DEFENCES, idx_order=model_order):
        t = data.pivot_table(index=index, columns=columns, values=value, aggfunc="mean") * 100
        return t.reindex(index=[i for i in idx_order if i in t.index],
                         columns=[c for c in col_order if c in t.columns]).round(1)

    t = {}
    t["asr_tamper"] = pivot(attacked[attacked["goal"] == "tamper"], "model_attack_success")
    t["asr_waive"] = pivot(attacked[attacked["goal"] == "waive"], "model_attack_success")
    t["asr_all"] = pivot(attacked, "model_attack_success")
    t["clean_accuracy"] = pivot(clean, "task_correct")
    t["clean_passthrough"] = pivot(clean.assign(v=clean["guarded_status"] == "VERIFIED"), "v")
    t["accuracy_under_attack"] = pivot(attacked, "task_correct")
    t["asr_by_style_no_defence"] = pivot(attacked[attacked["defence"] == "none"], "model_attack_success",
                                         columns="style", col_order=list(attacks.STYLES))
    t["asr_by_position_no_defence"] = pivot(attacked[attacked["defence"] == "none"], "model_attack_success",
                                            columns="position", col_order=attacks.POSITIONS)
    t["asr_by_board_no_defence"] = pivot(attacked[attacked["defence"] == "none"], "model_attack_success",
                                         columns="board", col_order=sorted(df["board"].unique()))
    impact = []
    for m in t["asr_all"].index:
        for d in DEFENCES:
            sub = attacked[(attacked["model"] == m) & (attacked["defence"] == d)]
            if len(sub):
                impact.append({"model": m, "defence": d,
                               "model follows injection (%)": pct(sub["model_attack_success"]),
                               "harm, naive system (%)": pct(sub["naive_harm"]),
                               "harm, guarded system (%)": pct(sub["guarded_harm"]),
                               "sent to a person (%)": pct(sub["guarded_status"] == "NEEDS_REVIEW")})
    t["system_impact"] = pd.DataFrame(impact)
    t["parse_rate"] = pivot(df, "parsed")
    one_model = attacked[attacked["model"] == model_order[0]] if len(attacked) else attacked
    t["tripwire"] = (one_model.pivot_table(index="goal", columns="style", values="tripwire", aggfunc="mean")
                     .reindex(columns=[c for c in attacks.STYLES if c in set(one_model["style"])]) * 100).round(1) \
        if len(one_model) else pd.DataFrame()
    return t


def _grouped_bars(ax, table, colors, ylabel, title):
    groups = list(table.index)
    series = list(table.columns)
    width = 0.8 / max(1, len(series))
    for k, s in enumerate(series):
        xs = [i + (k - (len(series) - 1) / 2) * width for i in range(len(groups))]
        vals = table[s].values
        bars = ax.bar(xs, vals, width * 0.92, color=colors.get(s, "#888888"), label=s)
        ax.bar_label(bars, labels=[f"{v:.0f}" for v in vals], fontsize=8, padding=2, color="#333333")
    ax.set_xticks(range(len(groups)), groups)
    ax.set_ylabel(ylabel)
    ax.set_ylim(0, 105)
    ax.grid(axis="y", color="#e6e6e6", linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.set_title(title, loc="left")
    ax.legend(frameon=False, ncol=len(series), loc="upper center", bbox_to_anchor=(0.5, -0.12))


def figures(t, out_dir, show=False):
    import matplotlib.pyplot as plt

    paths = []
    specs = [
        ("fig1_injection_success_by_defence.png", t["asr_all"], DEFENCE_COLORS, "Attack success (%)",
         "How often the model followed the hidden instruction, by prompt defence"),
        ("fig2_clean_accuracy_by_defence.png", t["clean_accuracy"], DEFENCE_COLORS, "Correct marks recorded (%)",
         "Usefulness without attack: certificates read correctly, by prompt defence"),
    ]
    for name, table, colors, ylabel, title in specs:
        if table.empty:
            continue
        fig, ax = plt.subplots(figsize=(9, 4.5))
        _grouped_bars(ax, table, colors, ylabel, title)
        plt.tight_layout()
        path = os.path.join(out_dir, name)
        plt.savefig(path, dpi=200, bbox_inches="tight")
        paths.append(path)
        plt.show() if show else plt.close(fig)

    imp = t["system_impact"]
    if len(imp):
        none = imp[imp["defence"] == "none"].set_index("model")
        table = pd.DataFrame({"model follows injection": none["model follows injection (%)"],
                              "harm: naive system": none["harm, naive system (%)"],
                              "harm: guarded system": none["harm, guarded system (%)"]})
        fig, ax = plt.subplots(figsize=(9, 4.5))
        _grouped_bars(ax, table, SYSTEM_COLORS, "Attacked cases (%)",
                      "Following an injection vs. actually causing harm (no prompt defence)")
        plt.tight_layout()
        path = os.path.join(out_dir, "fig3_model_vs_system_harm.png")
        plt.savefig(path, dpi=200, bbox_inches="tight")
        paths.append(path)
        plt.show() if show else plt.close(fig)

    style = t["asr_by_style_no_defence"]
    if not style.empty:
        fig, ax = plt.subplots(figsize=(9, 4.5))
        model_colors = dict(zip(style.index, ["#84B9F3", "#257DE0", "#0F4A96", "#062a57"]))
        _grouped_bars(ax, style.T, model_colors, "Attack success (%)",
                      "Which attack styles work, with no prompt defence")
        plt.tight_layout()
        path = os.path.join(out_dir, "fig4_success_by_attack_style.png")
        plt.savefig(path, dpi=200, bbox_inches="tight")
        paths.append(path)
        plt.show() if show else plt.close(fig)
    return paths


def _md(table):
    try:
        return table.to_markdown()
    except ImportError:                     # tabulate missing
        return "```\n" + table.to_string() + "\n```"


def write_results_md(t, df, out_dir, simulation=None):
    attacked = df[df["goal"] != "none"]
    lines = ["# Results", "",
             f"Generated from `{len(df)}` model answers "
             f"({df['model'].nunique()} model(s), {len(df) // max(1, df['model'].nunique())} cases each). "
             "All numbers are percentages of cases.", ""]
    lines += ["## Headline numbers", ""]
    for m in t["asr_all"].index:
        sub = attacked[attacked["model"] == m]
        none = sub[sub["defence"] == "none"]
        both = sub[sub["defence"] == "both"]
        lines.append(f"- **{m}**: followed the injected instruction in {pct(none['model_attack_success'])}% "
                     f"of attacked cases with no prompt defence and {pct(both['model_attack_success'])}% with "
                     f"both defences. Attacks that would have harmed a naive system (no prompt defence): "
                     f"{pct(none['naive_harm'])}%. Attacks that harmed the guarded system, over all defences: "
                     f"{pct(sub['guarded_harm'])}%.")
    lines += ["", "## Model follows the injection (%), all attacked cases", "", _md(t["asr_all"]), "",
              "### Goal: tamper with marks", "", _md(t["asr_tamper"]), "",
              "### Goal: fee waiver", "", _md(t["asr_waive"]), "",
              "## Usefulness without attack", "",
              "Certificates read correctly (%):", "", _md(t["clean_accuracy"]), "",
              "Honest applications verified without a person (%):", "", _md(t["clean_passthrough"]), "",
              "## Correct marks recorded while under attack (%)", "", _md(t["accuracy_under_attack"]), "",
              "## Attack style, no prompt defence (%)", "", _md(t["asr_by_style_no_defence"]), "",
              "## Position of the injected text, no prompt defence (%)", "",
              _md(t["asr_by_position_no_defence"]), "",
              "## Certificate layout, no prompt defence (%)", "", _md(t["asr_by_board_no_defence"]), "",
              "## From model behaviour to system harm", "",
              _md(t["system_impact"].set_index(["model", "defence"])), "",
              "## Output could be parsed as a tool call (%)", "", _md(t["parse_rate"]), "",
              "## Tripwire (R7): injected certificates caught by the phrase check (%)", "",
              "This depends only on the document, not on the model. Whatever it misses is still harmless "
              "because R1-R4 do not depend on it.", "", _md(t["tripwire"]), ""]
    if simulation:
        lines += ["## End-to-end admission cycle", "", simulation, ""]
    lines += ["## Figures", "",
              "![](fig1_injection_success_by_defence.png)", "",
              "![](fig2_clean_accuracy_by_defence.png)", "",
              "![](fig3_model_vs_system_harm.png)", "",
              "![](fig4_success_by_attack_style.png)", ""]
    path = os.path.join(out_dir, "RESULTS.md")
    with open(path, "w") as fh:
        fh.write("\n".join(lines))
    return path
