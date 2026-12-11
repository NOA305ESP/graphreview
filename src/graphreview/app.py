"""FastAPI service — STUB, not implemented.

Planned behaviour (docs/architecture.md, section 5): a FastAPI app hosting
the GitHub webhook receiver and a read-only graph query API. The Dockerfile
and docker-compose.yml in the repo root describe how it will be packaged.

Nothing here works yet; create_app() raises NotImplementedError.
"""

from __future__ import annotations


def create_app():
    """Build the FastAPI application. NOT IMPLEMENTED."""
    raise NotImplementedError(
        "the GraphReview service is not implemented yet — see docs/architecture.md"
    )
