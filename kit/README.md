# Kit

What's in your gym bag and your two work lockers, in one page: what you have, what's running low, each
locker's PIN, and packing lists for your other bags (luggage). Anything with the bell on that runs low is
in a reminder at 20:00 through ntfy. A JSON summary can feed a [Homepage](https://gethomepage.dev) tile.

Python 3.10+, standard library only. Data is one JSON file, `data/kit.json`, written atomically.

## Set up

```sh
sudo useradd --system --home /opt/kit kit
sudo mkdir -p /opt/kit/data && sudo cp -r kit.py www /opt/kit/ && sudo chown -R kit:kit /opt/kit/data
sudo cp .env.example /opt/kit/.env && sudo chmod 600 /opt/kit/.env   # then fill it in
sudo cp systemd/* /etc/systemd/system/ && sudo systemctl daemon-reload
sudo systemctl enable --now kit.service kit-remind.timer
python3 /opt/kit/kit.py check     # ntfy answers and accepts the token
```

The page listens on `KIT_HOST:KIT_PORT` (127.0.0.1:8330 by default): reach it through a reverse proxy or
Tailscale Serve. `/api/summary` is meant for a dashboard tile; everything else is for the page itself.

Other commands: `kit.py remind` (send the reminder now), `kit.py low` (print what is low),
`kit.py homepage` (add a Kit tile to a Homepage install in Docker; `--remove` takes it off).

The gym bag and the two lockers are always there (rename them in the page); add your own bags as places
or as luggage. Settings: see `.env.example`.

Bundled: Roboto Flex (`www/roboto-flex.woff2`), SIL Open Font License 1.1, see `www/OFL-roboto-flex.txt`.
