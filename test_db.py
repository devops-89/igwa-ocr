import os
from dotenv import load_dotenv
from pymongo import MongoClient

def main() -> None:
    """Run the manual connection diagnostic outside pytest collection."""
    load_dotenv()
    uri = os.getenv("MONGODB_URI")
    if not uri:
        print("MONGODB_URI is not configured.")
        return

    try:
        with MongoClient(uri, serverSelectionTimeoutMS=5000) as client:
            client.admin.command("ping")
            print("MongoDB connected successfully!")

            db = client["Igwa"]
            print("Database:", db.name)
            print("Collections:", db.list_collection_names())
    except Exception as exc:
        print("Connection failed:", type(exc).__name__)


if __name__ == "__main__":
    main()
