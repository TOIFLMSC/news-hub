"""Scheduled desktop client. One child process owns CUDA for one pass only."""

import json
import os
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

from . import handoff
from .worker import post


def request(route, body):
    return post(
        int(os.getenv("NEWS_HUB_LOCAL_PORT", "18879")),
        os.environ["NEWS_HUB_WORKER_TOKEN"],
        "/worker/v2/" + route,
        body,
    )


def save_examples(folder, kept):
    path = folder / "examples.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(kept, ensure_ascii=False), encoding="utf8")
    tmp.replace(path)


def snapshot(call, folder, version, *, defer=False):
    path = folder / "examples.json"
    old = json.loads(path.read_text("utf8")) if path.exists() else {}
    fresh = {}
    labels = {}
    meta = {}
    offset = 0
    while offset is not None:
        reply = call(
            "examples",
            {
                "version": version,
                "known": list(old)[:50000],
                "offset": offset,
                "topics": True,
                "ads": True,
            },
        )
        labels.update(reply["labels"])
        fresh.update(reply["texts"])
        meta.update(reply["meta"])
        offset = reply["next"]
    kept = {k: old[k] for k in labels if k in old}
    kept.update(fresh)
    if not defer:
        save_examples(folder, kept)
    return [dict(meta[k], label=labels[k], body=text) for k, text in kept.items()]


def cycle(call, folder, root, name, device="cuda"):
    from .ranking import Cache, Encoder, Ranker

    start = time.monotonic()
    folder.mkdir(parents=True, exist_ok=True)
    state = call("pulse", {"state": "running"})
    version = state["version"]
    current = {"version": version}
    examples = snapshot(call, folder, version, defer=True)
    params = dict(current)
    remote = state.get("cloud") is True
    used = {}
    if remote:
        params["prepared"] = state["readyStamps"]
    if state.get("generation"):
        params["generation"] = state["generation"]
    manifest = call("begin", params)
    current["run"] = manifest["run"]
    if manifest.get("topicSchema") != 2:
        for example in examples:
            if example.get("topic") in ("politics", "tech"):
                example["broadTopic"] = example.pop("topic")
    cache = Cache(folder / "vectors.sqlite3")
    try:
        if state.get("generation") != manifest.get("generation"):
            raise RuntimeError("server restarted during sync")
        ranker = Ranker(Encoder(root, name, device), cache, examples) if examples else None
        total = 0
        while True:
            items = call("claim", current)["items"]
            if not items:
                break
            if remote:
                for item in items:
                    key = item["key"]
                    stamp = item["context"]["stamp"]
                    if params["prepared"].get(key) != stamp:
                        raise RuntimeError("stale context")
                    used[key] = stamp
            if ranker is None:
                ranker = Ranker(Encoder(root, name, device), cache, examples)
            scores = list(ranker.predict(items))
            if manifest.get("topicSchema") != 2:
                merged = {"military": "politics", "it": "tech"}
                for result in scores:
                    topic = result["category"]
                    result["category"] = merged.get(topic, topic)
            if not manifest.get("ads"):
                for result in scores:
                    result.pop("ad", None)
                    if result["category"] in ("health", "humor"):
                        result["category"] = "other"
            if not manifest.get("topics"):
                for result in scores:
                    if result["category"] not in ("politics", "economy", "tech", "other"):
                        result["category"] = "other"
            reply = call("results", dict(current, items=scores))
            total += reply["accepted"]
            if reply["accepted"] != len(scores):
                raise RuntimeError("stale batch")
        peak = 0
        if ranker and device == "cuda":
            import torch

            peak = round(torch.cuda.max_memory_allocated() / 2**20)
        report = dict(
            current,
            model=ranker.model if ranker else state["model"] or "cold",
            samples=sum(bool(r.get("label")) for r in examples),
            elapsed=round(time.monotonic() - start, 3),
            peak=peak,
        )
        if remote:
            report["contexts"] = used
        published = call("publish", report)
        if published.get("contextsExpired"):
            raise RuntimeError("stale context")
        if handoff.can_prune(state, manifest, published):
            cache.prune(manifest["keys"])
            save_examples(folder, {e["key"]: e["body"] for e in examples})
        print(f"Accepted {total}, examples {len(examples)}, peak {peak} MiB", flush=True)
        return report
    except Exception:
        with suppress(OSError, RuntimeError, ValueError):
            call("abort", current)
        raise
    finally:
        cache.db.close()


def main():
    root = Path(os.environ.get("NEWS_HUB_MODELS", ".local/models"))
    folder = Path(os.environ["NEWS_HUB_EXAMPLES"])
    name = os.environ.get("NEWS_HUB_ENCODER", "qwen")
    if sys.argv[1:] == ["once"]:
        try:
            cycle(request, folder, root, name)
        except (RuntimeError, ValueError, OSError) as exc:
            busy = "GPU busy" in str(exc) or "out of memory" in str(exc).lower()
            print("GPU busy" if busy else "Pass interrupted", flush=True)
            sys.exit(2 if busy else 1)
        return
    interval = max(60, int(os.environ.get("NEWS_HUB_INTERVAL", "10800")))
    retry = 0
    last_version = None
    while True:
        try:
            state = request("pulse", {"state": "idle"})
            now = time.time()
            due = now - (state["completed"] or 0) >= interval
            changed = last_version != state["version"]
            if now >= retry and not state.get("rankPaused") and (
                state["requested"]
                or state.get("cloudReady")
                or (
                    changed
                    and not state["ratings"]
                    and (state["samples"] or (folder / "examples.json").exists())
                )
                or (
                    due
                    and not state.get("cloud")
                    and (
                        state["queued"]
                        or (changed and state["ratings"])
                        or state["ratings"] != state["samples"]
                    )
                )
            ):
                code = subprocess.call([sys.executable, "-m", "news_hub.desktop", "once"])
                if code:
                    request("pulse", {"state": "deferred" if code == 2 else "failed"})
                    retry = time.time() + (300 if code == 2 else 60)
                else:
                    last_version = state["version"]
        except (OSError, RuntimeError, ValueError):
            print("Connection unavailable, retry in a minute", flush=True)
        time.sleep(60)


if __name__ == "__main__":
    main()
