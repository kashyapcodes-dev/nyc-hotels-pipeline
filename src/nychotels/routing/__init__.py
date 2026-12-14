"""Local routing engines for airport access (spec 16): OpenTripPlanner (transit) and OSRM (car),
pure response parsing and formatting, and the feed rules of the graph build. Sits in the
`sources` layer (imports `domain` only). Engines run on the owner's machine at 127.0.0.1, so
these calls are not third-party fetches and do not use `sources/fetcher.py`.
"""
