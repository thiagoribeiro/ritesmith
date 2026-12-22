"""Regenerate every live lua_script artifact as luau_script (see ritesmith/core/lua_port.py).

Needs the same environment as the API (RITESMITH_DATABASE_URL, OPENAI_API_KEY) and
the lunardyson package.

    python scripts/port_lua_artifacts.py --dry-run     # list what would be ported
    python scripts/port_lua_artifacts.py [--limit N]   # port, one artifact at a time
"""

import argparse
import asyncio
import json
import sys


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    from ritesmith.config import get_settings
    from ritesmith.core.lua_port import port_lua_artifacts
    from ritesmith.llm.openai_provider import OpenAIProvider
    from ritesmith.storage.postgres import AsyncSessionLocal

    settings = get_settings()
    llm = OpenAIProvider(settings)
    try:
        async with AsyncSessionLocal() as db:
            report = await port_lua_artifacts(
                db, llm, settings, dry_run=args.dry_run, limit=args.limit
            )
    finally:
        await llm.close()
    print(json.dumps(report.__dict__, indent=2))
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
