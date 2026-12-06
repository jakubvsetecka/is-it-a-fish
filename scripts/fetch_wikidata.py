"""Step 1: select candidate animals from Wikidata (CC0) with the SPARQL endpoint.

Output: data/raw/wikidata_candidates.csv, one row per sampled species, with QID,
scientific name, GBIF taxon key (P846), EOL page ID (P830, if any) and the English
Wikipedia article. Also data/raw/wikidata_queries/*.rq (the exact queries sent).
"""

from __future__ import annotations

import json
import time

import pandas as pd
import requests

from common import Paths, get, log, now_utc, parse_args, sha256_text, stable_rank, write_provenance

ANIMALIA = "Q729"
SPECIES = "Q7432"

_SELECT = """SELECT ?item ?taxonName ?gbif ?eol ?article ?anchorName WHERE {{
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

# All anchors of a group in one query (one request instead of one per anchor);
# ?anchorName says which anchor an item was found under.
ANCHOR_FRAME = """VALUES ?anchorName {{ {names} }}
  ?anchor wdt:P225 ?anchorName .
  ?anchor wdt:P171* wd:{animalia} .
  ?item wdt:P171+ ?anchor ."""


def build_query(frame: str) -> str:
    return _SELECT.format(frame=frame, species=SPECIES)


QLEVER_PREFIXES = """PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX schema: <http://schema.org/>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
"""


def fallback_query(query: str) -> str:
    """WDQS query -> QLever: drop Blazegraph hints, declare the prefixes WDQS predefines."""
    lines = [ln for ln in query.splitlines() if "hint:" not in ln]
    return QLEVER_PREFIXES + "\n".join(lines)


class Sparql:
    """Primary endpoint (WDQS) with an optional fallback (e.g. QLever).

    WDQS is throttled to one request per wikidata.min_interval_s and gets
    wikidata.primary_attempts tries per query (it cuts streams, rate-limits and
    times out when overloaded). After wikidata.primary_give_up_after failed
    queries in a row, the rest of the run goes to the fallback directly.
    The endpoint that answered each query is recorded in provenance.
    """

    def __init__(self, cfg: dict):
        w = cfg["wikidata"]
        self.primary = w["endpoint"]
        self.fallback = w.get("fallback_endpoint")
        self.interval = {self.primary: w.get("min_interval_s", 0),
                         self.fallback: w.get("fallback_min_interval_s", 0)}
        self.attempts = {self.primary: w.get("primary_attempts", cfg["http"]["max_retries"] + 1),
                         self.fallback: cfg["http"]["max_retries"] + 1}
        self.give_up_after = w.get("primary_give_up_after", 0)
        self.primary_failures = 0
        self.last: dict[str, float] = {}
        # One try per attempt here; common.get's own retries would hammer a rate-limited server.
        self.cfg_once = {**cfg, "http": {**cfg["http"], "max_retries": 0}}

    def _try(self, endpoint: str, query: str) -> dict:
        for attempt in range(1, self.attempts[endpoint] + 1):
            wait = self.last.get(endpoint, 0) + self.interval[endpoint] - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                resp = get(self.cfg_once, endpoint, params={"query": query, "format": "json"},
                           headers={"Accept": "application/sparql-results+json"})
                resp.raise_for_status()
                return resp.json()
            except (ValueError, requests.RequestException) as exc:
                log.warning("%s attempt %d: %s", endpoint, attempt, str(exc)[:100])
                if attempt == self.attempts[endpoint]:
                    raise
                # Back off before the next try; honour Retry-After on 429/503.
                backoff = min(2 ** attempt * 5, 300)
                headers = getattr(getattr(exc, "response", None), "headers", None) or {}
                if str(headers.get("Retry-After", "")).isdigit():
                    backoff = max(backoff, int(headers["Retry-After"]) + 5)
                log.info("waiting %ds before retrying %s", backoff, endpoint)
                time.sleep(backoff)
            finally:
                self.last[endpoint] = time.monotonic()
        raise AssertionError("unreachable")

    def query(self, query: str) -> tuple[dict, str]:
        use_primary = not (self.fallback and self.give_up_after
                           and self.primary_failures >= self.give_up_after)
        if use_primary:
            try:
                data = self._try(self.primary, query)
                self.primary_failures = 0
                return data, self.primary
            except (ValueError, requests.RequestException):
                self.primary_failures += 1
                if not self.fallback:
                    raise
                if self.give_up_after and self.primary_failures >= self.give_up_after:
                    log.warning("%s failed %d queries in a row; using %s from now on",
                                self.primary, self.primary_failures, self.fallback)
        return self._try(self.fallback, fallback_query(query)), self.fallback


def run_query(sparql: Sparql, query: str, cache_file) -> tuple[pd.DataFrame, str, str]:
    """Run a query, or reuse the stored response if this exact query already succeeded."""
    sha = sha256_text(query)
    cached = json.loads(cache_file.read_text()) if cache_file.exists() else None
    if cached and cached.get("query_sha256") == sha:
        log.info("reusing stored response %s (from %s, %s)", cache_file.name,
                 cached["endpoint"], cached["retrieved_at"])
        data, endpoint, retrieved = cached["response"], cached["endpoint"], cached["retrieved_at"]
    else:
        data, endpoint = sparql.query(query)
        retrieved = now_utc()
        cache_file.write_text(json.dumps({
            "query_sha256": sha, "endpoint": endpoint, "retrieved_at": retrieved,
            "response": data}), encoding="utf-8")
    rows = [{k: v["value"] for k, v in b.items()} for b in data["results"]["bindings"]]
    df = pd.DataFrame(rows, columns=["item", "taxonName", "gbif", "eol", "article", "anchorName"])
    df["qid"] = df["item"].str.rsplit("/", n=1).str[-1]
    return df, endpoint, retrieved


def data_timestamp(sparql: Sparql) -> dict | None:
    """When the answering query service last received an update from Wikidata."""
    q = "SELECT ?d WHERE { <http://www.wikidata.org> schema:dateModified ?d }"
    try:
        data, endpoint = sparql.query(q)
        return {"endpoint": endpoint, "value": data["results"]["bindings"][0]["d"]["value"]}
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

    sparql = Sparql(cfg)
    rdir = paths.raw / "wikidata_responses"
    rdir.mkdir(exist_ok=True)
    frames, queries, endpoints, failed, missing = [], {}, {}, [], []
    for group, spec in cfg["wikidata"]["groups"].items():
        parts = []
        if spec.get("fishbase"):
            frame = FISHBASE_FRAME
        else:
            names = " ".join(f'"{n}"' for n in spec["anchors"])
            frame = ANCHOR_FRAME.format(names=names, animalia=ANIMALIA)
        query = build_query(frame)
        queries[group] = query
        (qdir / f"{group}.rq").write_text(query + "\n", encoding="utf-8")
        try:
            raw_df, endpoint, retrieved = run_query(sparql, query, rdir / f"{group}.json")
        except Exception as exc:
            log.error("query %s failed: %s", group, exc)
            failed.append(group)
            continue
        endpoints[group] = {"endpoint": endpoint, "retrieved_at": retrieved}
        if endpoint != sparql.primary:
            (qdir / f"{group}.fallback.rq").write_text(fallback_query(query) + "\n",
                                                        encoding="utf-8")
        if spec.get("fishbase"):
            raw_df["anchorName"] = "fishbase"
        for anchor in (["fishbase"] if spec.get("fishbase") else spec["anchors"]):
            df = collapse(raw_df[raw_df["anchorName"] == anchor])
            log.info("%-16s %-16s %6d species  (%s)", group, anchor, len(df), endpoint)
            if df.empty:
                missing.append(f"{group}/{anchor}")
                continue
            df["sampling_group"] = group
            df["sampling_anchor"] = anchor
            parts.append(df)
        if not parts:
            raise SystemExit(f"No candidates for group {group}")

        # Deterministic stratified sample: shuffle each anchor, then interleave anchors
        # so that one large anchor (e.g. Passeriformes) cannot fill the whole group.
        ranked = []
        for df in parts:
            df = df.assign(_rank=df["qid"].map(lambda q: stable_rank(q, seed))).sort_values("_rank")
            ranked.append(df.assign(_pos=range(len(df))))
        pool = pd.concat(ranked).sort_values(["_pos", "_rank"])
        pool = pool.drop_duplicates("qid")
        frames.append(pool.head(cfg["wikidata"]["candidates_per_group"][group]))

    if failed:
        # A missing anchor would silently skew the sampling frame.
        raise SystemExit(f"{len(failed)} Wikidata queries failed: {failed}. Rerun later "
                         "(successful responses are stored and reused).")
    if missing:
        log.warning("anchors without any species (check the names): %s", missing)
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
        "fallback_endpoint": cfg["wikidata"].get("fallback_endpoint"),
        # Endpoint and time of each query's response (stored responses are reused on reruns).
        "queries": endpoints,
        "run_at": started,
        "data_last_modified": data_timestamp(sparql),
        "queries_sha256": {k: sha256_text(v) for k, v in queries.items()},
        "queries_dir": str(qdir.relative_to(paths.raw.parent.parent)),
        "responses_dir": str(rdir.relative_to(paths.raw.parent.parent)),
        "anchors_without_species": missing,
        "n_candidates": int(len(out)),
    })


if __name__ == "__main__":
    main()
