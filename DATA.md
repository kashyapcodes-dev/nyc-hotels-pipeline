# Data in this repository

The MIT License in `LICENSE` covers the code only. Agency files are not committed: they
are downloaded at setup from their official sources into `data/reference/`, and stay under
their own terms. Run:

```sh
uv run python -I data/reference/vendor.py
```

The one committed list, `data/reference/airtrain_jfk/`, is this project's own compilation.

| Data | Source | Terms |
|---|---|---|
| MTA subway schedule (GTFS), including `transfers.txt` | Metropolitan Transportation Authority, downloaded from an MTA server and kept unmodified | MTA terms and conditions for data feeds |
| MTA Subway Stations | MTA, published on data.ny.gov (Open NY) | Open NY terms of use |
| 2020 Neighborhood Tabulation Areas | NYC Department of City Planning, via NYC Open Data | NYC Open Data terms of use |
| JFK AirTrain schedule (GTFS), in `airtrain_jfk/` | This project's own compilation, made by hand from the Port Authority of New York and New Jersey's JFK AirTrain page; run times are this project's estimates | Port Authority page terms not confirmed |

This project is not licensed, approved or endorsed by the MTA, the State of New York,
the City of New York or the Port Authority of New York and New Jersey. Their names and data are used for identification only. No claim is
made that the data is accurate, complete or timely; it is provided as is, for
informational purposes.

`stop_routes.csv` is derived data made by this project from the unmodified MTA files.
It is not MTA data, and the MTA has not reviewed it.
