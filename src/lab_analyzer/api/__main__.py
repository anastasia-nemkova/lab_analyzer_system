import os

import uvicorn

from lab_analyzer.api.app import create_app
from lab_analyzer.api.settings import Settings


def main() -> None:
    uvicorn.run(
        create_app(Settings.from_env()),
        host=os.environ.get("LAB_HOST", "127.0.0.1"),
        port=int(os.environ.get("LAB_PORT", "8000")),
    )


if __name__ == "__main__":
    main()
