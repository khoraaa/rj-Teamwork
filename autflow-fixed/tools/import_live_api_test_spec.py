#!/usr/bin/env python
"""Import the small live-API SDD, decompose it, and plan a draft workflow."""

import argparse
import json
import os
import urllib.error
import urllib.request


HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE = os.path.join(HERE, "fixtures", "live-api-test-sdd.md")


def request(base, path, body=None, timeout=30):
    raw = (json.dumps(body, ensure_ascii=False).encode("utf-8")
           if body is not None else None)
    req = urllib.request.Request(
        base.rstrip("/") + path,
        data=raw,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST" if raw is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError("HTTP %s: %s" % (exc.code, detail)) from exc


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8010")
    args = parser.parse_args()

    print("[1/4] Checking AutoFlow service...")
    health = request(args.base, "/api/health", timeout=5)
    if not health.get("ok"):
        raise RuntimeError("AutoFlow service is not ready")

    print("[2/4] Parsing the design specification...")
    with open(FIXTURE, encoding="utf-8") as stream:
        text = stream.read()
    parsed = request(args.base, "/api/specs/import", {
        "name": "TaskFlow Mini - Live API Acceptance",
        "text": text,
    })
    if not parsed.get("ok"):
        raise RuntimeError("Specification parse failed: %s" % parsed.get("message"))

    print("[3/4] Saving the specification and decomposing tasks...")
    spec = parsed.get("spec") or {}
    saved = request(args.base, "/api/specs", {
        "name": spec.get("name"),
        "summary": spec.get("summary"),
        "body": spec.get("body"),
        "modules": spec.get("modules") or [],
        "constraints": spec.get("constraints") or [],
    })
    spec_id = (saved.get("spec") or {}).get("id")
    if not saved.get("ok") or not spec_id:
        raise RuntimeError("Specification save failed: %s" % saved.get("message"))
    decomposed = request(args.base, "/api/specs/%s/decompose" % spec_id, {})
    if not decomposed.get("ok"):
        raise RuntimeError("Task decomposition failed: %s" % decomposed.get("message"))

    print("[4/4] Planning the workflow draft...")
    planned = request(args.base, "/api/specs/%s/plan" % spec_id,
                      {"template": "default"})
    if not planned.get("ok"):
        raise RuntimeError("Workflow planning failed: %s" % planned.get("message"))

    print()
    print("Import completed successfully")
    print("Specification ID: %s" % spec_id)
    print("Modules: %d" % len(spec.get("modules") or []))
    print("Tasks: %d" % len(decomposed.get("tasks") or []))
    print("Next: refresh the browser, inspect the canvas, and click Start.")


if __name__ == "__main__":
    main()

