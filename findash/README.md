# FinDash

A markets dashboard in one page: major indices by region, your own watchlist, charts from a day to the
whole history, policy rates and the next central-bank decisions, and exchange holidays. Your watchlist
and layout are kept in a small SQLite file in `data/`.

FastAPI in Docker.

## Set up

```sh
cp .env.example .env        # add a free FRED API key
mkdir -p data
docker compose up -d --build
```

Optional: put `roboto-flex.woff2` (Roboto Flex, SIL Open Font License) in `data/` and the page uses it;
without it the request for the font answers 404 and the system font is used.

It answers on `127.0.0.1:8088`: put it behind a reverse proxy or Tailscale Serve to open it elsewhere.

## Where the numbers come from

- Prices, charts and news: Yahoo Finance's public web endpoints (`query1.finance.yahoo.com`,
  `feeds.finance.yahoo.com`). These are **not an official API**: they can change or stop without notice,
  and Yahoo's terms apply to what you do with the data. Personal use only.
- US rates: [FRED](https://fred.stlouisfed.org/) (St. Louis Fed), with your own API key.
- UK Bank Rate: the [Bank of England](https://www.bankofengland.co.uk/boeapps/database/) database.
- Other policy rates: the [BIS](https://data.bis.org/) central bank policy rates series.
- Public holidays: [Nager.Date](https://date.nager.at/), plus a short list kept in the code.
- Charts are drawn with a library loaded from cdn.jsdelivr.net.

Meeting dates for the central banks are kept in the code (`MEETINGS`) and need updating each year, or
put them in `data/cb-meetings.json` (`{"banks": {"FED": {"dates": ["2027-01-27", ...]}}}`), which is read
on every request and wins over the code.
