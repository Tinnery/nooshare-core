"""Market anomaly discovery (data access delegated to Warehouse repositories)."""

from .discovery import discover_anomalies, load_candidate_events, persist_candidate_events

__all__ = ["discover_anomalies", "load_candidate_events", "persist_candidate_events"]
