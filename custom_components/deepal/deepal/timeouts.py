"""Shared timeout bounds for the Deepal clients.

The HTTP bound is fixed by the error taxonomy: every gateway request, on both
platforms, is limited to the same 30 seconds and callers cannot override it.
MQTT exchanges and wake waits define their own bounds and never derive them
from this value.
"""

HTTP_TIMEOUT_SECONDS = 30.0
