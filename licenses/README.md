# License review of EOL TraitBank resources

TraitBank aggregates trait records from many contributing resources, each under its own terms.
The dump on Zenodo has no license of its own ("not specified"), and its `metadata.csv` carries no
license per record. `traitbank_resources.csv` records the license of each resource that matters
for this dataset, with the evidence used (checked 2026-12-06; eol.org resource pages are behind a
bot check and opendata.eol.org no longer resolves, so archived copies of the EOL open data
portal were used).

Eleven resources compiled by EOL from the literature (392, 499, 754, 930, 970, 971, 972, 973,
979, 981, 1125) state
no license. EOL's licensing policy (https://media.eol.org/info/eol_licensing_policy) says: "If
there is no re-use information associated with an item (e.g. individual data records in the data
tab), then there are no re-use restrictions on this content." They are therefore treated as open
and published with attribution (resource and citation per record in `traits_long.csv`). The
records are factual statements, and only a small extract of TraitBank is published.

`status` decides what `join.py` publishes:

| status | meaning | published? |
|---|---|---|
| open | CC0, CC BY, or no re-use restrictions per EOL policy | yes (attribution kept in `traits_long.csv`: resource, citation) |
| sharealike | CC BY-SA | only if `licenses.publish_sharealike: true` (output must then be CC BY-SA) |
| restricted | non-commercial or no redistribution | no |
| unreviewed | not in this file | no |

Records that are not published are still used in the analysis (variant `all`); they stay in
`data/interim/` and can be re-created from the public TraitBank dump with this code.
`data/interim/traitbank_resource_summary.csv` lists every resource in a run, largest first,
to extend this review.
