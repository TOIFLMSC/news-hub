# Telegram Hub

Unofficial Telegram Hub is a personal Telegram client with a separate recommended feed,
a self-hosted API and a private desktop scoring worker. It supports QR sign-in,
forum topics, media, forwarding, plain text, reactions and basic bot keyboards.
The feed supports local semantic scoring, chronological review and an audit of missed posts.
Use synthetic data for tests.

The existing news_hub package, configuration keys and deployment identifiers
remain stable for upgrades.

## Development

Python 3.12. Create a virtual environment and run from the checkout.

```sh
python -m pip install -r requirements.lock
python -m unittest discover -s tests
python -m pip install ruff==0.17.4
ruff check news_hub tests deploy/adapter.py
```

## Running the service

Create a private directory and set PULL_CD_DATA to its absolute path.
Run `python -m news_hub migrate /path/to/data/news.sqlite3` before
`python -m news_hub serve`. The service listens on loopback only.
Set NEWS_HUB_UI_TOKEN and NEWS_HUB_WORKER_TOKEN to distinct high entropy
secrets of at least 32 characters through a protected environment file.
Without credentials only the static shell and service health are available.
Use authenticated local SSH forwarding with verified host keys.
No public web listener is needed. Never store runtime data in a checkout.

## Desktop scoring

Use a separate Python 3.12 environment on the desktop only. Install the CUDA
build of PyTorch (tested on an RTX 4090) and the embedding dependencies.

```sh
python -m pip install torch==2.9.1 --index-url https://download.pytorch.org/whl/cu128
python -m pip install numpy==2.3.5 transformers==4.57.6 sentencepiece==0.2.1
```

Place the official Qwen/Qwen3-Embedding-0.6B snapshot at revision
`97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3` under `NEWS_HUB_MODELS/qwen`.
Verify the weights against the publisher's LFS SHA256 and save the commit
in revision.txt in that folder. Load local files only. The optional benchmark
also supports BAAI/bge-m3 (bge) and Qwen/Qwen3-Embedding-4B (large).
Run `python -m news_hub.benchmark qwen cuda` on synthetic data.

Set NEWS_HUB_WORKER_TOKEN in the private launcher, NEWS_HUB_LOCAL_PORT to the
forwarded port, NEWS_HUB_MODELS to the local model root, NEWS_HUB_EXAMPLES
to a private per-account directory, and optionally NEWS_HUB_ENCODER (qwen
by default). Run `python -m news_hub.desktop` for periodic scoring, or append
`once` for a single pass. The supervisor polls every minute. NEWS_HUB_INTERVAL
defaults to 10800 seconds. Each scoring pass exits to release GPU memory.
The legacy lexical worker is for offline comparisons only.
Personal messages and session data must stay out of the queue.

## Telegram reader

Set NEWS_HUB_TELEGRAM_DIR to a private absolute path outside PULL_CD_DATA.
The app needs TELEGRAM_API_ID, TELEGRAM_API_HASH, and NEWS_HUB_DB_KEY
(32 independent random bytes encoded as Base64). Keep these outside Git and CI.
Use one process per TDLib database. Provide a private bounded temporary
filesystem for its files subdirectory. Disable core dumps. Use a separate,
private desktop directory for NEWS_HUB_EXAMPLES. See deploy/README.md.

A trusted local launcher authenticates with the UI bearer to POST /api/ticket.
Open the loopback root with the single-use ticket in the fragment as
`/#ticket=...`. Never put the bearer in a URL. Never share the QR image.
Only the owner scans the code. Session grants expire on service restart.

## Delivery

Pull CD 0.2.0 is adapted here for public builds. CI verifies the offline
runtime, then mirrors the exact Actions archive in a prerelease after a push
to main. The server checks the workflow, repository, main revision, archive
digest and file manifest before installing. No GitHub credential is installed
on the server. See [deployment](deploy/README.md).
