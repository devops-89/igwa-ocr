"""
IGWA Case Diary - Public Tunnel Runner (Ngrok & Cloudflare Quick Tunnel)
------------------------------------------------------------------------
Exposes the local FastAPI server to a public HTTPS URL so that the frontend / mobile
team can integrate and test APIs immediately for demos.

Usage:
  # Option 1: Automatic (uses Ngrok if NGROK_AUTHTOKEN is set in .env, otherwise Cloudflare tunnel)
  python run_tunnel.py

  # Option 2: Force ngrok with token
  NGROK_AUTHTOKEN=your_token python run_tunnel.py --provider ngrok

  # Option 3: Force cloudflare (zero signup, instant https://*.trycloudflare.com)
  python run_tunnel.py --provider cloudflare
"""

import os
import sys
import time
import shutil
import argparse
import subprocess
import threading
import uvicorn

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

PORT = int(os.environ.get("PORT", "8000"))
HOST = os.environ.get("HOST", "127.0.0.1")


def start_server_in_thread():
    """Runs uvicorn in a separate daemon thread."""
    config = uvicorn.Config("igwa_diary.api:app", host="127.0.0.1", port=PORT, log_level="warning")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    time.sleep(1.5)
    return server


def run_ngrok(custom_domain: str = None):
    """Starts ngrok tunnel using pyngrok with optional static domain."""
    try:
        from pyngrok import ngrok
    except ImportError:
        print("❌ pyngrok not installed. Run: pip install pyngrok")
        return None

    token = os.environ.get("NGROK_AUTHTOKEN")
    if token:
        try:
            ngrok.set_auth_token(token)
        except Exception:
            pass

    domain = custom_domain or os.environ.get("NGROK_DOMAIN")
    if domain:
        clean_domain = domain.replace("https://", "").replace("http://", "").split("/")[0]
        try:
            print(f"🎯 Requesting custom ngrok domain: {clean_domain}")
            tunnel = ngrok.connect(PORT, "http", url=clean_domain)
            return tunnel.public_url
        except Exception as e:
            print(f"⚠️ Custom ngrok domain '{clean_domain}' is not assigned to this account ({e}).\n🔄 Falling back to your account's assigned ngrok domain...")

    try:
        tunnel = ngrok.connect(PORT, "http")
        return tunnel.public_url
    except Exception as e:
        print(f"⚠️ Ngrok error: {e}")
        return None


def run_cloudflare():
    """Starts a free Cloudflare Quick Tunnel (no account required)."""
    cf_bin = shutil.which("cloudflared") or "/opt/homebrew/bin/cloudflared"
    if not os.path.exists(cf_bin):
        print("❌ cloudflared binary not found.")
        return None, None

    cmd = [cf_bin, "tunnel", "--url", f"http://127.0.0.1:{PORT}"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    public_url = None
    start_time = time.time()
    # Read stderr where cloudflared logs the tunnel URL
    while time.time() - start_time < 15:
        line = proc.stderr.readline()
        if not line:
            time.sleep(0.2)
            continue
        if "trycloudflare.com" in line:
            for part in line.split():
                if part.startswith("https://") and "trycloudflare.com" in part:
                    public_url = part.strip()
                    break
            if public_url:
                break

    return public_url, proc


def print_banner(public_url: str, provider_name: str):
    print("\n" + "=" * 70)
    print(f"🚀 IGWA POLICE CASE DIARY API IS LIVE VIA {provider_name.upper()}!")
    print("=" * 70)
    print(f"\n🌐 Public Base URL:     {public_url}")
    print(f"📖 Swagger Docs:       {public_url}/docs")
    print(f"⚡ Health Check:       {public_url}/python")
    print("\n" + "-" * 70)
    print("📌 API ENDPOINTS FOR FRONTEND & MOBILE APP TEAM:")
    print("-" * 70)
    print(f"1. Process FIR OCR Metadata Payload (Primary Flow):")
    print(f"   POST {public_url}/python/api/process-fir-payload")
    print(f"   Payload: {{fir Number, Police station, District, Case type, ...}}")
    print(f"\n2. Download Form 120A Case Diary PDF (Flutter App):")
    print(f"   GET  {public_url}/python/api/download-pdf/{{diary_id}}")
    print(f"\n3. List Diaries for a Case:")
    print(f"   GET  {public_url}/python/api/case/{{case_id}}/diaries")
    print("\n" + "=" * 70)
    print("Press Ctrl+C to stop the tunnel and server.\n")



def main():
    parser = argparse.ArgumentParser(description="Expose IGWA Case Diary API publicly.")
    parser.add_argument("--provider", choices=["auto", "ngrok", "cloudflare"], default="auto",
                        help="Tunnel provider: ngrok or cloudflare (default: auto)")
    parser.add_argument("--domain", default=None,
                        help="Static domain for ngrok (e.g. rebirth-equator-esophagus.ngrok-free.dev)")
    args = parser.parse_args()

    print(f"⚙️ Starting local IGWA Case Diary server on port {PORT}...")
    start_server_in_thread()

    token = os.environ.get("NGROK_AUTHTOKEN")
    provider = args.provider
    if provider == "auto":
        provider = "ngrok" if token else "cloudflare"

    public_url = None
    cf_proc = None

    if provider == "ngrok":
        print("🔗 Connecting via ngrok...")
        public_url = run_ngrok(custom_domain=args.domain)
        if not public_url:
            print("⚠️ Ngrok connection failed (maybe token is missing). Falling back to Cloudflare tunnel...")
            public_url, cf_proc = run_cloudflare()
            provider = "cloudflare"
    else:
        print("🔗 Connecting via Cloudflare Quick Tunnel (no token required)...")
        public_url, cf_proc = run_cloudflare()

    if not public_url:
        print("❌ Could not establish a public tunnel. Check network connection or logs.")
        sys.exit(1)

    print_banner(public_url, provider)

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n🛑 Shutting down tunnel and server...")
        if cf_proc:
            cf_proc.terminate()
        sys.exit(0)


if __name__ == "__main__":
    main()
