"""Indexer: walk a repo, extract symbols/imports/call sites, resolve, store."""

from graphreview.indexer.pipeline import index_repository

__all__ = ["index_repository"]
