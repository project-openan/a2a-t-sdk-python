"""The A2A-T client: turn loops over both profiles and the A2A-T negotiation semantics.

A2A-T is the A2A profile that carries a Task-T and a Negotiation-T, so ``flow`` hosts the turn
loops of both the A2A-T and the plain A2A request, while ``protocol`` holds the vendor frame
decoding and the proposal-to-decision vocabulary.
"""
