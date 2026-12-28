# Reference dataset attribution

## World Bank Country API snapshot

- Datasets: `worldbank_countries_raw` (raw JSON) and
  `worldbank_countries_normalized` (normalized CSV)
- Source: World Bank Country API
  <https://api.worldbank.org/v2/country?format=json&per_page=500>
- Publisher: World Bank
- License: Creative Commons Attribution 4.0 International (CC BY 4.0)
  <https://creativecommons.org/licenses/by/4.0/>
- Attribution: World Bank
- Snapshot version: `2026-12-28`
- Published date (API Last-Modified): `2026-12-27`
- Retrieved at: `2026-12-28T12:03:19Z`

See `nooshare_core/reference/manifest.json` for sizes, row counts and SHA-256
checksums. The normalized CSV is deterministically derived from the raw JSON
snapshot by selecting the documented columns and trimming region labels.
