"""One-time import:  python migrate.py "C:\\path\\to\\Stickers"

Uses DATABASE_URL from the environment or .streamlit/secrets.toml."""
import sys

from db import database_url, make_sessions
from services import import_folder

if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    print("Database:", database_url().split("@")[-1])
    result = import_folder(make_sessions(), sys.argv[1])
    print(f"Albums: {result['albums']}; saved pages imported: {result['pages']}")
    for line in result["failed"]:
        print("Skipped", line)
