#!/usr/bin/env python3
"""Write (or with --check, verify) api/openapi.yaml, generated from the FastAPI app.

  uv run python scripts/gen_openapi.py          # regenerate
  uv run python scripts/gen_openapi.py --check  # exit 1 if the committed file is stale
"""
import argparse
import difflib
import pathlib
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "api" / "openapi.yaml"
sys.path.insert(0, str(ROOT))

from parsers import set_allowed_hosts  # noqa: E402
from server import create_app  # noqa: E402


def render() -> str:
    try:
        spec = create_app().openapi()
    finally:
        set_allowed_hosts(None)  # create_app turns the SSRF allowlist on process-wide
    return yaml.safe_dump(spec, sort_keys=False, allow_unicode=True, width=100)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="fail if api/openapi.yaml is not up to date")
    args = ap.parse_args()
    text = render()
    if args.check:
        current = OUTPUT.read_text() if OUTPUT.exists() else ""
        if current == text:
            return 0
        sys.stderr.writelines(difflib.unified_diff(
            current.splitlines(True), text.splitlines(True), "api/openapi.yaml (committed)", "generated"))
        print("\napi/openapi.yaml is out of date; run: uv run python scripts/gen_openapi.py", file=sys.stderr)
        return 1
    OUTPUT.write_text(text)
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
