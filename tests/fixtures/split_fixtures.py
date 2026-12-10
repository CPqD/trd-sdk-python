"""Write the v3 responses printed by the monorepo API test
(`apps/transcription-api/tests/api/test_sdk_fixtures.py`, UPDATE_SDK_FIXTURES=1) as one
file per scenario in `tests/fixtures/v3/`.

Usage: python tests/fixtures/split_fixtures.py < pytest-output.txt
"""

import json
import sys
from pathlib import Path

# markers printed by the monorepo test
START, END = "SDK-FIXTURES-INICIO", "SDK-FIXTURES-FIM"
TARGET = Path(__file__).parent / "v3"


def main() -> None:
    text = sys.stdin.read()
    block = text.split(START, 1)[1].split(END, 1)[0]
    fixtures = json.loads(block)
    TARGET.mkdir(exist_ok=True)
    for name, response in sorted(fixtures.items()):
        path = TARGET / f"{name}.json"
        path.write_text(
            json.dumps(response, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    print(f"{len(fixtures)} responses in {TARGET}")


if __name__ == "__main__":
    main()
