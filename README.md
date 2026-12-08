# Is It a Fish? Pipeline

Code and data for **"Is It a Fish? Evaluating Rule-Based Definitions of Fish Against Biological
Taxonomy Using Open Trait Data"** (Jakub Vsetecka, TU Wien, 2026).

The pipeline builds a labelled dataset of animals (fish, aquatic non-fish, land animals) from three
open sources and measures how well simple trait-based rules ("swims", "has a bony skeleton", "has
no eardrum", ...) recover the taxonomic fish label.

| Source | Used for | License |
|---|---|---|
| [Wikidata](https://www.wikidata.org) (SPARQL endpoint) | candidate species, QIDs, GBIF and EOL identifiers, English Wikipedia article | CC0 1.0 |
| [GBIF Backbone Taxonomy](https://doi.org/10.15468/39omei) (GBIF API) | accepted name, classification (ground truth), marine/freshwater/terrestrial flags | CC BY 4.0 |
| [EOL TraitBank "All trait data"](https://doi.org/10.5281/zenodo.13305577) (Zenodo) | trait records with their contributing resource | per resource, see `licenses/` |

The exact versions, retrieval dates and query checksums of a run are written to
`data/processed/provenance.json`.

## How to cite

Please cite the dataset (all versions) by its concept DOI:

> Vsetecka, J. (2026). *Is It a Fish? Labelled trait dataset and evaluation of rule-based fish
> definitions* [Data set]. TU Wien. https://doi.org/10.70124/6wfyq-mam70

and this code as: Vsetecka, J. (2026). *is-it-a-fish* [Software].
https://github.com/jakubvsetecka/is-it-a-fish (see also `CITATION.cff`). Please also cite the
sources listed below.

## Folder structure

```
is-it-a-fish/
├── README.md                   this file
├── CITATION.cff                how to cite this code
├── LICENSE                     MIT (code)
├── config.yaml                 all parameters (samples, filters, rules), profiles "full" and "dev"
├── requirements.txt
├── run_all.sh                  runs the five steps in order
├── licenses/
│   ├── README.md               how the license review works
│   └── traitbank_resources.csv license of each TraitBank resource, with evidence
├── scripts/
│   ├── common.py               config, paths, HTTP retries, provenance helpers
│   ├── fetch_wikidata.py       1. candidate species from Wikidata
│   ├── fetch_gbif.py           2. GBIF classification and habitat flags
│   ├── fetch_traitbank.py      3. TraitBank dump from Zenodo (checksum-verified)
│   ├── join.py                 4. link, label, extract and license-filter traits
│   └── evaluate.py             5. rule metrics, error lists, decision tree, figure
├── data/
│   ├── raw/                    downloads and API caches (not deposited, re-created by the scripts)
│   ├── interim/                analysis tables incl. restricted records (not deposited)
│   └── processed/              published dataset (see below)
└── results/                    analysis results (see below)
```

File names use lowercase `snake_case`; tables are UTF-8 CSV with a header row, `.` as decimal
separator, empty cells for missing values and `|` between several values in one cell.

## Outputs

**Dataset (`data/processed/`, CC BY 4.0)**

- `is_it_a_fish.csv`: one row per animal: Wikidata, GBIF and EOL identifiers and URIs, names,
  GBIF classification, the fish label `is_fish`, derived rule features (`feature_*`) and the most
  frequent traits as columns (`trait_*`).
- `traits_long.csv`: one row per trait record (direct or inherited), with predicate and value URIs,
  labels, units, contributing resource, its license and citation.
- `data_dictionary.csv`: every column of both tables with type, description, source and URI.
- `fish_label_taxa.csv`: every phylum/class/order in the sample and whether it counts as fish.
- `provenance.json`: source versions, retrieval dates, query checksums, software versions, counts.

Only trait records from resources marked `open` in `licenses/traitbank_resources.csv` are
published: CC0, CC BY, and resources without stated license, which EOL's licensing policy
declares free of re-use restrictions (see `licenses/README.md`). Records from other resources are used in the analysis (variant `all`) but stay in
`data/interim/`; anyone can re-create them from the public TraitBank dump with this code.

**Results (`results/`)**

- `rule_metrics.csv`: precision, recall, F1 and coverage per rule, overall and per sampling group,
  for three feature sets: all records (`all`), records attached directly to the species without
  traits inherited from ancestor taxa (`direct`), and published records only (`published`).
  `subset = decidable` scores each rule where it gives an answer; `subset = complete_cases` only
  where every trait it needs is known (sensitivity check for missing data).
- `feature_coverage.csv`: share of animals with each feature known, per feature set and group.
- `misclassified.csv`: the "false fish" and "missed fish" of every rule.
- `decision_tree_metrics.csv`, `decision_tree.txt`: shallow decision tree baseline (cross-validated).
- `figures/rule_precision_recall.png`.

## How the fish label is defined

"Fish" is not a clade. An animal is labelled `is_fish = True` if, in the GBIF Backbone, it belongs
to the phylum Chordata and is neither a tetrapod (Mammalia, Aves, Reptilia, Amphibia and the reptile
classes/orders GBIF uses) nor a non-vertebrate chordate (tunicates, lancelets). Ray-finned fish
have no class in the GBIF Backbone, which this definition handles. The exact lists are in
`config.yaml` (`fish_label`) and the result per taxon is in `fish_label_taxa.csv`.

## Rules and features

Features are derived from TraitBank records by matching trait and value labels (regular
expressions in `config.yaml`, `features`). A feature is `True` if a matching value exists, `False`
if the trait is present with other values only, and empty (unknown) if the trait is missing.

| Feature | TraitBank trait | True if the value is |
|---|---|---|
| `swims` | locomotion | swimming, undulatory, anguilliform, ... |
| `bony_skeleton` | mineralized skeleton / tissue contains | apatite, calcium phosphate |
| `has_eardrum` | auditory system | tympanic middle ear |
| `lives_in_water` | habitat | marine, freshwater, reef, pelagic, ... |

Rules R0-R5 combine these (see `config.yaml`, `rules`). A rule says "fish" if all conditions
hold, "not fish" if a known condition fails, and "unknown" otherwise; precision and recall are
computed over the animals where the rule is decidable, and `coverage` gives that share.
A "lays eggs" rule from the use case was dropped: TraitBank has no oviparity values for the
sampled animals.

**Known limitation: uneven trait coverage.** Traits are missing for some animals, and not at
random. In the 2026-12-06 run, `swims` is known for only 14% of fish but 80% of aquatic non-fish
and 92% of land animals, so rules using it are judged mostly on non-fish. Animals are not
filtered to complete trait sets (requiring `swims` would drop 86% of the fish); instead,
coverage is reported per group (`feature_coverage.csv`) and every rule is also scored on complete
cases only. The skeleton and eardrum features cover all groups (92-100%).

Many TraitBank records are attached to a higher taxon (e.g. a class) and inherited by every
species in it. Such records partly restate the taxonomy, so the `direct` variant shows how much
of a rule's success depends on them.

## How to reproduce

Requires Python 3.10+ and about 5 GB of free disk space (the TraitBank zip is ~600 MB and is
streamed, not unpacked). A full run takes roughly 30-60 minutes, mostly for the GBIF requests and
the TraitBank scan.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# optional: put a contact address into http.user_agent in config.yaml
./run_all.sh dev     # small sample (~180 animals) into data_dev/ and results_dev/
./run_all.sh full    # final run into data/ and results/
```

For the deposited version, run the pipeline from a commit of this folder, so that
`provenance.json` (`run.git_commit`) points to the exact code. Each step can also be run alone, e.g. `python scripts/evaluate.py --profile full`. API responses
are cached in `data/raw/`, so a rerun does not query GBIF again. Wikidata changes continuously, so a
fresh `fetch_wikidata.py` run can select slightly different species; the deposited
`data/processed/` files are the reference.

## Licenses

- Code: MIT (`LICENSE`).
- Data in `data/processed/` and `results/`: CC BY 4.0. Please cite this dataset and the sources:
  Wikidata (CC0), GBIF Secretariat: GBIF Backbone Taxonomy (CC BY 4.0), and the EOL TraitBank
  resources listed in `traits_long.csv` (`resource_name`, `citation`).
