"""The event system (item 7, design section 8): what starts the agents.

Sources put events into one queue in the ops store: the webhook receiver
(GitHub deliveries, signature checked), the poller (the fallback when webhooks
don't arrive) and timers. The dispatcher takes them in priority order and
starts the agent each one is for, passing only the event's facts and its
correlation ID. It holds no keys: each agent loads its own.
"""
