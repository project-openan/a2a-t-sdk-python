"""Negotiation decision subsystem of the OSS Agent.

Import ``ossagent.decision.decision_model`` directly when the model call is needed; the package
does not eagerly import it, so the client runtime can use the deterministic policy and provider
without constructing or loading an ADK model.
"""
