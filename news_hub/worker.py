"""Pull-only desktop worker. The lexical baseline needs no external model."""

import json
import math
import os
import re
import time
from collections import Counter
from http.client import HTTPConnection


def vector(text):
    counts = Counter(re.findall(r"\w{3,}", text.casefold()))
    norm = math.sqrt(sum(x * x for x in counts.values()))
    return {term: x / norm for term, x in counts.items()}


def predict(batch):
    examples = [(vector(e["body"]), e["label"]) for e in batch["examples"]]
    for item in batch["items"]:
        v = vector(item["body"])
        pos = neg = 0.0
        for other, label in examples:
            sim = sum(value * other.get(term, 0) for term, value in v.items())
            if label == "like":
                pos = max(pos, sim)
            else:
                neg = max(neg, sim * (0.5 if label == "dislike" else 1))
        yield {
            "lease": item["lease"],
            "model": "lexical-v1",
            "score": min(1, max(0, (1 + pos - neg) / 2)),
        }


def post(port, token, path, body):
    conn = HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request(
            "POST",
            path,
            json.dumps(body).encode(),
            {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        )
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"worker request failed ({response.status})")
        return json.load(response)
    finally:
        conn.close()


def run(interval, once):
    token = os.environ["NEWS_HUB_WORKER_TOKEN"]
    port = int(os.getenv("NEWS_HUB_LOCAL_PORT", "18879"))
    if interval < 60:
        raise ValueError("minimum interval is one minute")
    while True:
        try:
            accepted = 0
            while True:
                batch = post(port, token, "/worker/claim", {})
                if not batch["items"]:
                    break
                accepted += post(port, token, "/worker/results", list(predict(batch)))["accepted"]
            print(f"Completed batch cycle. Accepted: {accepted}", flush=True)
            delay = interval
        except (OSError, RuntimeError, ValueError):
            if once:
                raise
            print("Queue unavailable. Retrying in one minute.", flush=True)
            delay = 60
        if once:
            return
        time.sleep(delay)
