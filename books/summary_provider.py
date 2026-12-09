"""Private worker subprocess: one bounded provider call, no database operations."""
import json
import os
import sys


def main():
    # A fresh process needs Django's model registry for gemini's imported schema
    # modules, but must never start the legacy database-backed scheduler.
    os.environ["BOOKFLOW_SUMMARY_PROVIDER_CHILD"] = "1"
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "bookflow_api.settings")
    try:
        import django
        django.setup()
        from .gemini import generate_summary_keypoints
        payload = json.loads(sys.stdin.read(4096))
        raw = generate_summary_keypoints(payload["title"], payload["author"])
        result = {"ok": True, "summary": raw}
    except Exception:
        # Provider exceptions can contain request details or credentials.
        result = {"ok": False}
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main()
