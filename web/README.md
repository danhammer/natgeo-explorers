# web/

Put the front-end here. If `web/index.html` exists, `explorers serve` serves it at `/`
next to the API, so the page can call `/api/...` with no CORS setup. A separately hosted
front-end works too, since CORS is open. See [../docs/api.md](../docs/api.md).
