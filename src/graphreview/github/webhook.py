"""GitHub webhook receiver — STUB, not implemented.

Planned behaviour (docs/architecture.md, section 4):

- Receive `pull_request` webhook events (opened / synchronize / reopened).
- Verify the webhook signature against the app secret.
- Enqueue a review job for the orchestrator and post its findings as PR
  review comments using a GitHub App identity.

Nothing here works yet.
"""

from __future__ import annotations


def handle_webhook(payload: dict, signature: str | None) -> None:
    """Handle one GitHub webhook delivery. NOT IMPLEMENTED."""
    raise NotImplementedError(
        "GitHub webhook integration is not implemented yet — see docs/architecture.md"
    )
