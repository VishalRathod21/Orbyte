"""LLM gateway module (M2; ADR-0019, ADR-0020, ADR-0021).

Step 2 provides the operator side of configuration: parsing and validating the model catalog and
the platform budget from local files (offline, standard library only), loading them as immutable
database versions and activating a version, all with migration credentials only. PostgreSQL stays
the only authority for admission and accounting (ADR-0020); nothing here computes a budget.
"""
