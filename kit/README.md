# Kit

What's in your gym bag and your two work lockers, in one page: what you have, what's running low, each
locker's PIN, and packing lists for your other bags (luggage). Anything with the bell on that runs low is
in a reminder at 20:00 through ntfy. A JSON summary can feed a [Homepage](https://gethomepage.dev) tile.

Python 3.10+, standard library only. Data is one JSON file, `data/kit.json`, written atomically.

## Set up

```sh
sudo useradd --system --home /opt/kit kit
sudo mkdir -p /opt/kit/data && sudo cp -r kit.py www /opt/kit/ && sudo chown -R kit:kit /opt/kit/data
sudo cp .env.example /opt/kit/.env && sudo chown root:kit /opt/kit/.env && sudo chmod 640 /opt/kit/.env   # then fill it in
sudo cp systemd/* /etc/systemd/system/ && sudo systemctl daemon-reload
sudo systemctl enable --now kit.service kit-remind.timer
sudo -u kit python3 /opt/kit/kit.py check     # ntfy answers and accepts the token
```

The page listens on `KIT_HOST:KIT_PORT` (127.0.0.1:8330 by default): reach it through a reverse proxy or
Tailscale Serve. `/api/summary` is meant for a dashboard tile; everything else is for the page itself.

Other commands, run the same way: `kit.py remind` (send the reminder now), `kit.py low` (print what is low).

The gym bag and the two lockers are always there (rename them in the page); add your own bags as places
or as luggage. Settings: see `.env.example`.

## Homepage tile

A tile with a box per place, each saying what is low there. In Homepage's `services.yaml`, in the group
you want (labels and ids are your places; the ids are in `/api/summary` under `boxes`):

```yaml
    - Kit:
        id: kit
        icon: mdi-bag-personal
        href: https://kit.example.com
        description: Running low, by place
        siteMonitor: http://HOST:8330/api/summary
        widget:
          type: customapi
          url: http://HOST:8330/api/summary
          refreshInterval: 60000
          mappings:
            - field: boxes.bag
              label: "Gym bag"
            - field: boxes.f4
              label: "Locker 1"
            - field: boxes.fm1
              label: "Locker 2"
```

`HOST` is an address of this machine that Homepage can reach. From a container that is not 127.0.0.1, so
set `KIT_HOST=0.0.0.0` in `.env` and restart Kit: anything that can reach the port can then read
`/api/summary` (names of low items and of places); every other request from off the machine is refused.

Optional, for the tile across the whole row with an icon and a status colour per place, and a click that
opens Kit on that place: append `homepage/custom.css` to Homepage's `custom.css` and `homepage/custom.js`
to its `custom.js`. In the script, put your place ids (same order as the mappings) and Kit's address in
the first line; the stylesheet has one `nth-child` icon line per place.

Bundled: Roboto Flex (`www/roboto-flex.woff2`), SIL Open Font License 1.1, see `www/OFL-roboto-flex.txt`.

## Android app

`android/` is a small Android app (Android 11 and newer) that opens your Kit page full screen, with its own
icon, the status bar following Day/Night, and the page's offline copy working as it does in a browser.
It stores only Kit's address: it asks for it on first start, change it later by long-pressing the icon.

Get it from the Releases page (`kit-v…`), or build it: the **Kit Android app** workflow runs it on GitHub,
and `android/build.sh` builds it anywhere with the Android SDK (`ANDROID_HOME`, build-tools and
`platforms;android-34`) and a JDK 17+. Set the repository secrets `KIT_KEYSTORE_B64` (your keystore,
base64) and `KIT_KEYSTORE_PASSWORD` (alias `kit`) so every build is signed with the same key and installs
over the last one; without them each build gets a throwaway key. Bump `VERSION` in
`android/src/com/naspi5/kit/BuildInfo.java` for each release.
