"""The intent slice of the client.

The operator request enters through a business system, is read into business fields for display
and approval, and never replaces the text the SDK uses to build the Task-T. This slice owns the
intent vocabulary, its port, the ADK adapter and the runtime glue that merges the reading into a
run.
"""
