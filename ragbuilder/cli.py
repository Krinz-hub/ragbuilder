"""CLI entrypoint for RAG Builder (`ragbuilder`)."""
import argparse, os, webbrowser, threading
import uvicorn
from . import __version__

def main():
    p = argparse.ArgumentParser(prog="ragbuilder", description="100% local Website-to-Chatbot RAG Builder")
    p.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"), help="Bind host (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000")), help="Bind port (default: 8000)")
    p.add_argument("--rags-dir", default=None, help="Directory for per-site .db and _pages.jsonl files")
    p.add_argument("--reload", action="store_true", help="Enable auto-reload for development")
    p.add_argument("--open", action="store_true", help="Open browser tab after startup")
    p.add_argument("--version", action="version", version=f"ragbuilder {__version__}")
    args = p.parse_args()
    if args.rags_dir:
        os.environ["RAGS_DIR"] = os.path.abspath(args.rags_dir)
    if args.open:
        threading.Timer(1.5, lambda: webbrowser.open(f"http://{args.host}:{args.port}")).start()
    uvicorn.run("ragbuilder.app:app", host=args.host, port=args.port, reload=args.reload)

if __name__ == "__main__":
    main()
