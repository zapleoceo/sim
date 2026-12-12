# Smaller structured replies

The existing Broker adapter inlines references for provider compatibility. Photo and
video each repeated the entire nested generation specification, even though their
object constraints differ only by the required action tag. Only the schema handed to
the reply model folds these two disjoint alternatives into an enum. The runtime
Pydantic models still validate the separate tags. Video notes remain separate:
they do not take captions. Future unequal shape or guidance disables the optimization.

The regression compares complete Broker payloads, expands the enum back into both tags
and requires the old structure, including every required field, in the same order.
Only the two common-language descriptions are combined. This does not truncate chat,
move prompts, store answers or change models, budgets or routes. Smaller serialized
schema is not itself proof of billed savings, live cache hits or latency improvement.
