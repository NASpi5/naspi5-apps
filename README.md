# naspi5-apps

Small self-hosted apps from a Raspberry Pi 5 home server. Each folder is one app, with its own README and
`.env.example`. None of them needs a cloud account: they run on your own machine and send push
notifications through your own [ntfy](https://ntfy.sh) server where they notify at all.

| App | What it does | Runs as |
|---|---|---|
| [`kit/`](kit/) | What's in your gym bag and work lockers, what's running low, locker PINs, packing lists; a nightly reminder when something with the bell on runs low | Python (stdlib only), systemd; Android app |
| [`friend-nudge/`](friend-nudge/) | A weekend nudge to text two friends you haven't been in touch with for a while, with a quote; a tiny page to keep the list | Python (stdlib only), systemd |
| [`findash/`](findash/) | A markets dashboard: indices, your watchlist, rates and the next central-bank decisions, exchange holidays | Docker (FastAPI) |

Bike Relay is coming later.

Nothing personal is in this repository: `.env` files, databases and the lists you keep (friends, quotes,
what's in your bag) stay on your server. Copy each `.env.example` to `.env` and fill it in.

Licence: MIT, see [`LICENSE`](LICENSE). Bundled third-party files keep their own licence (noted in each app's README).
