"""Angela's local tool gateway."""
__all__ = ["GatewaySession"]


def __getattr__(name):
    if name == "GatewaySession":
        from .server import GatewaySession
        return GatewaySession
    raise AttributeError(name)
