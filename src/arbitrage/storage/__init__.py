"""History in PostgreSQL (specification section 6.6).

* ``migrations/``: versioned SQL schema, applied at startup by ``migrate``;
* ``records``: rows built from engine and connector events;
* ``writer``: background writer, never blocking the engine; survives database outages;
* ``sampler``: net spread of every pair at ``storage.spread_sample_hz``.
"""
