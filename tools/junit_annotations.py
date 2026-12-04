#!/usr/bin/env python3
"""Turn a pytest JUnit XML report into GitHub Actions error annotations.

Job logs need an authenticated API call to read; check-run annotations do not.
Printing one `::error` line per failed test makes a red CI run explain itself
to anyone who can see the repository.

    tools/junit_annotations.py report.xml
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET


def _clean(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "").replace("\n", "%0A")


def main(path: str) -> int:
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        print(f"::error title=no test report::{_clean(str(exc))}")
        return 0
    n = 0
    for case in root.iter("testcase"):
        for kind in ("failure", "error"):
            node = case.find(kind)
            if node is None:
                continue
            n += 1
            if n > 40:
                break
            name = f"{case.get('classname')}.{case.get('name')}"
            message = (node.get("message") or "")[:300]
            detail = (node.text or "").strip().splitlines()[-6:]
            print(f"::error title={_clean(kind + ': ' + name)}::"
                  f"{_clean(message + chr(10) + chr(10).join(detail))[:1800]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "report.xml"))
