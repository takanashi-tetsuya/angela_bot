"""Local command line for Angela Autonomous Agent."""
import asyncio
import json
import sys

from .commands import parse
from .ipc import request


def unit():
    from .service import unit_text
    print(unit_text(), end="")


def main(argv=None):
    try:
        op, args = parse(sys.argv[1:] if argv is None else argv)
        if op == "serve":
            from .service import serve
            asyncio.run(serve(**args))
        elif op == "unit":
            unit()
        else:
            print(json.dumps(asyncio.run(request(op, **args)), indent=2, ensure_ascii=False))
    except (ValueError, OSError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
