# India · DFPD sugar production

Reconstruct India’s monthly sugar production as it appeared in successive bulletins. Review coverage and acquisition flags before using a vintage.

**Energy and biofuels** · Python 3.11 · [Portfolio index](https://github.com/pedronipalhares/br-slaughter-ibge-extractor/tree/portfolio)

> **Download verified** · The live run produced 3 local file(s) and passed the runner’s output checks. This confirms retrieval at test time. It does not establish that every historical period is complete.

## Data and method

**Source** — `dfpd.gov.in`

1. [in_dfpd_sugar_production](extractors/in_dfpd_sugar_production.py) → `IN_DFPD_SUGAR_PRODUCTION_ACQUISITION_STATUS.csv`, `IN_DFPD_SUGAR_PRODUCTION_COVERAGE.csv`, `IN_DFPD_SUGAR_PRODUCTION_MONTHLY_VINTAGES.csv`.

**Implementation guide** — [`load_bulletin_manifest()`](extractors/in_dfpd_sugar_production.py#L118) · [`parse_archive_links()`](extractors/in_dfpd_sugar_production.py#L159) · [`parse_report_links()`](extractors/in_dfpd_sugar_production.py#L179) · [`fetch_report_bulletin_links()`](extractors/in_dfpd_sugar_production.py#L209) · [`parse_archive_metadata_months()`](extractors/in_dfpd_sugar_production.py#L225) · [`validate_monthly()`](extractors/in_dfpd_sugar_production.py#L467) · [`build_coverage()`](extractors/in_dfpd_sugar_production.py#L526)

## Installation

Use an isolated environment. The commands below use macOS or Linux.

```sh
git clone https://github.com/pedronipalhares/in-dfpd-sugar-production-extractor.git
cd in-dfpd-sugar-production-extractor
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

## Access and configuration

The code does not require an API key. Access remains subject to the source provider’s terms and availability.

## Run and verify

```sh
python -m unittest -v
python run.py --check
python run.py
```

The tests load the source modules with outbound connections disabled and check local file writes, empty results, path containment and log redaction. The second command prints the [execution plan](source.json) without downloading data. The final command runs the pipeline.

## Outputs

Look under `datasets/`. The runner checks for populated files and reports how many were written during this run. A prior file can remain available when the source has no update. Check observation dates before using it.

| File or pattern | Fields and units |
| --- | --- |
| `IN_DFPD_SUGAR_PRODUCTION_ACQUISITION_STATUS.csv` | `attempted_at_utc`, `status`, `error`, `failure_stage`, `publication_month`, `publication_age_days`, `publication_status`, `source_url`, `source_file_name`, `acquisition_method`, `manifest_id`, `source_sha256`, `parsed_rows`, `parsed_seasons` and 4 more |
| `IN_DFPD_SUGAR_PRODUCTION_COVERAGE.csv` | `calendar_year`, `attempted_bulletin_months`, `attempt_count`, `successful_attempts`, `failed_attempts`, `dataset_bulletins`, `first_bulletin_month`, `latest_bulletin_month`, `production_month_count`, `first_production_month`, `latest_production_month`, `missing_attempted_bulletins`, `missing_bulletin_months`, `latest_acquisition_status` and 4 more |
| `IN_DFPD_SUGAR_PRODUCTION_MONTHLY_VINTAGES.csv` | `season`, `season_start_year`, `season_month`, `production_month`, `as_of_date`, `sugar_production_incremental_lakh_t`, `sugar_production_incremental_mt`, `sugar_production_cumulative_lakh_t`, `sugar_production_cumulative_mt`, `official_reported_total_lakh_t`, `official_reported_total_mt`, `is_provisional`, `bulletin_month`, `bulletin_date` and 7 more |

## Inspect a result

Run this from the repository root after a successful refresh.

```python
from pathlib import Path

import pandas as pd

files = sorted(Path("datasets").glob("IN_DFPD_SUGAR_PRODUCTION_MONTHLY_VINTAGES.csv"))
if not files:
    raise FileNotFoundError("Check the download summary and available products.")
frame = pd.read_csv(files[0], low_memory=False)
print(files[0].name, frame.shape)
print(frame.columns.tolist())
print(frame.tail(5).to_string(index=False))
```

## Troubleshooting and reproducibility

- **Access error** — Check the provider’s availability and your access rights. For HTTP 429, wait before retrying. Keep certificate verification enabled.
- **Empty or changed output** — Compare the source release with the expected fields above. Review the parser before filling gaps or treating missing values as zero.
- **Revision history** — Archive dated copies outside Git and record the retrieval date and source release. Re-running the same query can revise prior periods.

The repository tracks code and declared reference files. Credentials, local inputs, downloaded data, logs and virtual environments stay out of Git. Review the original provider’s terms before sharing derived data.
