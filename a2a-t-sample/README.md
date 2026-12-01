# a2a-t-sample

`a2a-t-sample` is the sample case collection of the A2A-T Python SDK, organized as one independent directory per case, with runnable client and server entry points.

The current samples run a real A2A `HTTP+JSON/REST` chain based on the official Python A2A SDK (`a2a-sdk`):
- the `a2a-t-sdk` client only generates structured prompts
- the `a2a-t-sdk` server only validates structured prompts

See the repository root [`README.md`](../README.md) for setup and how to run.

## Case List

| Directory | Description |
| --- | --- |
| [fault-management/](fault-management/) | Event subscription sample — stream Incident notifications |
| [negotiation/](negotiation/) | Negotiation closed-loop sample — offline propose → accept round trips |
| [observability-sample/](observability-sample/) | Observability sample — traces, metrics and logs for every scenario, with an optional Langfuse backend |
| [ran-energy-saving/](ran-energy-saving/) | RAN energy saving integration sample — ADK client agent over A2A-T Task-T + Negotiation-T and standard A2A, against a real vendor NMS or the local reference RAN server; Web UI, A2A gateway and a catalog-driven `/tester` acceptance console |
