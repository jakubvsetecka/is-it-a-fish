"""Step 3: download the EOL TraitBank bulk export ("All trait data") from Zenodo.

The zip (~600 MB) is stored once in data/raw/traitbank/ (shared by all profiles)
and verified against the checksum Zenodo publishes. It is not unpacked: join.py
streams the CSV files straight out of the zip. Also downloads the EOL terms
vocabulary (predicate and value labels) as a fallback for labels.
"""

from __future__ import annotations

import hashlib
import zipfile

from common import Paths, get, log, now_utc, open_member, parse_args, write_provenance


def md5sum(path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def download(cfg: dict, url: str, dest, expected_md5: str | None) -> None:
    if dest.exists() and expected_md5 and md5sum(dest) == expected_md5:
        log.info("%s already present and verified", dest.name)
        return
    tmp = dest.with_suffix(dest.suffix + ".part")
    log.info("downloading %s", url)
    with get(cfg, url, stream=True, timeout=600) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("Content-Length", 0))
        done, next_report = 0, 0
        with tmp.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                fh.write(chunk)
                done += len(chunk)
                if total and done >= next_report:
                    log.info("  %5.1f%% of %.0f MB", 100 * done / total, total / 1e6)
                    next_report += total // 10
    if expected_md5:
        got = md5sum(tmp)
        if got != expected_md5:
            raise SystemExit(f"checksum mismatch for {dest.name}: {got} != {expected_md5}")
    tmp.replace(dest)


def main() -> None:
    cfg, _ = parse_args(__doc__.splitlines()[0])
    paths = Paths(cfg)
    tb = cfg["traitbank"]
    started = now_utc()

    record = get(cfg, f"{tb['zenodo_api']}/records/{tb['zenodo_record']}").json()
    files = {f["key"]: f for f in record.get("files", [])}
    if tb["file_name"] not in files:
        raise SystemExit(f"{tb['file_name']} not in Zenodo record; files: {sorted(files)}")
    entry = files[tb["file_name"]]
    checksum = entry.get("checksum", "")
    md5 = checksum.split(":", 1)[1] if checksum.startswith("md5:") else None
    dest = paths.traitbank_raw / tb["file_name"]
    download(cfg, entry["links"]["self"], dest, md5)

    with zipfile.ZipFile(dest) as zf:
        members = {}
        for info in zf.infolist():
            if info.is_dir():
                continue
            # Stream each member to its end: gives the real size (the zip lacks zip64
            # records, so traits.csv declares 1.9 GB instead of 6.2 GB) and checks its CRC.
            with open_member(zf, info) as fh:
                header = fh.readline().decode("utf-8", "replace").strip()
                size = len(header) + 1
                for block in iter(lambda: fh.read(1 << 24), b""):
                    size += len(block)
            members[info.filename] = {"bytes": size, "declared_bytes": info.file_size,
                                      "header": header}
            log.info("  %-40s %8.0f MB  %s", info.filename, size / 1e6, header[:100])

    terms_ok = False
    try:
        resp = get(cfg, tb["terms_yaml_url"])
        resp.raise_for_status()
        paths.traitbank_terms_yaml.write_bytes(resp.content)
        terms_ok = True
    except Exception as exc:
        log.warning("could not download EOL terms vocabulary: %s", exc)

    # Is there a newer version of the dump than the pinned one?
    latest = None
    try:
        latest_rec = get(cfg, f"{tb['zenodo_api']}/records/{tb['zenodo_record']}/versions/latest").json()
        latest = {"id": latest_rec.get("id"), "doi": latest_rec.get("doi"),
                  "version": latest_rec.get("metadata", {}).get("version"),
                  "publication_date": latest_rec.get("metadata", {}).get("publication_date")}
    except Exception as exc:
        log.warning("could not check for newer versions: %s", exc)

    meta = record.get("metadata", {})
    write_provenance(paths, "traitbank", {
        "name": meta.get("title"),
        "publisher": "Encyclopedia of Life (EOL)",
        "doi": record.get("doi"),
        "concept_doi": record.get("conceptdoi"),
        "version": meta.get("version"),
        "publication_date": meta.get("publication_date"),
        "license": (meta.get("license") or {}).get("id", "not specified; licenses vary per resource"),
        "file": tb["file_name"],
        "file_md5": md5,
        "file_bytes": entry.get("size"),
        "zip_members": members,
        "terms_vocabulary_url": tb["terms_yaml_url"] if terms_ok else None,
        "latest_version_on_zenodo": latest,
        "retrieved_at": started,
    })
    if latest and str(latest.get("id")) != str(tb["zenodo_record"]):
        log.warning("a newer TraitBank version exists on Zenodo: %s", latest)


if __name__ == "__main__":
    main()
