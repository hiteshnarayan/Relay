"""The support-triage workflow definition: an ordered list of named steps.

The engine is workload-agnostic. It only knows about steps and their order.
Swapping this list is how you'd run a different multi-step LLM workflow.
"""

# Ordered step names. Each is executed by llm.invoke(name, ctx) and its output is
# added to the shared context under that name for downstream steps to read.
STEPS: list[str] = ["parse", "classify", "summarize", "validate"]
