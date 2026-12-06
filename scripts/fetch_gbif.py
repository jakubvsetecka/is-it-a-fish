"""Step 2: look up each candidate in the GBIF Backbone Taxonomy (CC BY 4.0) via the GBIF API.

For every GBIF key from Wikidata: /species/{key} (classification; synonyms are
followed to their accepted name) and /species/{key}/speciesProfiles (marine,
freshwater, terrestrial and extinct flags). Responses are cached in
data/raw/gbif_responses.jsonl, so a rerun only requests what is missing.

Output: data/raw/gbif_taxa.csv, one row per Wikidata QID.
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

from common import Paths, get, log, now_utc, parse_args, write_provenance

TAXON_FIELDS = ["key", "scientificName", "canonicalName", "rank", "taxonomicStatus",
                "kingdom", "phylum", "class", "order", "family", "genus", "datasetKey"]


class Cache:
    """Append-only JSONL cache of GBIF API responses, keyed by request path."""

    def __init__(self, path):
        self.path = path
        self.data: dict[str, dict | None] = {}
        self.lock = threading.Lock()
        if path.exists():
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    rec = json.loads(line)
                    self.data[rec["request"]] = rec["response"]

    def fetch(self, cfg: dict, request: str) -> dict | None:
        if request in self.data:
            return self.data[request]
        resp = get(cfg, cfg["gbif"]["api"] + request)
        body = resp.json() if resp.status_code == 200 else None
        if resp.status_code not in (200, 404):
            resp.raise_for_status()
        with self.lock:
            self.data[request] = body
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"request": request, "retrieved_at": now_utc(),
                                     "response": body}, ensure_ascii=False) + "\n")
        return body


def any_flag(profiles: list[dict], flag: str):
    values = [p.get(flag) for p in profiles if p.get(flag) is not None]
    return any(values) if values else None


def resolve(cfg: dict, cache: Cache, qid: str, gbif_ids: str) -> dict:
    row = {"qid": qid, "gbif_key_wikidata": None}
    for key in str(gbif_ids).split("|"):
        if not key.isdigit():
            continue
        row["gbif_key_wikidata"] = int(key)
        taxon = cache.fetch(cfg, f"/species/{key}")
        if taxon is None:
            continue
        accepted = taxon
        if taxon.get("taxonomicStatus") != "ACCEPTED" and taxon.get("acceptedKey"):
            accepted = cache.fetch(cfg, f"/species/{taxon['acceptedKey']}") or taxon
        profiles = cache.fetch(cfg, f"/species/{accepted['key']}/speciesProfiles") or {}
        results = profiles.get("results", [])
        row.update({f"gbif_{f}": accepted.get(f) for f in TAXON_FIELDS})
        row["gbif_status_wikidata_key"] = taxon.get("taxonomicStatus")
        for flag in ("marine", "freshwater", "terrestrial", "extinct"):
            row[f"gbif_{flag}"] = any_flag(results, flag)
        row["gbif_n_profiles"] = len(results)
        break
    return row


def main() -> None:
    cfg, _ = parse_args(__doc__.splitlines()[0])
    paths = Paths(cfg)
    cand = pd.read_csv(paths.wikidata_candidates, dtype=str)
    cache = Cache(paths.gbif_cache)
    started = now_utc()

    with ThreadPoolExecutor(max_workers=cfg["http"]["gbif_workers"]) as pool:
        futures = [pool.submit(resolve, cfg, cache, r.qid, r.gbif_ids)
                   for r in cand.itertuples()]
        rows = []
        for i, fut in enumerate(futures, 1):
            rows.append(fut.result())
            if i % 250 == 0:
                log.info("GBIF: %d / %d", i, len(futures))

    out = pd.DataFrame(rows)
    for col in [f"gbif_{f}" for f in TAXON_FIELDS]:
        if col not in out:
            out[col] = None
    out.to_csv(paths.gbif_taxa, index=False)
    resolved = out["gbif_key"].notna().sum()
    log.info("resolved %d / %d candidates in GBIF", resolved, len(out))

    # Record which version of the backbone answered.
    ds_keys = out["gbif_datasetKey"].dropna().value_counts()
    ds_key = ds_keys.index[0] if len(ds_keys) else cfg["gbif"]["backbone_dataset_key"]
    ds = get(cfg, f"{cfg['gbif']['api']}/dataset/{ds_key}").json()
    write_provenance(paths, "gbif", {
        "name": ds.get("title"),
        "publisher": "GBIF Secretariat",
        "dataset_key": ds_key,
        "doi": ds.get("doi"),
        "license": ds.get("license"),
        "pub_date": ds.get("pubDate"),
        "modified": ds.get("modified"),
        "api": cfg["gbif"]["api"],
        "retrieved_at": started,
        "n_requests_cached": len(cache.data),
        "n_resolved": int(resolved),
    })


if __name__ == "__main__":
    main()
