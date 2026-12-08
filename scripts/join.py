"""Step 4: link the three sources, label fish, extract and license-filter traits.

1. Merge Wikidata candidates with their GBIF taxa and derive the taxonomic fish label.
2. Link each animal to an EOL page: the Wikidata EOL ID (P830) if it exists in the
   dump, otherwise a unique exact match of the GBIF canonical name.
3. Stream TraitBank out of the zip: direct records of the linked pages plus records
   inherited from ancestor pages (inferred.csv).
4. Keep animals with enough traits, draw the final sample per group.
5. Write the published outputs from records of openly licensed resources only.

Outputs (data/processed/): is_it_a_fish.csv, traits_long.csv, data_dictionary.csv,
fish_label_taxa.csv, provenance.json. Interim (not published, data/interim/):
traits_long_all.csv.gz, features_all.csv, features_direct.csv,
traitbank_resource_summary.csv.
"""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import PurePosixPath

import numpy as np
import pandas as pd
import yaml

from common import ROOT, Paths, log, open_member, parse_args, run_metadata, stable_rank

WD = "http://www.wikidata.org/entity/"
GBIF = "https://www.gbif.org/species/"
EOL = "https://eol.org/pages/"


# ------------------------------------------------------------------ zip helpers
def member(zf: zipfile.ZipFile, basename: str) -> str:
    for name in zf.namelist():
        if PurePosixPath(name).name == basename:
            return name
    raise SystemExit(f"{basename} not found in TraitBank zip; members: {zf.namelist()}")


def pick(columns, *candidates) -> str | None:
    lower = {c.lower(): c for c in columns}
    for cand in candidates:
        if cand in lower:
            return lower[cand]
    return None


def read_header(zf, name) -> list[str]:
    with open_member(zf, name) as fh:
        return pd.read_csv(fh, nrows=0).columns.tolist()


# ------------------------------------------------------------------ labelling
def fish_label(df: pd.DataFrame, cfg: dict) -> pd.Series:
    fl = cfg["fish_label"]
    return (
        (df["gbif_phylum"] == fl["phylum"])
        & ~df["gbif_class"].isin(fl["exclude_classes"])
        & ~df["gbif_order"].isin(fl["exclude_orders"])
    )


def load_animals(paths: Paths, cfg: dict) -> pd.DataFrame:
    cand = pd.read_csv(paths.wikidata_candidates, dtype=str)
    gbif = pd.read_csv(paths.gbif_taxa, dtype={"qid": str})
    df = cand.merge(gbif, on="qid", how="left")
    n0 = len(df)
    df = df[df["gbif_key"].notna() & (df["gbif_kingdom"] == "Animalia")]
    df = df[df["gbif_rank"] == "SPECIES"]
    df = df[df["gbif_extinct"].astype(str) != "True"]
    df["gbif_key"] = df["gbif_key"].astype(int)
    # Two Wikidata items can point to the same accepted GBIF taxon: keep one.
    df = df.sort_values("qid", key=lambda s: s.str[1:].astype(int)).drop_duplicates("gbif_key")
    df["is_fish"] = fish_label(df, cfg)
    log.info("GBIF: %d of %d candidates are accepted, extant animal species", len(df), n0)
    return df


# ------------------------------------------------------------------ EOL linking
def link_eol(df: pd.DataFrame, zf: zipfile.ZipFile) -> pd.DataFrame:
    name = member(zf, "pages.csv")
    cols = read_header(zf, name)
    id_col = pick(cols, "page_id", "id") or cols[0]
    name_col = pick(cols, "canonical", "canonical_name", "scientific_name", "name")
    rank_col = pick(cols, "rank")
    with open_member(zf, name) as fh:
        pages = pd.read_csv(fh, usecols=[c for c in (id_col, name_col, rank_col) if c], dtype=str)
    pages = pages.rename(columns={id_col: "page_id", name_col: "canonical"})
    known = set(pages["page_id"])

    def from_wikidata(ids) -> str | None:
        for pid in str(ids).split("|"):
            if pid in known:
                return pid
        return None

    df = df.copy()
    df["eol_page_id"] = df["eol_ids"].map(from_wikidata)
    df["eol_link_method"] = np.where(df["eol_page_id"].notna(), "wikidata_P830", None)

    by_name = pages.dropna(subset=["canonical"])
    if rank_col:
        by_name = by_name[by_name[rank_col].fillna("").str.lower().isin(["species", ""])]
    counts = by_name["canonical"].value_counts()
    unique = by_name[by_name["canonical"].map(counts) == 1].set_index("canonical")["page_id"]
    missing = df["eol_page_id"].isna()
    df.loc[missing, "eol_page_id"] = df.loc[missing, "gbif_canonicalName"].map(unique)
    df.loc[missing & df["eol_page_id"].notna(), "eol_link_method"] = "exact_name_match"
    log.info("EOL links: %s", df["eol_link_method"].value_counts(dropna=False).to_dict())
    return df[df["eol_page_id"].notna()]


# ------------------------------------------------------------------ term labels
def term_labels(zf: zipfile.ZipFile, paths: Paths) -> dict[str, str]:
    labels: dict[str, str] = {}
    if paths.traitbank_terms_yaml.exists():
        doc = yaml.safe_load(paths.traitbank_terms_yaml.read_text(encoding="utf-8"))
        terms = doc.get("terms", doc) if isinstance(doc, dict) else doc
        for t in terms or []:
            if isinstance(t, dict) and t.get("uri") and t.get("name"):
                labels[t["uri"]] = str(t["name"])
    try:
        name = member(zf, "terms.csv")
        with open_member(zf, name) as fh:
            terms = pd.read_csv(fh, dtype=str)
        uri, lab = pick(terms.columns, "uri"), pick(terms.columns, "name", "label")
        if uri and lab:
            labels.update(dict(zip(terms[uri], terms[lab].fillna(""))))
    except SystemExit:
        pass
    log.info("term labels available: %d", len(labels))
    return labels


def fallback_label(uri: str) -> str:
    tail = re.split(r"[/#]", str(uri).rstrip("/"))[-1]
    return re.sub(r"(?<!^)(?=[A-Z][a-z])", " ", tail).replace("_", " ").lower()


# ------------------------------------------------------------------ traits
TRAIT_COLS = {
    "eol_pk": ("eol_pk",),
    "page_id": ("page_id",),
    "resource_id": ("resource_id",),
    "predicate": ("predicate",),
    "value_uri": ("value_uri",),
    "object_page_id": ("object_page_id",),
    "literal": ("literal",),
    "measurement": ("normal_measurement", "measurement"),
    "units": ("normal_units", "units"),
    "units_uri": ("normal_units_uri", "units_uri"),
    "source": ("source",),
    "citation": ("citation",),
}


def extract_traits(zf, page_ids: set[str], chunk_rows: int) -> pd.DataFrame:
    # Inherited records: inferred.csv maps a page to a trait record of an ancestor.
    inf_name = member(zf, "inferred.csv")
    inf_cols = read_header(zf, inf_name)
    with open_member(zf, inf_name) as fh:
        inferred = pd.read_csv(fh, usecols=inf_cols[:2], dtype=str)
    inferred.columns = ["target_page_id", "eol_pk"]
    inferred = inferred[inferred["target_page_id"].isin(page_ids)]
    inherited_pks = set(inferred["eol_pk"])
    log.info("inherited links for our pages: %d", len(inferred))

    name = member(zf, "traits.csv")
    header = read_header(zf, name)
    colmap = {}
    for std, cands in TRAIT_COLS.items():
        found = pick(header, *cands)
        if found:
            colmap[found] = std
    for need in ("eol_pk", "page_id", "resource_id", "predicate"):
        if need not in colmap.values():
            raise SystemExit(f"traits.csv lacks a {need} column; header: {header}")

    parts, scanned = [], 0
    with open_member(zf, name) as fh:
        for chunk in pd.read_csv(fh, usecols=list(colmap), dtype=str, chunksize=chunk_rows):
            scanned += len(chunk)
            chunk = chunk.rename(columns=colmap)
            keep = chunk["page_id"].isin(page_ids) | chunk["eol_pk"].isin(inherited_pks)
            if keep.any():
                parts.append(chunk[keep])
            if scanned % (10 * chunk_rows) == 0:
                log.info("  scanned %d M trait records", scanned // 1_000_000)
    raw = pd.concat(parts, ignore_index=True)
    log.info("scanned %d trait records, kept %d", scanned, len(raw))

    direct = raw[raw["page_id"].isin(page_ids)].copy()
    direct["target_page_id"] = direct["page_id"]
    direct["inherited"] = False
    inh = raw.merge(inferred, on="eol_pk")
    inh = inh[inh["target_page_id"] != inh["page_id"]]
    inh["inherited"] = True
    out = pd.concat([direct, inh], ignore_index=True)
    out = out.rename(columns={"page_id": "source_page_id"})
    for col in TRAIT_COLS:
        if col not in out:
            out[col] = None
    return out


def label_traits(traits: pd.DataFrame, labels: dict[str, str]) -> pd.DataFrame:
    def lab(uri):
        if not isinstance(uri, str) or not uri:
            return None
        return labels.get(uri) or fallback_label(uri)

    t = traits.copy()
    t["predicate_label"] = t["predicate"].map(lab)
    t["value_numeric"] = pd.to_numeric(t["measurement"], errors="coerce")
    value = t["value_uri"].map(lab)
    value = value.fillna(t["literal"].where(~t["literal"].fillna("").str.startswith("http")))
    value = value.fillna(t["object_page_id"].map(lambda p: f"EOL page {p}" if isinstance(p, str) else None))
    numeric_txt = t["value_numeric"].map(lambda v: None if pd.isna(v) else f"{v:g}")
    t["value_label"] = value.fillna(numeric_txt)
    return t


# ------------------------------------------------------------------ licenses
def attach_licenses(traits: pd.DataFrame, cfg: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    lic = pd.read_csv(ROOT / cfg["licenses"]["resources_file"], dtype=str)
    t = traits.merge(lic[["resource_id", "resource_name", "license", "status"]],
                     on="resource_id", how="left")
    t["status"] = t["status"].fillna("unreviewed")
    allowed = {"open"} | ({"sharealike"} if cfg["licenses"]["publish_sharealike"] else set())
    t["publishable"] = t["status"].isin(allowed)

    summary = (
        t.groupby("resource_id", dropna=False)
        .agg(records=("eol_pk", "size"), animals=("target_page_id", "nunique"),
             predicates=("predicate_label", lambda s: "; ".join(s.value_counts().index[:8])),
             example_source=("source", lambda s: s.dropna().iloc[0] if s.notna().any() else None),
             resource_name=("resource_name", "first"), license=("license", "first"),
             status=("status", "first"))
        .sort_values("records", ascending=False)
        .reset_index()
    )
    return t, summary


# ------------------------------------------------------------------ features / wide
def derive_features(traits: pd.DataFrame, animals: pd.Series, cfg: dict) -> pd.DataFrame:
    out = pd.DataFrame(index=pd.Index(animals, name="eol_page_id"))
    pl = traits["predicate_label"].fillna("")
    vl = traits["value_label"].fillna("")
    for feat, spec in cfg["features"].items():
        has_pred = pl.str.contains(spec["predicate"], case=False, regex=True)
        match = has_pred & vl.str.contains(spec["value"], case=False, regex=True)
        pages_pred = set(traits.loc[has_pred, "target_page_id"])
        pages_match = set(traits.loc[match, "target_page_id"])
        col = pd.Series(pd.NA, index=out.index, dtype="boolean")
        col[out.index.isin(pages_pred)] = False
        col[out.index.isin(pages_match)] = True
        out[feat] = col
    return out


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")


def wide_traits(traits: pd.DataFrame, animals: pd.Series, cfg: dict):
    """One column per frequent predicate: median for numeric, '|'-joined labels otherwise."""
    n = len(animals)
    cov = traits.groupby("predicate")["target_page_id"].nunique().sort_values(ascending=False)
    cov = cov[cov / n >= cfg["join"]["wide_min_coverage"]].head(cfg["join"]["wide_max_traits"])
    wide = pd.DataFrame(index=pd.Index(animals, name="eol_page_id"))
    dictionary = []
    used = set()
    for pred in cov.index:
        sub = traits[traits["predicate"] == pred]
        label = sub["predicate_label"].iloc[0]
        name = "trait_" + slug(label)
        while name in used:
            name += "_2"
        used.add(name)
        numeric_share = sub["value_numeric"].notna().mean()
        if numeric_share > 0.8:
            units = sub["units"].dropna()
            unit = units.mode().iloc[0] if len(units) else ""
            sub = sub[sub["units"].fillna(unit) == unit]
            wide[name] = sub.groupby("target_page_id")["value_numeric"].median()
            kind = f"number (median of records, unit: {unit or 'none'})"
        else:
            wide[name] = sub.groupby("target_page_id")["value_label"].agg(
                lambda s: "|".join(sorted({str(v) for v in s.dropna()})))
            kind = "text, several values separated by '|'"
        dictionary.append({
            "column": name, "type": kind,
            "description": f"EOL TraitBank trait '{label}' (direct and inherited records "
                           f"from openly licensed resources)",
            "source": "EOL TraitBank", "uri": pred,
            "coverage": round(float(cov[pred]) / n, 3),
        })
    return wide, dictionary


FIXED_COLUMNS = [
    ("qid", "text", "Wikidata item ID of the species", "Wikidata", ""),
    ("wikidata_uri", "URI", "Wikidata entity URI", "Wikidata", ""),
    ("gbif_key", "integer", "Accepted GBIF Backbone taxon key", "GBIF", ""),
    ("gbif_uri", "URI", "GBIF species page", "GBIF", ""),
    ("eol_page_id", "integer", "Encyclopedia of Life page ID", "EOL", ""),
    ("eol_uri", "URI", "EOL page URI", "EOL", ""),
    ("eol_link_method", "text", "How the EOL page was found: wikidata_P830 or exact_name_match", "pipeline", ""),
    ("scientific_name", "text", "Accepted canonical scientific name in GBIF", "GBIF", ""),
    ("enwiki_url", "URI", "English Wikipedia article (its title is usually the common name)", "Wikidata", ""),
    ("sampling_group", "text", "Sampling frame: fish, aquatic_nonfish or land_control (not the label)", "pipeline", ""),
    ("sampling_anchor", "text", "Wikidata anchor taxon the animal was sampled under (fishbase = FishBase ID P938)", "pipeline", ""),
    ("phylum", "text", "GBIF phylum", "GBIF", ""),
    ("class", "text", "GBIF class (empty for ray-finned fish in the GBIF Backbone)", "GBIF", ""),
    ("order", "text", "GBIF order", "GBIF", ""),
    ("family", "text", "GBIF family", "GBIF", ""),
    ("gbif_marine", "boolean", "Any GBIF species profile flags the species as marine", "GBIF", ""),
    ("gbif_freshwater", "boolean", "Any GBIF species profile flags the species as freshwater", "GBIF", ""),
    ("gbif_terrestrial", "boolean", "Any GBIF species profile flags the species as terrestrial", "GBIF", ""),
    ("is_fish", "boolean", "Taxonomic fish label: Chordata, not a tetrapod and not a non-vertebrate chordate (see fish_label_taxa.csv)", "pipeline", ""),
    ("n_traits_published", "integer", "Distinct traits with openly licensed records (in traits_long.csv)", "pipeline", ""),
    ("n_traits_all", "integer", "Distinct traits counting all TraitBank records (used for the inclusion filter)", "pipeline", ""),
]


# ------------------------------------------------------------------ dictionary URIs
DWC = "http://rs.tdwg.org/dwc/terms/"
DCT = "http://purl.org/dc/terms/"
WD = "http://www.wikidata.org/entity/"
GBIFSP = "http://rs.gbif.org/terms/1.0/"
OBIS = "http://rs.iobis.org/obis/terms/"
# (table, column) -> URI of a standard term with the same meaning. "*" = any table.
STANDARD_URIS = {
    ("*", "qid"): DWC + "taxonID",
    ("is_it_a_fish.csv", "wikidata_uri"): "http://www.w3.org/2002/07/owl#sameAs",
    ("is_it_a_fish.csv", "gbif_key"): WD + "P846",
    ("is_it_a_fish.csv", "gbif_uri"): "http://www.w3.org/2002/07/owl#sameAs",
    ("*", "eol_page_id"): WD + "P830",
    ("is_it_a_fish.csv", "eol_uri"): "http://www.w3.org/2002/07/owl#sameAs",
    ("is_it_a_fish.csv", "scientific_name"): DWC + "scientificName",
    ("is_it_a_fish.csv", "enwiki_url"): DCT + "references",
    ("is_it_a_fish.csv", "phylum"): DWC + "phylum",
    ("is_it_a_fish.csv", "class"): DWC + "class",
    ("is_it_a_fish.csv", "order"): DWC + "order",
    ("is_it_a_fish.csv", "family"): DWC + "family",
    ("is_it_a_fish.csv", "gbif_marine"): GBIFSP + "isMarine",
    ("is_it_a_fish.csv", "gbif_freshwater"): GBIFSP + "isFreshwater",
    ("is_it_a_fish.csv", "gbif_terrestrial"): GBIFSP + "isTerrestrial",
    ("is_it_a_fish.csv", "is_fish"): WD + "Q152",
    ("is_it_a_fish.csv", "feature_swims"): "http://purl.obolibrary.org/obo/GO_0040011",
    ("is_it_a_fish.csv", "feature_bony_skeleton"): "https://eol.org/schema/terms/mineralizedSkeletonContains",
    ("is_it_a_fish.csv", "feature_has_eardrum"): "http://purl.obolibrary.org/obo/UBERON_0016490",
    ("is_it_a_fish.csv", "feature_lives_in_water"): "http://purl.obolibrary.org/obo/RO_0002303",
    ("traits_long.csv", "trait_record_id"): DWC + "measurementID",
    ("traits_long.csv", "source_page_id"): WD + "P830",
    ("traits_long.csv", "predicate_uri"): OBIS + "measurementTypeID",
    ("traits_long.csv", "predicate_label"): DWC + "measurementType",
    ("traits_long.csv", "value_uri"): OBIS + "measurementValueID",
    ("traits_long.csv", "value_label"): DWC + "measurementValue",
    ("traits_long.csv", "value_numeric"): DWC + "measurementValue",
    ("traits_long.csv", "units"): DWC + "measurementUnit",
    ("traits_long.csv", "resource_name"): DCT + "publisher",
    ("traits_long.csv", "resource_license"): DCT + "license",
    ("traits_long.csv", "source"): DCT + "source",
    ("traits_long.csv", "citation"): DCT + "bibliographicCitation",
}
# Columns specific to this dataset, with no standard term. Defined by their description.
LOCAL_COLUMNS = {"eol_link_method", "sampling_group", "sampling_anchor", "n_traits_published",
                 "n_traits_all", "inherited", "resource_id"}


def standard_uri(table: str, column: str) -> str | None:
    return STANDARD_URIS.get((table, column)) or STANDARD_URIS.get(("*", column))


def main() -> None:
    cfg, _ = parse_args(__doc__.splitlines()[0])
    paths = Paths(cfg)
    tb_zip = paths.traitbank_raw / cfg["traitbank"]["file_name"]

    animals = load_animals(paths, cfg)
    with zipfile.ZipFile(tb_zip) as zf:
        animals = link_eol(animals, zf)
        labels = term_labels(zf, paths)
        traits = extract_traits(zf, set(animals["eol_page_id"]), cfg["traitbank"]["chunk_rows"])
    traits = label_traits(traits, labels)
    traits, resources = attach_licenses(traits, cfg)

    # Inclusion filter on all records, then the final sample per group.
    n_all = traits.groupby("target_page_id")["predicate"].nunique()
    animals["n_traits_all"] = animals["eol_page_id"].map(n_all).fillna(0).astype(int)
    animals = animals[animals["n_traits_all"] >= cfg["join"]["min_traits"]]
    animals["_rank"] = animals["qid"].map(lambda q: stable_rank(q, cfg["seed"]))
    animals = animals.sort_values("_rank")
    limit = animals["sampling_group"].map(cfg["join"]["final_per_group"])
    animals = animals[animals.groupby("sampling_group").cumcount() < limit].drop(columns="_rank")
    log.info("final sample: %s, fish: %d", animals["sampling_group"].value_counts().to_dict(),
             int(animals["is_fish"].sum()))
    pages = animals["eol_page_id"]
    traits = traits[traits["target_page_id"].isin(set(pages))]
    open_traits = traits[traits["publishable"]]

    # ---- interim (analysis on all records, never published)
    traits.to_csv(paths.traits_all, index=False, compression="gzip")
    resources.to_csv(paths.resource_summary, index=False)
    feats_all = derive_features(traits, pages, cfg)
    feats_all.reset_index().to_csv(paths.features_all, index=False)
    # Direct records only: without traits inherited from ancestor taxa, which often
    # restate the taxonomy (e.g. a class-level "skeleton contains apatite").
    feats_direct = derive_features(traits[~traits["inherited"].astype(bool)], pages, cfg)
    feats_direct.reset_index().to_csv(paths.features_direct, index=False)

    # ---- published wide table
    feats_open = derive_features(open_traits, pages, cfg)
    wide, trait_dict = wide_traits(open_traits, pages, cfg)
    n_open = open_traits.groupby("target_page_id")["predicate"].nunique()
    a = animals.rename(columns={
        "gbif_canonicalName": "scientific_name", "gbif_phylum": "phylum",
        "gbif_class": "class", "gbif_order": "order", "gbif_family": "family",
    })
    a["wikidata_uri"] = WD + a["qid"]
    a["gbif_uri"] = GBIF + a["gbif_key"].astype(str)
    a["eol_uri"] = EOL + a["eol_page_id"]
    a["n_traits_published"] = a["eol_page_id"].map(n_open).fillna(0).astype(int)
    fixed = [c[0] for c in FIXED_COLUMNS]
    feat_cols = {f: f"feature_{f}" for f in cfg["features"]}
    table = (
        a[fixed].set_index("eol_page_id")
        .join(feats_open.rename(columns=feat_cols))
        .join(wide)
        .reset_index()[fixed + list(feat_cols.values()) + list(wide.columns)]
        .sort_values(["sampling_group", "scientific_name"])
    )
    table.to_csv(paths.is_it_a_fish, index=False)

    # ---- published long table
    qid_of = dict(zip(animals["eol_page_id"], animals["qid"]))
    long = open_traits.assign(qid=open_traits["target_page_id"].map(qid_of))
    long = long.rename(columns={"target_page_id": "eol_page_id", "eol_pk": "trait_record_id",
                                "predicate": "predicate_uri", "license": "resource_license"})
    long_cols = ["qid", "eol_page_id", "trait_record_id", "inherited", "source_page_id",
                 "predicate_uri", "predicate_label", "value_uri", "value_label", "value_numeric",
                 "units", "resource_id", "resource_name", "resource_license", "source", "citation"]
    long[long_cols].sort_values(["qid", "predicate_label", "trait_record_id"]).to_csv(
        paths.traits_long, index=False)

    # ---- fish label documentation: every (class, order) in the sample with its label
    label_taxa = (
        animals.groupby(["gbif_phylum", "gbif_class", "gbif_order"], dropna=False)
        .agg(is_fish=("is_fish", "first"), n_animals=("qid", "size")).reset_index()
        .rename(columns={"gbif_phylum": "phylum", "gbif_class": "class", "gbif_order": "order"})
    )
    label_taxa.to_csv(paths.fish_label_taxa, index=False)

    # ---- data dictionary
    rows = [dict(zip(["column", "type", "description", "source", "uri"], c)) for c in FIXED_COLUMNS]
    for f, spec in cfg["features"].items():
        rows.append({"column": f"feature_{f}", "type": "boolean (empty = unknown)",
                     "description": f"Derived: a trait matching /{spec['predicate']}/ has a value "
                                    f"matching /{spec['value']}/ (empty if the trait is missing)",
                     "source": "pipeline", "uri": ""})
    rows += trait_dict
    long_desc = {
        "qid": "Wikidata item ID of the animal", "eol_page_id": "EOL page of the animal",
        "trait_record_id": "TraitBank record ID (eol_pk)",
        "inherited": "True if the record is attached to an ancestor taxon and applies by inference",
        "source_page_id": "EOL page the record is attached to",
        "predicate_uri": "Trait (predicate) URI", "predicate_label": "Trait name",
        "value_uri": "Value URI for categorical traits", "value_label": "Value as text",
        "value_numeric": "Numeric value (normalised units where available)",
        "units": "Unit of value_numeric", "resource_id": "TraitBank contributing resource ID",
        "resource_name": "Contributing resource", "resource_license": "License of the resource",
        "source": "Original source given by the resource", "citation": "Citation for the record",
    }
    for col in long_cols:
        rows.append({"table": "traits_long.csv", "column": col, "type": "", "description": long_desc[col],
                     "source": "EOL TraitBank" if col not in ("qid",) else "Wikidata", "uri": ""})
    dd = pd.DataFrame(rows)
    dd["table"] = dd.get("table").fillna("is_it_a_fish.csv") if "table" in dd else "is_it_a_fish.csv"
    # Standard vocabulary terms (Darwin Core, Dublin Core, Wikidata, ...) for the fixed columns;
    # trait_* columns already carry their TraitBank predicate URI.
    dd["uri"] = [u if isinstance(u, str) and u else (standard_uri(t, c) or "")
                 for t, c, u in zip(dd["table"], dd["column"], dd["uri"])]
    dd[["table", "column", "type", "description", "source", "uri", "coverage"]].to_csv(
        paths.data_dictionary, index=False)

    # ---- provenance
    sources = {p.stem: json.loads(p.read_text()) for p in sorted(paths.provenance_dir.glob("*.json"))}
    for s in sources.values():
        s.get("zip_members", {}) and s.update(zip_members=sorted(s["zip_members"]))
    prov = {
        "run": run_metadata(cfg),
        "sources": sources,
        "counts": {
            "animals": int(len(table)), "fish": int(table["is_fish"].sum()),
            "per_group": table["sampling_group"].value_counts().to_dict(),
            "trait_records_all": int(len(traits)), "trait_records_published": int(len(long)),
            "resources_all": int(traits["resource_id"].nunique()),
            "resources_published": int(open_traits["resource_id"].nunique()),
        },
    }
    paths.provenance.write_text(json.dumps(prov, indent=2, ensure_ascii=False, default=str) + "\n")
    log.info("wrote %s (%d rows, %d columns), traits_long %d records (%d of %d all records published)",
             paths.is_it_a_fish.name, len(table), table.shape[1], len(long), len(long), len(traits))
    unreviewed = resources[resources["status"] == "unreviewed"].head(15)
    if len(unreviewed):
        log.warning("unreviewed TraitBank resources (not published), largest first:\n%s",
                    unreviewed[["resource_id", "records", "animals", "predicates", "example_source"]]
                    .to_string(index=False))


if __name__ == "__main__":
    main()
