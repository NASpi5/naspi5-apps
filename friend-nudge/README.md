# Friend Nudge

Every weekend, at a random time between 17:30 and 18:30, a push notification through ntfy suggests two
friends to text, picked at random from the half of your list nudged least recently, with your note about
each, and a quote. If the server was off or ntfy was down all weekend, it comes on Monday at the same
hour. A tiny web page keeps the list: add, remove, send a test nudge.

Python 3.10+, standard library only.

## Set up

```sh
sudo useradd --system friendnudge
sudo mkdir -p /opt/friend-nudge/data && sudo cp friendnudge.py /opt/friend-nudge/
sudo cp .env.example /opt/friend-nudge/data/.env           # then fill it in
sudo cp friends.example.json /opt/friend-nudge/data/friends.json
sudo cp quotes.example.txt /opt/friend-nudge/data/quotes.txt
sudo chown -R friendnudge /opt/friend-nudge/data && sudo chmod 600 /opt/friend-nudge/data/.env
sudo cp systemd/* /etc/systemd/system/ && sudo systemctl daemon-reload
sudo systemctl enable --now friendnudge-web.service friendnudge.timer
sudo -u friendnudge python3 /opt/friend-nudge/friendnudge.py send --force   # try a nudge now
```

The data folder is `FN_DIR` (default: `data/` next to the script). `friends.json` is a list of
`{ id, name, note, last }`; `quotes.txt` has one `quote|author` per line. Both examples here are made up
or public domain: replace them with your own, and keep yours out of git.

The page and editing answer only on the server itself (reach it through Tailscale Serve or a reverse
proxy on the same machine); `/api/summary` (next nudge, last one) is readable on the LAN for a dashboard.
