"""Opportunity detection engine (specification sections 3 and 6.4).

* ``book_math``: VWAP fills on one book side;
* ``constraints``: market amount steps and minimums;
* ``economics``: profit net of fees at a given size, maximum profitable size;
* ``evaluate``: one ordered pair of exchanges (buy on A, sell on B) at the reference size;
* ``lifecycle``: start, peak and end of one opportunity (``[threshold : max]`` + duration);
* ``detector``: the event-driven engine over the book store;
* ``types``: result and event types consumed by alerts and storage.
"""
