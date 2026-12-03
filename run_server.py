"""
Entrypoint to run the IGWA Case Diary REST API and Web Dashboard.
"""

import uvicorn
import os
import sys

# Load environment variables from .env if available
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

def main():
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    
    print(f"🚀 Starting IGWA Police Case Diary API on http://{host}:{port}")
    print(f"📱 Interactive Web Dashboard: http://{host}:{port}/app")
    print(f"📖 OpenAPI Swagger Docs: http://{host}:{port}/docs")
    
    uvicorn.run("igwa_diary.api:app", host=host, port=port, reload=False)

if __name__ == "__main__":
    main()

