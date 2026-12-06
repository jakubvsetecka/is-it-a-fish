"""Step 1: select candidate animals from Wikidata (CC0) with the SPARQL endpoint.

Output: data/raw/wikidata_candidates.csv, one row per sampled species, with QID,
scientific name, GBIF taxon key (P846), EOL page ID (P830, if any) and the English
Wikipedia article. Also data/raw/wikidata_queries/*.rq (the exact queries sent).
"""

from __future__ import annotations

import pandas as pd

from common import Paths, get, log, now_utc, parse_args, sha256_text, stable_rank, write_provenance

ANIMALIA = "Q729"
SPECIES = "Q7432"

_SELECT = """SELECT ?item ?taxonName ?gbif ?eol ?article WHERE {{
  hint:Query hint:optimizer "None" .
  {frame}
  ?item wdt:P105 wd:{species} ;
        wdt:P225 ?taxonName ;
        wdt:P846 ?gbif .
  ?article schema:about ?item ;
           schema:isPartOf <https://en.wikipedia.org/> .
  OPTIONAL {{ ?item wdt:P830 ?eol . }}
}}"""

FISHBASE_FRAME = "?item wdt:P938 ?fishbase ."

ANCHOR_FRAME = """?anchor wdt:P225 "{name}" .
  ?anchor wdt:P171* wd:{animalia} .
  ?item wdt:P171+ ?anchor ."""


def build_query(frame: str) -> str:
    return _SELECT.format(frame=frame, species=SPECIES)


def run_query(cfg: dict, query: str) -> pd.DataFrame:
    resp = get(
        cfg,
        cfg["wikidata"]["endpoint"],
        params={"query": query, "format": "json"},
        headers={"Accept": "application/sparql-results+json"},
    )
    resp.raise_for_status()
    rows = []
    for b in resp.json()["results"]["bindings"]:
        rows.append({k: v["value"] for k, v in b.items()})
    df = pd.DataFrame(rows, columns=["item", "taxonName", "gbif", "eol", "article"])
    df["qid"] = df["item"].str.rsplit("/", n=1).str[-1]
    return df


def data_timestamp(cfg: dict) -> str | None:
    """When the query service last received an update from Wikidata."""
    q = "SELECT ?d WHERE { <http://www.wikidata.org> schema:dateModified ?d }"
    try:
        df = get(cfg, cfg["wikidata"]["endpoint"], params={"query": q, "format": "json"}).json()
        return df["results"]["bindings"][0]["d"]["value"]
    except Exception as exc:  # informative only
        log.warning("could not read Wikidata data timestamp: %s", exc)
        return None


def collapse(df: pd.DataFrame) -> pd.DataFrame:
    """One row per item. Items with several GBIF/EOL IDs keep them all, '|'-joined."""
    def join(s: pd.Series) -> str:
        vals = sorted({v for v in s.dropna() if v != ""}, key=lambda x: (len(x), x))
        return "|".join(vals)

    return (
        df.groupby("qid", as_index=False)
        .agg(taxon_name=("taxonName", "first"), gbif_ids=("gbif", join),
             eol_ids=("eol", join), enwiki_url=("article", "first"))
    )


def main() -> None:
    cfg, _ = parse_args(__doc__.splitlines()[0])
    paths = Paths(cfg)
    qdir = paths.raw / "wikidata_queries"
    qdir.mkdir(exist_ok=True)
    seed = cfg["seed"]
    started = now_utc()

    frames, queries = [], {}
    for group, spec in cfg["wikidata"]["groups"].items():
        parts = []
        if spec.get("fishbase"):
            sources = [("fishbase", FISHBASE_FRAME)]
        else:
            sources = [
                (name, ANCHOR_FRAME.format(name=name, animalia=ANIMALIA))
                for name in spec["anchors"]
            ]
        for anchor, frame in sources:
            query = build_query(frame)
            queries[f"{group}__{anchor}"] = query
            (qdir / f"{group}__{anchor}.rq").write_text(query + "\n", encoding="utf-8")
            try:
                df = collapse(run_query(cfg, query))
            except Exception as exc:
                log.error("query %s/%s failed: %s", group, anchor, exc)
                continue
            log.info("%-16s %-16s %6d species", group, anchor, len(df))
            df["sampling_group"] = group
            df["sampling_anchor"] = anchor
            parts.append(df)
        if not parts:
            raise SystemExit(f"No candidates for group {group}")

        # Deterministic stratified sample: shuffle each anchor, then interleave anchors
        # so that one large anchor (e.g. Passeriformes) cannot fill the whole group.
        for df in parts:
            df["_rank"] = df["qid"].map(lambda q: stable_rank(q, seed))
            df.sort_values("_rank", inplace=True)
            df["_pos"] = range(len(df))
        pool = pd.concat(parts).sort_values(["_pos", "_rank"])
        pool = pool.drop_duplicates("qid")
        frames.append(pool.head(cfg["wikidata"]["candidates_per_group"][group]))

    out = pd.concat(frames, ignore_index=True)
    # An item reachable from two groups keeps the first one (fish > aquatic > land).
    out = out.drop_duplicates("qid", keep="first").drop(columns=["_rank", "_pos"])
    out.to_csv(paths.wikidata_candidates, index=False)
    log.info("wrote %d candidates to %s", len(out), paths.wikidata_candidates)
    log.info("per group: %s", out["sampling_group"].value_counts().to_dict())

    write_provenance(paths, "wikidata", {
        "name": "Wikidata",
        "publisher": "Wikimedia Foundation",
        "license": "CC0 1.0",
        "endpoint": cfg["wikidata"]["endpoint"],
        "retrieved_at": started,
        "data_last_modified": data_timestamp(cfg),
        "queries_sha256": {k: sha256_text(v) for k, v in queries.items()},
        "queries_dir": str(qdir.relative_to(paths.raw.parent.parent)),
        "n_candidates": int(len(out)),
    })


if __name__ == "__main__":
    main()
