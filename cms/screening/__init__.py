"""LLM-assisted document screening.

The agent reads an applicant's uploaded intermediate (HSSC) certificate and
proposes actions as tool calls. It never changes an application itself: every
proposed call goes through policy.check_calls(), a deterministic set of rules,
and only the policy decides what happens. The principle is that the model can
raise doubts (which a person then checks) but cannot grant anything.
"""
