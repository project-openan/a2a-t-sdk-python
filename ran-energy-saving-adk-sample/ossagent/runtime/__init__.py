"""Runtime of the OSS Agent.

The runtime owns the deterministic protocol side of a client run: the A2A/A2A-T flow, the NMS
transport, discovery, the run/service layer and the client store. It asks the decision subsystem
for a negotiation decision and never lets a model own a performative, a round or a Task state.
"""
