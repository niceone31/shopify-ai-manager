"""
Flask backend for the Shopify AI Store Manager.

  GET  /                 the web UI
  GET  /api/status       is the store connected? (shop name, currency, parser mode)
  POST /api/plan         {prompt, product_id?} -> parsed intent + preview (nothing is written yet).
                         If several products match, returns {choose: true, candidates: [...]};
                         the UI then calls again with the chosen product_id.
  POST /api/execute      {plan_id} (JSON), or multipart with plan_id + images[] (first = cover) -> performs the change
  POST /api/cancel       {plan_id}
  GET  /api/history      every executed change, newest first
  POST /api/undo         {history_id} -> reverts a change using the saved "before" values
"""
import json
import os
import threading
import time
import uuid
from datetime import datetime

from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory

load_dotenv()

from actions import IMAGE_TYPES, MAX_IMAGES, AmbiguousProductError, Planner  # noqa: E402
from parser import ParseError, parse  # noqa: E402
from shopify_client import ShopifyClient, ShopifyError  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE, "activity_log.jsonl")
PLAN_TTL = 15 * 60  # a preview expires after 15 minutes

app = Flask(__name__, static_folder="static")
app.config["MAX_CONTENT_LENGTH"] = 60 * 1024 * 1024  # up to 8 photos (10 MB each, 60 MB per request)
lock = threading.Lock()
plans = {}     # plan_id -> {"plan":..., "prompt":..., "created": ts}
history = []   # executed changes, newest last

_planner = None


def planner():
    global _planner
    if _planner is None:
        _planner = Planner(ShopifyClient())
    return _planner


def error(msg, status=400):
    return jsonify({"ok": False, "error": msg}), status


def log(entry):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass  # logging must never break a request


def public(entry):
    """History entry without the internal operation payloads."""
    return {k: v for k, v in entry.items() if k not in ("op", "undo")} | {"can_undo": bool(entry.get("undo"))
                                                                         and not entry.get("undone")}


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/status")
def status():
    llm = os.getenv("LLM_PROVIDER", "").lower()
    parser_mode = f"rules + {llm}" if llm in ("gemini", "anthropic") else "rules only"
    try:
        shop = planner().shop()
        return jsonify({"ok": True, "shop": shop["name"], "domain": shop["myshopifyDomain"],
                        "currency": shop["currencyCode"], "api_version": planner().c.api_version,
                        "parser": parser_mode})
    except ShopifyError as exc:
        return jsonify({"ok": False, "error": str(exc), "parser": parser_mode})


@app.post("/api/plan")
def plan_route():
    body = request.get_json(silent=True) or {}
    prompt = body.get("prompt", "")
    try:
        intent = parse(prompt)
    except ParseError as exc:
        return error(str(exc))
    if body.get("product_id") and intent["action"] != "create_product" and "page" not in intent["target"]:
        intent["target"] = {"id": body["product_id"]}  # user picked one product from the chooser
    try:
        plan = planner().plan(intent)
    except AmbiguousProductError as exc:
        return jsonify({"ok": False, "choose": True, "error": str(exc), "candidates": exc.candidates})
    except ShopifyError as exc:
        return error(str(exc))
    plan_id = uuid.uuid4().hex[:12]
    with lock:
        now = time.time()
        for pid in [p for p, v in plans.items() if now - v["created"] > PLAN_TTL]:
            plans.pop(pid, None)
        plans[plan_id] = {"plan": plan, "prompt": prompt, "intent": intent, "created": now}
    preview = {k: v for k, v in plan.items() if k not in ("op", "undo")}
    return jsonify({"ok": True, "plan_id": plan_id, "intent": intent, "plan": preview})


@app.errorhandler(413)
def too_large(_):
    return error("The photos are too large in total (max 60 MB per product). Use fewer or smaller photos.", 413)


@app.post("/api/execute")
def execute_route():
    if request.files:  # multipart: confirm + optional product photos (in order; first = cover)
        plan_id = request.form.get("plan_id")
        uploads = [u for u in request.files.getlist("images") + request.files.getlist("image") if u.filename]
    else:
        plan_id = (request.get_json(silent=True) or {}).get("plan_id")
        uploads = []
    if len(uploads) > MAX_IMAGES:
        return error(f"You can add up to {MAX_IMAGES} photos per product.")
    images = []
    for n, upload in enumerate(uploads, 1):
        if upload.mimetype not in IMAGE_TYPES:
            return error(f"Photo {n} ({upload.filename}): only PNG, JPG, WEBP or GIF images are supported.")
        data = upload.read()
        if not data:
            return error(f"Photo {n} ({upload.filename}) is empty.")
        if len(data) > 10 * 1024 * 1024:
            return error(f"Photo {n} ({upload.filename}) is larger than 10 MB.")
        images.append({"data": data, "mime": upload.mimetype,
                       "filename": os.path.basename(upload.filename) or f"photo{n}" + IMAGE_TYPES[upload.mimetype]})
    with lock:
        item = plans.pop(plan_id, None)
    if not item:
        return error("This preview expired or was already used. Send the prompt again.", 404)
    plan = item["plan"]
    if images:
        if plan["op"]["type"] != "product_create":
            return error("Photos can only be added when creating a product.")
        plan["op"] = dict(plan["op"], images=images)
    try:
        message, extra_links, created_undo = planner().execute(plan["op"])
    except ShopifyError as exc:
        log({"time": datetime.now().isoformat(timespec="seconds"), "prompt": item["prompt"],
             "action": plan["action"], "ok": False, "error": str(exc)})
        return error(str(exc), 502)
    entry = {
        "id": uuid.uuid4().hex[:12],
        "time": datetime.now().isoformat(timespec="seconds"),
        "prompt": item["prompt"],
        "action": plan["action"],
        "summary": plan["summary"],
        "changes": plan["changes"],
        "links": {**plan.get("links", {}), **extra_links},
        "photos": len(images),
        "message": message,
        "parser": item["intent"].get("parser"),
        "op": {k: v for k, v in plan["op"].items() if k not in ("image", "images")},
        "undo": created_undo or plan.get("undo"),
        "undone": False,
    }
    with lock:
        history.append(entry)
    log({k: v for k, v in entry.items() if k not in ("op", "undo")} | {"ok": True})
    return jsonify({"ok": True, "entry": public(entry)})


@app.post("/api/cancel")
def cancel_route():
    plan_id = (request.get_json(silent=True) or {}).get("plan_id")
    with lock:
        plans.pop(plan_id, None)
    return jsonify({"ok": True})


@app.get("/api/history")
def history_route():
    with lock:
        return jsonify({"ok": True, "history": [public(e) for e in reversed(history)]})


@app.post("/api/undo")
def undo_route():
    hid = (request.get_json(silent=True) or {}).get("history_id")
    with lock:
        entry = next((e for e in history if e["id"] == hid), None)
    if not entry:
        return error("That change isn't in this session's history.", 404)
    if entry["undone"]:
        return error("That change was already undone.")
    if not entry.get("undo"):
        return error("This change can't be undone (e.g. a permanent delete).")
    try:
        planner().execute(entry["undo"])
    except ShopifyError as exc:
        return error(f"Undo failed: {exc}", 502)
    with lock:
        entry["undone"] = True
    log({"time": datetime.now().isoformat(timespec="seconds"), "undo_of": hid, "summary": entry["summary"], "ok": True})
    return jsonify({"ok": True, "entry": public(entry)})


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    print(f"Shopify AI Store Manager running on http://localhost:{port}")
    app.run(host="127.0.0.1", port=port, debug=False)
