import os
from pathlib import Path

import uvicorn

from ledger.main import create_app


clock_path = Path(os.environ["LEDGER_TEST_CLOCK_FILE"])


def clock() -> int:
    return int(clock_path.read_text(encoding="utf-8").strip())


app = create_app(os.environ.get("LEDGER_DB_PATH", "ledger.db"), clock)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
