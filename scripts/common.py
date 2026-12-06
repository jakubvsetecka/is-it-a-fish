"""Shared helpers: config loading, paths, HTTP with retries, provenance records."""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import json
import logging
import platform
import subprocess
import sys
import time
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger("fish")


# ------------------------------------------------------------------ config
def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def load_config(path: Path, profile: str) -> dict:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    profiles = raw.pop("profiles", {}) or {}
    if profile not in profiles:
        raise SystemExit(f"Unknown profile {profile!r}; choose from {sorted(profiles)}")
    cfg = _merge(raw, profiles[profile] or {})
    cfg["profile"] = profile
    return cfg


def parse_args(description: str) -> tuple[dict, argparse.Namespace]:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--profile", default="full", help="config profile (full or dev)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    return load_config(args.config, args.profile), args


class Paths:
    """All file locations of one profile, so naming stays in one place."""

    def __init__(self, cfg: dict):
        d = ROOT / cfg["data_dir"]
        self.raw = d / "raw"
        self.interim = d / "interim"
        self.processed = d / "processed"
        self.results = ROOT / cfg["results_dir"]
        # The TraitBank dump is the same for every profile, so it is shared.
        self.traitbank_raw = ROOT / "data" / "raw" / "traitbank"
        for p in (self.raw, self.interim, self.processed, self.results, self.traitbank_raw):
            p.mkdir(parents=True, exist_ok=True)

        self.wikidata_candidates = self.raw / "wikidata_candidates.csv"
        self.gbif_cache = self.raw / "gbif_responses.jsonl"
        self.gbif_taxa = self.raw / "gbif_taxa.csv"
        self.traitbank_terms_yaml = self.traitbank_raw / "eol_terms.yml"
        self.provenance_dir = self.raw / "provenance"
        self.provenance_dir.mkdir(exist_ok=True)

        self.linked = self.interim / "animals_linked.csv"
        self.traits_all = self.interim / "traits_long_all.csv.gz"
        self.features_all = self.interim / "features_all.csv"
        self.features_direct = self.interim / "features_direct.csv"
        self.resource_summary = self.interim / "traitbank_resource_summary.csv"

        self.is_it_a_fish = self.processed / "is_it_a_fish.csv"
        self.traits_long = self.processed / "traits_long.csv"
        self.data_dictionary = self.processed / "data_dictionary.csv"
        self.fish_label_taxa = self.processed / "fish_label_taxa.csv"
        self.provenance = self.processed / "provenance.json"


# ------------------------------------------------------------------ HTTP
_session: requests.Session | None = None


def session(cfg: dict) -> requests.Session:
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers["User-Agent"] = cfg["http"]["user_agent"]
    return _session


def get(cfg: dict, url: str, **kwargs) -> requests.Response:
    """GET with exponential backoff on network errors, 429 and 5xx."""
    retries = cfg["http"]["max_retries"]
    kwargs.setdefault("timeout", cfg["http"]["timeout_s"])
    for attempt in range(retries + 1):
        try:
            resp = session(cfg).get(url, **kwargs)
            if resp.status_code == 429 or resp.status_code >= 500:
                raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
            return resp
        except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as exc:
            if attempt == retries:
                raise
            wait = 2 ** attempt * 2
            retry_after = getattr(getattr(exc, "response", None), "headers", {}).get("Retry-After")
            if retry_after and retry_after.isdigit():
                wait = max(wait, int(retry_after))
            log.warning("%s for %s, retrying in %ss", exc, url[:120], wait)
            time.sleep(wait)
    raise AssertionError("unreachable")


# ------------------------------------------------------------------ provenance
def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_provenance(paths: Paths, source: str, record: dict) -> None:
    """One JSON file per source in data/raw/provenance/, merged later by join.py."""
    record = {"source": source, **record}
    (paths.provenance_dir / f"{source}.json").write_text(
        json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def run_metadata(cfg: dict) -> dict:
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
        dirty = bool(
            subprocess.run(
                ["git", "status", "--porcelain", "--", "scripts", "config.yaml"],
                cwd=ROOT, capture_output=True, text=True,
            ).stdout.strip()
        )
    except (OSError, subprocess.CalledProcessError):
        commit, dirty = None, None
    import pandas  # noqa: local import keeps this cheap for fetch scripts

    return {
        "run_at": now_utc(),
        "profile": cfg["profile"],
        "git_commit": commit,
        "git_uncommitted_changes": dirty,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "pandas": pandas.__version__,
        "config_sha256": sha256_text(json.dumps(cfg, sort_keys=True)),
    }


def open_member(zf, name):
    """Open a zip member for streaming, ignoring its declared uncompressed size.

    The TraitBank zip stores traits.csv (6.2 GB) without zip64 records, so its
    size field wrapped around 4 GiB (it says 1.9 GB). zipfile would stop there and
    report a bad CRC. Read the deflate stream to its real end instead; the CRC-32
    in the archive is still checked when the stream ends.
    """
    info = copy.copy(zf.getinfo(name) if isinstance(name, str) else name)
    info.file_size = 1 << 62
    return zf.open(info)


def stable_rank(key: str, seed: int) -> str:
    """Deterministic pseudo-random sort key, independent of row order."""
    return hashlib.sha256(f"{seed}:{key}".encode()).hexdigest()
