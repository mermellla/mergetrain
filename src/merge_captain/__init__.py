"""Merge Captain: on-demand, agent-driven integration orchestration on mergetrain.

Merge Captain plans and admits changes; mergetrain remains the deterministic
engine for queueing, validation, publication and recovery. This package talks
to the engine only through its versioned CLI contract.
"""

__version__ = "0.1.0"

# Version of the JSON documents this package emits (plans, records, reports).
SCHEMA_VERSION = 1
