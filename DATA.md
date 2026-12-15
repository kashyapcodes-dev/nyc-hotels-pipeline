# Data in this repository

The MIT License in `LICENSE` covers the code only. Agency files are not committed: they
are downloaded at setup from their official sources into `data/reference/`, and stay under
their own terms. Run:

```sh
uv run python -I data/reference/vendor.py
```

The JFK AirTrain schedule is not distributed. It is a hand-made list whose terms are not
confirmed, so it is neither committed nor downloaded. To use JFK transit estimates, take the data
from the page it came from, the Port Authority's JFK AirTrain page
(<https://www.jfkairport.com/transportation/airtrain>), under that page's terms, and write it as
a GTFS directory at `data/reference/airtrain_jfk/` (`agency`, `stops`, `routes`, `trips`,
`stop_times`, `calendar`, `frequencies` and `feed_info` `.txt`). Without it everything else
works: the routing build skips that feed and its tests are skipped.

| Data | Source | Terms |
|---|---|---|
| MTA subway schedule (GTFS), including `transfers.txt` | Metropolitan Transportation Authority, downloaded from an MTA server and kept unmodified | MTA terms and conditions for data feeds |
| MTA Subway Stations | MTA, published on data.ny.gov (Open NY) | Open NY terms of use |
| 2020 Neighborhood Tabulation Areas | NYC Department of City Planning, via NYC Open Data | NYC Open Data terms of use |
| JFK AirTrain schedule (GTFS), in `airtrain_jfk/` | Not included: compile it yourself from the Port Authority of New York and New Jersey's JFK AirTrain page | The Port Authority page's terms |

This project is not licensed, approved or endorsed by the MTA, the State of New York,
the City of New York or the Port Authority of New York and New Jersey. Their names and data are used for identification only. No claim is
made that the data is accurate, complete or timely; it is provided as is, for
informational purposes.

`stop_routes.csv` is derived data made by this project from the unmodified MTA files.
It is not MTA data, and the MTA has not reviewed it.
