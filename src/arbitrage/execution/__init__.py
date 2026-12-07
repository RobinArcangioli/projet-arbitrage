"""Phase 2: real execution on one link (docs/PHASE2_ROADMAP.md, docs/DECISIONS.md D35 to
D38).

The only package that uses private API keys (``credentials``) and, from milestone 2.3,
sends orders, in ``app.mode`` ``live`` only. Milestone 2.2 provides read access to the
accounts (``accounts``) and the account check (``python -m arbitrage.execution check``).
"""
