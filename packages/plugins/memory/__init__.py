"""SENNMEM two-layer associative memory plugin."""


def create_memory_backend(project_root):
    """Create a backend for the configured private dialog store and graph libraries."""
    from .backend import AssociativeMemory

    return AssociativeMemory.from_env(project_root)
