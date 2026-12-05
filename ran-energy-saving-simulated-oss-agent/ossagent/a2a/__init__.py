"""The A2A / A2A-T client slices.

``a2a_client`` speaks the wire (SDK client, discovery, transports, wire log);
``a2at_client`` owns the turn loops and the A2A-T negotiation semantics; ``webhook`` receives the
inbound pushes of the vendor.
"""
