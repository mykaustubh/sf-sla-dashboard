# SF Case SLA Dashboard

A local dashboard for one Salesforce case. It shows:

- SLA milestones and who has the ball
- a "who had the case" timeline
- the email thread
- Customer and Classification panels
- a case brief with customer sentiment (Green, Yellow or Red)

It runs on your own computer at **http://127.0.0.1:8767/sf-sla**. It only reads from Salesforce and never changes anything there.

You need **Python 3.8 or newer**. There's nothing else to install.

---

## Run it

### macOS

```bash
cd sf-sla-dashboard
python3 server.py            # live data
python3 server.py --demo     # sample data, no Salesforce needed
```

You can also double-click **`start.command`**. If the L3 dashboards sit next to this folder in `../l3-sla-dashboard`, double-click **`start-all.command`** to start all three together.
If macOS blocks a `.command` file the first time, right-click it, choose **Open**, then **Open** again.
If `python3` is missing, run `xcode-select --install`.

### Linux

```bash
cd sf-sla-dashboard
python3 server.py            # or: ./start.sh
```

### Windows

```bat
cd sf-sla-dashboard
py server.py                 REM or: python server.py, or double-click start.bat
```

Install Python from python.org if `py` isn't found. The Keychain option is macOS-only. On Windows, enter the keys in the dashboard, or use a `.env` file or environment variables.

### Options (all platforms)

| Flag or variable | What it does |
|---|---|
| `--demo` | Uses sample data from `demo_case.json` (made-up names) |
| `--port 8768` or `SF_SLA_PORT=8768` | Uses another port |
| `SF_SLA_NO_BROWSER=1` | Doesn't open the browser on start |
| `SF_API_VERSION=62.0` | Salesforce API version |
| `SF_ARR_FIELD=ARR__c` | Account field used for ARR bands (auto-detected if not set) |
| `SF_PRODUCT_FIELD=Product__c` | Case field used for the Product filter (auto-detected if not set) |
| `ANTHROPIC_MODEL` | Claude model for the AI brief (default `claude-sonnet-5-5`) |

Ports used next to the L3 dashboards: **8765** for L3 local, **8766** for L3 token and **8767** for SF SLA. All three can run at the same time.

The server listens on `127.0.0.1` only. It has no login, so don't expose it on a network.

---

## Open a case

Paste any of these into the box at the top and press **Load**:

- **A case link**: Lightning, Console, Classic or a support-portal URL, for example `https://<org>.lightning.force.com/lightning/r/Case/500XXXXXXXXXXXXXXX/view`
- **A Case Id**: 15 or 18 characters, starting with `500`
- **A Case Number**: for example `00012345`, `12345` or `Case #00012345`

The case number appears at the top of the case page and in the browser tab. You can also bookmark or share a case directly:
`http://127.0.0.1:8767/sf-sla?case=00012345`

---

## Keys

You need `SF_CLIENT_ID`, `SF_CLIENT_SECRET` and `SF_DOMAIN_URL`. Optionally, add `ANTHROPIC_API_KEY` for the AI brief.

The server uses the first of these places that has all three Salesforce values. It never writes keys into this folder.

1. **The dashboard**: Settings → paste → **Connect**. Keys are kept in memory until the server stops. On macOS you can also tick "save to the Keychain".
2. **Environment variables**: on macOS or Linux, `export SF_CLIENT_ID=...`. On Windows, `set SF_CLIENT_ID=...`.
3. **A `.env` file** next to `server.py`. Copy `.env.example` to `.env` and fill it in. `.env` is git-ignored.
4. **The macOS Keychain**, service `sf-case-dashboard`. Each command below prompts for its value:

   ```bash
   security add-generic-password -U -s sf-case-dashboard -a SF_DOMAIN_URL     -w
   security add-generic-password -U -s sf-case-dashboard -a SF_CLIENT_ID      -w
   security add-generic-password -U -s sf-case-dashboard -a SF_CLIENT_SECRET  -w
   security add-generic-password -U -s sf-case-dashboard -a ANTHROPIC_API_KEY -w   # optional
   ```

`SF_DOMAIN_URL` is your My Domain address, for example `https://yourorg.my.salesforce.com`. If you paste a `lightning.force.com` address, it is converted for you.

### Salesforce setup (one-time)

- Create a Connected App or External Client App with **Client Credentials Flow** turned on, and set a **Run As** user.
- The Run As user needs API access and read access to Case, Account, User, CaseMilestone, CaseHistory, EmailMessage, ContentDocumentLink, ContentVersion and Attachment (for email files and inline images). The SLA compliance chart reads CaseMilestone counts for the period.
- Turn on Case **Field History** for Status and Owner so the timeline can be built. Without it, the timeline falls back to email direction.

---

## What's on the page

### Home: support analytics

Everything follows the **Duration**, **POD** and **Product** filters in the top bar.

- **POD**: Kaustubh (Real Device, Virtual Devices, Integration, Dashboard), Varun (KaneAI Desktop, HyperExecute, Mahicleap, Magicleap, KaneAI Mobile App, Test Manager, Smart UI, Analytics, Accessibility Testing, KaneAI, A2A, KaneAI Mobile Web, Cypress), and **General** for every other product.
  - Choosing a POD filters the whole page to its products. The **Product** list then shows only that POD's products, and a product outside the new POD is cleared.
  - Product names are matched ignoring case, spaces and punctuation, and near-misses count ("Accessbility Testing" matches "Accessibility Testing").
  - Edit the POD lists in **Settings → PODs**. Settings also lists the products that ended up in General for the current period, so you can spot names that didn't match. Clicking an ARR band, a status or a tile filters every chart below; the active filter shows as chips you can clear.

- **KPI tiles**: tickets created, still open, escalated, awaiting customer (ACR), median time to close and SLA met. Each tile shows the change vs the previous period of the same length (green when it moved the right way, red when not) and a trend line.
- **Ticket volume** per day, week or month (depending on the duration), stacked by ARR band or by status, with the average as a dashed line. Hover a column for the breakdown.
- **Customers by ARR**: tickets, accounts and escalations per band ($200K+, $100K–200K, $50K–100K, below $50K, no ARR; thresholds in Settings).
- **Needs attention**: accounts with open tickets ranked by escalations, tickets waiting on us, ARR and the age of the oldest open ticket. Click a name to see its tickets.
- **Status mix**, **SLA compliance** per milestone (met, violated, still running), **When tickets arrive** (weekday × hour heatmap), **Owner workload**, **Products** (click to filter) and **Time to close** spread.
- **Accounts** list at the bottom, with ticket counts per status; click a count to see those tickets, and a ticket to open it in the reading pane (j / k to move, Esc to close).
- **Search by account name** in the top box; case numbers, links and Ids open the case directly.
- **ARR field**: the number field labelled ARR on Account or Case that is filled in for the most records (Settings → ARR field to choose; or `SF_ARR_FIELD`). Overview data is cached for 3 minutes; **↻ Refresh** reloads it.

### SLA compliance matrix

The dashboard judges SLA milestones against this matrix rather than the Salesforce entitlement targets. The case's **Priority** picks the row.

| Severity | Response | Workaround | Resolution |
|---|---|---|---|
| Critical | 30 minutes | 2 hours | 6 hours |
| High | 1 hour | 6 hours | 2 working days |
| Medium | 8 hours | 2 working days | 7 working days |
| Low | 24 hours | 2 working days | 30 working days (earlier of 30 days or next update; only the 30 days is checked) |

- **How it's measured:** times are business time from each milestone's own Salesforce clock. A working day is the length of that milestone's business-hours day.
- **Which row applies:** severity comes from the case Priority (Critical / High / Medium / Low, also Sev 1–4 or P1–P4), or from the milestone's name ("Workaround - High"). Milestones are matched by name: "First Response…", "Workaround…", "Resolution…".
- **Critical:** the row applies as soon as Salesforce has Critical cases. Until then the home page shows it as "no tickets yet".
- **Where it applies:** the case page's SLA table and its violated count, the **SLA met** tile, the **SLA compliance matrix** on the home page (met % per severity and milestone, coloured green 90%+, amber 75–90%, red below 75%), and the case brief.
- **Editing:** use **Settings → SLA compliance matrix** (`30m`, `2h`, `7d`).
- **Click a matrix box** to list its tickets (most overdue first), with Violated / Running / Met chips; click a ticket to open it in the reading pane.
- **First Response is measured from the email thread**, not from Salesforce's First Response milestone clock (some flows only complete that milestone when the case closes). It runs from case creation to the first email we send, skipping drafts, auto-acknowledgements (sent within 90 seconds, "case has been created" style subjects, or no-reply senders). Business time uses the milestone's Business Hours (working days, hours and time zone; holidays are not subtracted). If no reply has gone out yet, the clock keeps running; for a closed case with no outgoing email, Salesforce's own clock is used. Workaround and Resolution still use Salesforce's milestone clocks.

### Hidden ticket owners
**Settings → Hide these ticket owners** (one name per line, a person or a queue) leaves their tickets out of everything: KPIs, charts, the SLA matrix and its owner drill-down, account counts and ticket lists. A case opened directly by number or link still shows. The list is saved on your computer in `hidden_owners.txt` next to `server.py` (git-ignored, so names never reach the repo); you can also edit that file and restart.

### Case view

- **SLA matrix**: milestones with Met or Violated, the business-hours target, time taken or time left, and the due date. Jira and Due Date rows appear when those fields exist on the case.
- **Who had the case**: time with us, with the customer and closed (calendar time). It also shows an owner track, email markers and how often the case was reopened.
- **Case brief**: Problem, Root cause, Where it stands, Next step, and sentiment with reasons.
  - With no AI key, this is rule-based: keywords, SLA violations, reopens, waiting time and follow-ups. It doesn't fill in Root cause.
  - With `ANTHROPIC_API_KEY`, click **Generate AI brief**. Only then are the case's emails sent to Anthropic's API. The result is reused until a new email arrives.
- **Customer thread**: customer emails on the left and ours on the right, with titles and a sentiment dot. Older messages are folded.
  - **Show full email** opens the real HTML email with a From/To/Cc/Date/Subject header, formatting, links and inline images.
  - The quoted earlier thread is folded behind **•••**, like Gmail.
  - Each email's files appear at the bottom: images as thumbnails, video and audio as players, and other files with Download and Salesforce buttons.
  - The email is shown in a locked frame, so scripts inside it never run. Files come through the local server using your Salesforce token, and only files from the loaded case can be fetched.
  - **All activity** and **Attachments** are tabs next to the thread.
- **Customer** and **Classification** panels: ARR, Tenant, TAM, Product and Issue category are found by field label on the Case or Account. The Customer panel shows only the **TAM's name**, looked up from the TAM lookup field on the Case or Account. All other TAM fields (health rating, TAM notes, account details) sit in a collapsed **TAM details** dropdown, laid out as sections and bullets.
- **Settings**: which statuses count as "with customer" or "closed", and the Jira link base.

## Troubleshooting

- **"Port 8767 is busy"**: another program is using the port. Run with `--port 8768`. If it's an older copy of this dashboard, starting again just opens it.
- **"Salesforce sign-in failed"**: check that Client Credentials Flow is on, the Run As user is set, and `SF_DOMAIN_URL` is the My Domain URL.
- **"No case with number …"**: the Run As user can't see that case, or the number is wrong.
- **A panel says "Could not read …"**: the Run As user lacks access to that object. The rest of the page still works.
