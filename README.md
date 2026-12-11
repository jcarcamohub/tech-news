# Tech News Aggregator

A small web app that collects the latest news on **Hacking & Cybersecurity**, **AI**, **Tech** and **Quantum Computing** from live RSS/Atom feeds and shows them in one page. You can filter by topic, search by keyword, and duplicate stories are merged. It refreshes automatically.

It uses only the Python standard library, so there is nothing to install. It works on phones and can be added to the home screen like an app.

You can use it two ways:
- **Free public website (recommended for phone use):** GitHub Pages hosts it and GitHub Actions refreshes the news every 30 minutes. Nothing needs to run on your PC. See *Publish it free on GitHub Pages* below.
- **On your own PC:** run `python app.py` (see *Setup and run*).

```
tech-news/
├── app.py                         # fetching, parsing, de-duplication, scheduler, web server, static build
├── config.json                    # topics, sources, refresh interval, port (edit this)
├── static/                        # the web page, icons and home-screen manifest
├── .github/workflows/publish.yml  # GitHub job that refreshes and publishes the free site
└── data/cache.json                # created automatically when running on your PC
```

## Publish it free on GitHub Pages

You only need a free GitHub account. No Git or command line is required.

1. **Create an account** at https://github.com/signup if you don't have one.
2. **Create a repository:** click **+** (top right) → **New repository**. Name it `tech-news`, choose **Public** (free Pages and free Actions need a public repo), and click **Create repository**.
3. **Upload the files:** on the new repo page click **uploading an existing file**. Open the unzipped `tech-news` folder, select **everything inside it** (including the `.github` folder) and drag it onto the page. Click **Commit changes**.
   - In Windows File Explorer the `.github` folder is visible normally. On a Mac press **Cmd+Shift+.** to show it.
   - Check that the repo now shows `.github/workflows/publish.yml`. If the folder didn't upload, click **Add file → Create new file**, type `.github/workflows/publish.yml` as the name, paste the file's contents, and commit.
4. **Turn on Pages:** go to **Settings → Pages**. Under **Build and deployment → Source**, choose **GitHub Actions**.
5. **Run it the first time:** go to the **Actions** tab. If asked, click **I understand my workflows, go ahead and enable them**. Click **Update news** → **Run workflow** → **Run workflow**. It takes about a minute.
6. **Open your site:** `https://YOUR-USERNAME.github.io/tech-news/`. The link also appears in **Settings → Pages** and on the finished workflow run.

From then on the site refreshes itself every 30 minutes. Scheduled runs are in UTC and GitHub sometimes delays them by a few minutes.

**Change sources later:** open `config.json` on GitHub, click the pencil icon, edit, and **Commit changes**. The site rebuilds automatically.

**Optional NewsAPI key:** **Settings → Secrets and variables → Actions → New repository secret**, name `NEWSAPI_KEY`, paste the key.

**Things to know:**
- The site is public: anyone with the link can read it. It only shows public news headlines.
- On the published site the **Refresh** button loads the latest published copy. It can't start a fetch, because only the scheduled job can do that. To force one, run the workflow from the **Actions** tab.
- GitHub pauses scheduled jobs in repos with no activity for 60 days. The workflow makes an empty commit once a month to prevent that. If it ever stops, GitHub emails you; open **Actions → Update news → Enable workflow**.
- A few sites block requests from cloud servers. Tap **sources** on the page to see which feeds loaded.

## Use it on your phone

Open the site in your phone's browser, then add it to the home screen. It then opens full-screen with its own icon, like an app.
- **iPhone (Safari):** Share button → **Add to Home Screen**.
- **Android (Chrome):** ⋮ menu → **Add to Home screen** (or **Install app**).

On the phone, swipe the topic tabs sideways to see them all. Tap **Show more** at the bottom for older stories.

## Setup and run

1. Install **Python 3.9 or newer** (on Windows: python.org installer, tick "Add python.exe to PATH").
2. Open a terminal in the `tech-news` folder and start the app:
   ```
   python app.py          # Windows
   python3 app.py         # macOS / Linux
   ```
3. Open **http://localhost:8000** in your browser. The first fetch takes a few seconds, and the page fills in by itself.

Stop it with **Ctrl+C**.

### Optional: NewsAPI for wider coverage
The app works fully on RSS alone. If you also want results from [NewsAPI.org](https://newsapi.org) (free developer key), set the key as an environment variable before starting the app:

```
# Windows PowerShell
$env:NEWSAPI_KEY = "your-key-here"; python app.py
# macOS / Linux
NEWSAPI_KEY=your-key-here python3 app.py
```
Without a key, those entries show as "skipped" under *source status*. The free NewsAPI plan only allows ~100 requests/day, so keep `refresh_minutes` at 30 or higher when it's on.

### Settings (in `config.json` → `settings`)
| Setting | Default | Meaning |
|---|---|---|
| `port` / `host` | 8000 / 127.0.0.1 | Where the app listens. Use host `0.0.0.0` to open it from other devices on your network. |
| `refresh_minutes` | 30 | How often all sources are fetched |
| `max_age_days` | 7 | Articles older than this are dropped |
| `max_items_per_source` | 40 | Cap per feed per refresh |
| `request_timeout_seconds` | 15 | Per-source timeout |
| `rate_limit_backoff_minutes` | 60 | How long to skip a source that answered HTTP 429 |

Environment variables override the file: `NEWS_PORT`, `NEWS_HOST`, `NEWS_REFRESH_MINUTES`, `NEWS_CONFIG` (path to another config file), `NEWS_LOG_LEVEL`.

## Sources chosen

| Topic | Sources |
|---|---|
| Security | The Hacker News, BleepingComputer, Krebs on Security, Dark Reading, SecurityWeek, Schneier on Security |
| AI | MIT Technology Review (AI), TechCrunch (AI), The Verge (AI), VentureBeat (AI), Ars Technica (AI), Google AI Blog, OpenAI News |
| Tech | Ars Technica, The Verge, TechCrunch, Wired, Engadget |
| Quantum Computing | The Quantum Insider, ScienceDaily (Quantum Computers), Phys.org (Quantum Physics), Quanta Magazine (quantum stories only), Google News search for "quantum computing" |

arXiv `quant-ph` (research preprints) is included but turned off because it posts hundreds of papers a day. Set `"enabled": true` if you want it.

## Adding, removing or changing sources

Each topic in `config.json` has a `sources` list. To add a feed, add a line:

```json
{ "name": "CISA Advisories", "url": "https://www.cisa.gov/cybersecurity-advisories/all.xml" }
```

Options per source:
- `"enabled": false`: keep it in the file but don't fetch it.
- `"keywords": ["quantum", "qubit"]`: only keep items that mention one of these words. This is useful for broad feeds.
- `"type": "newsapi", "query": "...", "api_key_env": "NEWSAPI_KEY"`: a NewsAPI search instead of a feed.

**Any keyword as a feed:** Google News produces an RSS feed for any search:
`https://news.google.com/rss/search?q=YOUR+TERMS+when:7d&hl=en-US&gl=US&ceid=US:en`

**New topic:** add another block under `topics` (e.g. `"cloud": { "label": "Cloud", "sources": [...] }`). A tab appears for it automatically.

Restart the app after editing `config.json`.

## How it behaves
- **Failures stay contained:** every source is fetched separately. If one is down, times out, or returns bad XML, it is marked red under *source status* and the rest carry on. Articles already collected from that source are kept. Sources that answer HTTP 429 (rate limited) are skipped for the backoff period.
- **Duplicates:** stories are merged when their URLs match (tracking parameters ignored) or their titles share at least 75% of their meaningful words. The earliest copy is shown, with "Also covered by" links to the other outlets. A story that fits two topics gets both tags.
- **Refresh:** the app refreshes on the schedule. When running on your PC, the **Refresh** button forces an immediate fetch. The page checks for new results every minute (every 5 minutes on the published site) and again whenever you reopen it on your phone.
