"""Step 5: evaluate the trait-based fish rules and a decision tree against the taxonomic label.

Each rule is evaluated on three feature sets: all TraitBank records ("all"), only
records attached directly to the species ("direct", no traits inherited from ancestor
taxa, which often restate the taxonomy), and only records of openly licensed
resources ("published", reproducible from the deposited data alone). A rule predicts "fish" when all its conditions hold, "not
fish" when one known condition fails, and "unknown" when a needed trait is missing.

Each rule is scored on the animals where it is decidable ("decidable") and, as a
sensitivity check, only on animals where every trait it needs is known ("complete_cases").

Outputs (results/): rule_metrics.csv, feature_coverage.csv, misclassified.csv, decision_tree_metrics.csv,
decision_tree.txt, figures/rule_precision_recall.png.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.model_selection import StratifiedKFold, cross_val_predict
from sklearn.tree import DecisionTreeClassifier, export_text

from common import Paths, log, parse_args


def apply_rule(feats: pd.DataFrame, conditions: list[str]) -> pd.Series:
    """Three-valued AND: True / False / <NA>."""
    result = pd.Series(True, index=feats.index, dtype="boolean")
    for cond in conditions:
        neg = cond.startswith("not ")
        col = feats[cond[4:] if neg else cond].astype("boolean")
        result = result & (~col if neg else col)
    return result


def metrics(truth: pd.Series, pred: pd.Series) -> dict:
    known = pred.notna()
    t, p = truth[known].astype(bool), pred[known].astype(bool)
    tp, fp = int((t & p).sum()), int((~t & p).sum())
    fn, tn = int((t & ~p).sum()), int((~t & ~p).sum())
    prec = tp / (tp + fp) if tp + fp else np.nan
    rec = tp / (tp + fn) if tp + fn else np.nan
    f1 = 2 * prec * rec / (prec + rec) if prec + rec > 0 else np.nan
    # Strict variant: unknown counts as "not fish".
    ps = pred.fillna(False).astype(bool)
    tb = truth.astype(bool)
    rec_strict = (tb & ps).sum() / tb.sum() if tb.sum() else np.nan
    return {"n": int(len(pred)), "n_known": int(known.sum()), "coverage": known.mean(),
            "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": prec, "recall": rec, "f1": f1, "recall_unknown_as_not_fish": rec_strict}


def one_hot(traits: pd.DataFrame, pages: pd.Index, min_support: int) -> pd.DataFrame:
    t = traits.dropna(subset=["predicate_label", "value_label"])
    t = t[t["value_numeric"].isna()]  # categorical values only
    key = t["predicate_label"].str.cat(t["value_label"].astype(str), sep=" = ")
    pairs = pd.DataFrame({"page": t["eol_page_id"].astype(str), "key": key}).drop_duplicates()
    support = pairs["key"].value_counts()
    pairs = pairs[pairs["key"].isin(support[support >= min_support].index)]
    mat = pd.crosstab(pairs["page"], pairs["key"]).clip(upper=1)
    return mat.reindex(pages.astype(str), fill_value=0)


def main() -> None:
    cfg, _ = parse_args(__doc__.splitlines()[0])
    paths = Paths(cfg)
    fig_dir = paths.results / "figures"
    fig_dir.mkdir(exist_ok=True)

    table = pd.read_csv(paths.is_it_a_fish, dtype={"eol_page_id": str})
    table = table.set_index("eol_page_id")
    truth = table["is_fish"].astype(bool)
    groups = table["sampling_group"]
    feat_names = list(cfg["features"])

    def interim(path):
        return pd.read_csv(path, dtype={"eol_page_id": str}).set_index("eol_page_id") \
                 .reindex(table.index)[feat_names]

    variants = {
        "all": interim(paths.features_all),
        "direct": interim(paths.features_direct),
        "published": table[[f"feature_{f}" for f in feat_names]].set_axis(feat_names, axis=1),
    }
    variants = {k: v.apply(lambda c: c.map({True: True, False: False, "True": True,
                                            "False": False}).astype("boolean"))
                for k, v in variants.items()}

    group_sets = [("overall", table.index)] + [
        (g, table.index[groups == g]) for g in sorted(groups.unique())]
    rows, errors, coverage = [], [], []
    for variant, feats in variants.items():
        cov = feats.notna().mean().round(3).to_dict()
        log.info("feature coverage (%s): %s", variant, cov)
        for feat in feat_names:
            for grp, idx in group_sets:
                col = feats.loc[idx, feat]
                coverage.append({"variant": variant, "feature": feat, "group": grp,
                                 "n": len(col), "n_known": int(col.notna().sum()),
                                 "share_known": round(float(col.notna().mean()), 4),
                                 "n_true": int((col == True).sum())})  # noqa: E712
        for rule, conds in cfg["rules"].items():
            pred = apply_rule(feats, conds)
            # Complete cases: animals where every trait the rule needs is known, so that
            # missing data cannot decide the outcome (sensitivity check).
            needed = [c[4:] if c.startswith("not ") else c for c in conds]
            complete = feats[needed].notna().all(axis=1)
            for grp, idx in group_sets:
                for subset, sub_idx in (("decidable", idx), ("complete_cases", idx[complete[idx]])):
                    rows.append({"variant": variant, "rule": rule,
                                 "conditions": " AND ".join(conds), "group": grp,
                                 "subset": subset, **metrics(truth[sub_idx], pred[sub_idx])})
            wrong = pred.notna() & (pred.fillna(False).astype(bool) != truth)
            for page in table.index[wrong]:
                r = table.loc[page]
                errors.append({
                    "variant": variant, "rule": rule,
                    "error": "false_fish" if bool(pred[page]) else "missed_fish",
                    "qid": r["qid"], "scientific_name": r["scientific_name"],
                    "enwiki_url": r["enwiki_url"], "sampling_group": r["sampling_group"],
                    "class": r["class"], "order": r["order"],
                    **{f: feats.loc[page, f] for f in feat_names},
                })

    rm = pd.DataFrame(rows)
    rm.round(4).to_csv(paths.results / "rule_metrics.csv", index=False)
    pd.DataFrame(coverage).to_csv(paths.results / "feature_coverage.csv", index=False)
    pd.DataFrame(errors).to_csv(paths.results / "misclassified.csv", index=False)
    log.info("rule metrics (overall):\n%s", rm[rm["group"] == "overall"][
        ["variant", "rule", "subset", "n_known", "coverage", "precision", "recall", "f1"]].round(3).to_string(index=False))

    # ---- decision tree baseline
    dt_cfg = cfg["decision_tree"]
    traits_all = pd.read_csv(paths.traits_all, dtype={"target_page_id": str}, low_memory=False) \
        .rename(columns={"target_page_id": "eol_page_id"})
    long_sources = {
        "all": traits_all,
        "direct": traits_all[~traits_all["inherited"].astype(bool)],
        "published": pd.read_csv(paths.traits_long, dtype={"eol_page_id": str}, low_memory=False),
    }
    tree_rows, tree_txt = [], []
    for variant, traits in long_sources.items():
        X = one_hot(traits, table.index, dt_cfg["min_value_support"])
        y = truth.values
        clf = DecisionTreeClassifier(max_depth=dt_cfg["max_depth"], random_state=cfg["seed"],
                                     class_weight="balanced")
        cv = StratifiedKFold(n_splits=dt_cfg["cv_folds"], shuffle=True, random_state=cfg["seed"])
        pred = pd.Series(cross_val_predict(clf, X, y, cv=cv), index=table.index).astype("boolean")
        tree_rows.append({"variant": variant, "n_features": X.shape[1],
                          "evaluation": f"{dt_cfg['cv_folds']}-fold stratified CV",
                          **metrics(truth, pred)})
        clf.fit(X, y)
        tree_txt.append(f"# Decision tree ({variant} records), max_depth={dt_cfg['max_depth']}, "
                        f"{X.shape[1]} one-hot trait values, fitted on all {len(y)} animals\n"
                        f"# class 1 = fish\n" + export_text(clf, feature_names=list(X.columns)))
    pd.DataFrame(tree_rows).round(4).to_csv(paths.results / "decision_tree_metrics.csv", index=False)
    (paths.results / "decision_tree.txt").write_text("\n\n".join(tree_txt), encoding="utf-8")
    log.info("decision tree:\n%s", pd.DataFrame(tree_rows)[
        ["variant", "n_features", "precision", "recall", "f1"]].round(3).to_string(index=False))

    plot(rm, fig_dir / "rule_precision_recall.png")


def plot(rm: pd.DataFrame, path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    d0 = rm[(rm["group"] == "overall") & (rm["subset"] == "decidable")]
    variants = list(dict.fromkeys(d0["variant"]))
    rules = list(dict.fromkeys(d0["rule"]))
    y = np.arange(len(rules))
    h = 0.36
    fig, axes = plt.subplots(1, len(variants), figsize=(4.2 * len(variants), 0.55 * len(rules) + 1.6),
                             sharey=True)
    for ax, variant in zip(np.atleast_1d(axes), variants):
        d = d0[d0["variant"] == variant].set_index("rule").reindex(rules)
        ax.barh(y - h / 2, d["precision"].fillna(0), h, label="Precision", color="#2a6f97")
        ax.barh(y + h / 2, d["recall"].fillna(0), h, label="Recall", color="#e09f3e")
        for yi, (p, r) in enumerate(zip(d["precision"], d["recall"])):
            ax.text((0 if pd.isna(p) else p) + 0.01, yi - h / 2, "n/a" if pd.isna(p) else f"{p:.2f}",
                    va="center", fontsize=7)
            ax.text((0 if pd.isna(r) else r) + 0.01, yi + h / 2, "n/a" if pd.isna(r) else f"{r:.2f}",
                    va="center", fontsize=7)
        ax.set_title(f"{variant} records", fontsize=9, loc="left")
        ax.set_xlim(0, 1.15)
        ax.spines[["top", "right"]].set_visible(False)
        ax.set_yticks(y, [f"{r}\n(coverage {c:.0%})" for r, c in
                          zip(rules, d["coverage"].fillna(0))], fontsize=7)
    first = np.atleast_1d(axes)[0]
    first.invert_yaxis()
    first.legend(frameon=False, loc="lower right", fontsize=7)
    fig.suptitle("How well do trait rules recover the taxonomic fish label?", fontsize=10, x=0.01,
                 ha="left")
    fig.supxlabel("Share among animals with all needed traits known", fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=200)
    plt.close(fig)


if __name__ == "__main__":
    main()
