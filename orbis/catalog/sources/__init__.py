"""
One module per price source. Each turns the raw bytes a collector fetched into
price records, deterministically: the same bytes always give the same records,
so a run that pinned a snapshot can be regenerated exactly.

  parse(raw: bytes, *, snapshot_id: str, retrieved_at: datetime) -> list[record]
  PARSER_VERSION    bumped whenever parse's output for the same bytes changes

Collecting (the network side) lives in orbis.catalog.collect.
"""
