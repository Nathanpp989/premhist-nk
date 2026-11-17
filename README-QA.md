# PremHist QA: install and run guide

This package installs **PremHist** (the historian, its web viewer and PremCalc) on a Windows 11 PC for
QA testing, together with everything that feeds it live data and the **Describe** feature that drafts
calcs and displays from plain English. You don't need Python, Rust, admin rights or any coding: the
package brings its own Python, and any Python already on the PC is neither used nor changed.

What runs when you start it:

| Part | What it does | Address (default) |
|---|---|---|
| Historian + viewer | Stores the data and serves the viewer | http://127.0.0.1:4050 (gRPC 4051) |
| OPC UA simulator | A simulated plant, *PremPlant*, with 88 tags | opc.tcp://127.0.0.1:4840 |
| Buffer agent | Queues data on disk and forwards it to the historian | 4053 (health http://127.0.0.1:4054/) |
| OPC UA collector | Reads the simulator and writes through the agent (dataset **PremPlantUA**) | health http://127.0.0.1:4055/ |
| MCP adapter | The Historian MCP v1.1 interface for AI tools | http://127.0.0.1:4052/mcp |
| Describe service | Drafts calcs and displays with your local Ollama model | http://127.0.0.1:4060 |

Everything stays on this computer. The only network calls go to Ollama, and by default that's local too.

---

## 1. Before you install

You need two things:

1. **Windows 11** (or Windows 10), 64-bit.
2. **Ollama** from ollama.com, running, with at least one model pulled. Open a Command Prompt and run:

   ```
   ollama pull gpt-oss:20b
   ```

   **About models:** Describe was tuned on **gpt-oss:20b**, which needs about **16 GB of GPU memory**.
   Smaller models work, but they draft noticeably worse. That's expected and is **not a bug**, so
   please don't report a weak draft from a small model as one. Note which model you used in every
   Describe report.

## 2. Install

1. **Unblock the zip before you extract it.** Right-click the zip, choose **Properties**, tick
   **Unblock** and click OK. This saves you a Windows warning on every file.
2. Extract the zip anywhere, for example `Downloads`.
3. Open the extracted folder and double-click **Setup.cmd**.
   - If Windows says *"Windows protected your PC"*, click **More info**, then **Run anyway**. The
     package isn't signed, which is normal for a QA build.
4. Setup checks each prerequisite. If something is missing, it says so in plain words with the exact
   fix, and changes nothing until it's fixed.
5. Setup shows the **model menu**: the models you have pulled, each with its size and whether it is
   likely to fit your GPU. Type a number, or press **Enter** to keep the current model.

Setup installs into `%LOCALAPPDATA%\PremHist-QA` and creates these shortcuts:

- **Start menu > PremHist QA**: *Start PremHist*, *Stop PremHist*, *Open PremHist*,
  *Switch Describe model*, *Show logs* and *Uninstall PremHist QA*.
- **Desktop**: *Start PremHist* and *Open PremHist*.

Running Setup again is safe. It updates the program and keeps your data and your model choice. To
install a new build, do the same thing: unzip the new package and run its Setup.cmd. If PremHist is
running, Setup stops it first.

## 3. Start, use, stop

- **Start PremHist** starts every part in order and checks each one is healthy before starting the
  next. It then prints a status table with every part, its state and the Describe model in use, and
  opens the viewer. A later start takes about 10-20 seconds. The **first** start takes longer -
  usually one to two minutes - because it also reads the simulator's 88 tags and adds the example
  plant, and it waits for the first tag values before seeding.
- In the viewer, the **PremPlantUA** tags fill with live data within a few seconds.
- **Stop PremHist** stops exactly the parts that Start PremHist started, and stops the historian
  cleanly. Your data stays.
- **Open PremHist** opens the viewer, http://127.0.0.1:4050.

**If the viewer doesn't open.** The historian listens on `127.0.0.1` only. On some PCs the name
`localhost` resolves to the IPv6 address `::1` first, or goes through a system proxy with no
loopback bypass, and then `http://localhost:4050` cannot connect even though PremHist is running
and the status table says `healthy`. Use **http://127.0.0.1:4050** instead — Start PremHist checks
this and prints the address that works. If neither opens, see section 10.

After a reboot, just run **Start PremHist** again. Nothing starts automatically.

**Examples to start from.** Start PremHist also adds a small example plant (each start adds only
what's missing, so your own changes are kept):

- **An asset hierarchy** (the **Assets** side panel): *Pump Station* with ten pumps, *Tank Farm*
  with 30 tanks and *Electrical* with four feeders, on three templates. Pumps P-505 to P-510 have no
  vibration sensor, and *Retired Meter* points at a deleted tag, on purpose.
- **Four displays** (the **Displays** tab): *Pump Station Overview* (click a pump to open its
  faceplate), *Pump Faceplate* (switch pumps with the element picker), *Tank Farm* and *Electrical
  Feeders*.
- **Four calcs** (the **Calcs** tab): *Flow Deviation*, *Bearing Temp 15m Average* and *Tank Farm
  Average Level* are approved and write a value every minute; *Pump Daily Run Hours* is left as a
  **draft** so you can try the dry run and approval yourself.

If you archive or retire an example, it stays that way. To get the full set back, uninstall with
data deleted and set up again.

From a PowerShell window, the same scripts take options (they live in `%LOCALAPPDATA%\PremHist-QA`):

```
.\start-premhist-qa.ps1 -Model qwen3:8b    # use this model for Describe (saved)
.\start-premhist-qa.ps1 -NoDescribe        # without the Describe service
.\start-premhist-qa.ps1 -Pump              # also run the gRPC data pump (a second live dataset, PremPlant)
.\stop-premhist-qa.ps1
```

If PowerShell refuses to run a script, start it like this:
`powershell -ExecutionPolicy Bypass -File .\start-premhist-qa.ps1`

## 4. Switch the Describe model

Use **Start menu > PremHist QA > Switch Describe model**. It shows the same menu as Setup, saves your
choice and restarts **only** the Describe service. Nothing else restarts, and the next Describe uses
the new model. The status table and the two Describe logs (`logs\calc_describe_log.jsonl` and
`logs\display_describe_log.jsonl`) all show which model was used.

If you pull a new model while PremHist is running, run Switch Describe model to pick it.

## 5. If Ollama isn't running

Everything except Describe keeps working. Describe tells you plainly that the model isn't reachable.
Start Ollama, and Describe works again without restarting PremHist.

## 6. Logs and where things live

Everything is under `%LOCALAPPDATA%\PremHist-QA`. **Show logs** opens the `logs` folder.

| Path | Contents |
|---|---|
| `logs\<part>.log`, `logs\<part>.err.log` | The output of each part for the current run (`server`, `sim`, `mcp`, `agent`, `collector`, `describe`, `pump`). The previous run is kept as `*.prev.log`. |
| `logs\calc_describe_log.jsonl` | One line per calc Describe: your request, the outcome, the model and how long it took. |
| `logs\display_describe_log.jsonl` | The same, one line per display Describe. `outcome` is `draft`, `edit`, `no_change` (Describe deliberately drew nothing), `refusal`, `bad_request` or `error`; `symbols` and `glyphs` say what was drawn, and `missing` lists the words in your request that nothing in the historian matched. The drawn document itself is not logged — only the counts. |
| `logs\collector-browse.err.log` | The first start's tag discovery from the simulator. |
| `logs\seed.log`, `logs\seed.err.log` | Adding the example hierarchy, displays and calcs on each start. |
| `logs\seedlate.log`, `logs\seedlate.err.log` | The pass that binds simulator tags which reported late. |
| `data\` | The historian archive, the agent queue, the collector state and the simulator status. |
| `qa-config.json` | Ports, Ollama address and Describe model. |
| `run\pids.json` | The processes Start PremHist started. Stop uses only these. |

Both Describe logs rotate: at 8 MB the file becomes `*.prev.jsonl` and a fresh one starts, so at most two generations exist per engine and zipping `logs` for a bug report stays practical. Set `PREMALYTICS_DESCRIBE_LOG_MAX_MB` to change the size, or to `off` to keep the whole history.

To read those logs rather than squint at them, run **`tools\describe-report.cmd`**. It prints how many Describes ran, the mix of outcomes, median and p95 seconds, anything that went over the drafting budget, the words in your requests that nothing in the plant matched, and every refusal and error with its reason. `--since 2026-11-01` narrows the window, `--csv report` writes a spreadsheet, `--json` gives machine-readable output. It reads only, and needs no running PremHist.

If Describe is misbehaving and you want one answer rather than a hunt, POST to **`/api/describe/selftest`** (or just run `tools\diagnose-describe.ps1`, which now calls it for you). It reports whether both engines import, whether this process can reach PremHist, what each engine's grounding found for a canned request, the plant index cache, and whether the model you picked is actually pulled in Ollama. It makes no model call and writes nothing, so it takes a second rather than a minute.

`GET /health` also now reports the version, how long the service has been up, and the plant index cache - including whether the index was **warmed at startup**. The warm is what stops the first calc Describe after a restart from reading the whole plant before it begins; the start script configures it, and `/health` names the user it warmed for, because the cache is per user.

## 7. Reporting a bug

Include:

1. what you did, what you expected and what happened, with a screenshot if it's visual;
2. the **version**, the first line of `VERSION.txt`;
3. the **Describe model**, for anything about Describe;
4. a zip of the **`logs`** folder. Don't zip `data`, which can be large, unless asked.

## 8. Uninstall

Use **Start menu > PremHist QA > Uninstall PremHist QA**, or run `Setup.cmd -Uninstall` from the
package. It stops PremHist, removes the shortcuts and asks before deleting your data. Type `YES` to
delete the data; press Enter to keep it.

## 8a. Asset connections, and the data check on a draft

Two things Describe can now use that PremHist's own model does not give it. Both are off-by-default
in the sense that matters: with nothing configured, nothing changes.

### What joins what

PremHist's asset model holds **containment only** — an element has a parent, and that is the only
edge. So the engine could not know whether the pipe it was drawing exists, and "what feeds Tank 2"
had no answer: a tank's inlets are its siblings, not its children.

Describe now reads peer relations from two places, merging and de-duplicating both:

1. **An attribute that names another element.** Give the Pump template an attribute such as
   `Discharges To`, `Fed By`, `Upstream`, `Outlet` or `Connected To`, and set its value on an
   element to the other asset's **full path** (`/PremPlant/Pump Station/Tank T-2`) or its name.
   PremHist already stores this; nothing read it before. An attribute carrying **units**, or one
   bound to a **tag**, is a measurement and is never read as a reference — so `Feed Rate` and
   `Discharge Pressure` are left alone.
2. **A declared file**, for a plant that does not model topology in attributes at all. Put a
   `connections.json` beside `describe\`, or point `ORCH_ASSET_LINKS` at one:

   ```json
   {"links": [{"from": "/PremPlant/Pump Station/Pump P-501",
               "to":   "/PremPlant/Pump Station/Tank T-2",
               "rel":  "feeds", "label": "process"}]}
   ```

   `rel` may be left out (it defaults to `feeds`); `connected to` makes a symmetric link.

What this changes: both prompts gain a `CONNECTIONS` block, and a drafted pipe between two assets
the plant records as **not** joined gets a note — a note, never a refusal, since a request may
legitimately draw a line the asset model does not hold. The note is only raised when **both** ends
already appear in the topology: an asset with no connections modelled says nothing by their absence.

**Asking about function, not structure.** A request that asks which way things flow — "the total
flow into T-2", "what feeds the header", "everything downstream of P-501", "draw the feed system
for Tank 2" — now walks the graph. For calcs that means the inlets appear in the prompt; for
displays it also **grounds the connected assets the request never named**, reading at most 12 of
them, so a feed system can be drawn without listing every pump by hand. A request that asks
nothing about topology does none of this and costs nothing.

Words that name equipment (`header`, `train`, `loop`, `circuit`) deliberately do **not** trigger
it: "the header pressure" is a measurement, not a question about what joins what.

A reference that resolves to nothing, or to two assets at once, is **reported** — in the selftest's
`connections` step and its warnings. A path typo is a visible fault, not a silently missing edge.

### What the data says about a draft

`POST /api/v1/calcs/validate` judges the **document**: functions, units, windows. It cannot see a
stored sample, so a calc can validate cleanly and still duplicate one of your 180 existing calcs,
or sit on an asset that has raised nothing in a month. After a draft validates, Describe now adds
an `evidence` block and folds its findings into the draft's notes:

- **Duplicates** — a calc of the same name, or one writing the same output on the same scope.
  **Displays get the same check**: `GET /api/v1/displays` is asked twice, once with
  `archived=true`, because an archived display still collides on name and PremHist would refuse
  the save. (The calc list is asked for archived too, and tolerates a historian that does not
  support the flag.)
- **History** (`GET /api/v1/frames`, shipped since the first release and never called by anything)
  — what this calc, or this equipment, has actually produced in the last 7 days. A zero is only
  reported when the historian records frames somewhere, so "nothing on this asset" means something.
- **A dry run** — the draft itself over stored history. **Off by default**, because
  `POST /api/v1/calcs/dry_run` is the one call that is not read-only: PremHist keeps the run's id so
  `approve` can quote it. Set `ORCH_CALC_DRY_RUN=1` to allow it. Until you do, the client *refuses*
  it in the transport, so read-only is enforced rather than assumed.

Nothing here can fail a draft, change a document, or raise an alert. It is bounded to seven round
trips inside six seconds, and whatever it could not read it says so instead of guessing.

| Variable | Default | What it does |
| --- | --- | --- |
| `ORCH_ASSET_LINKS` | unset | path to a declared `connections.json` |
| `ORCH_CALC_EVIDENCE` | on | set `0` to skip the whole data check |
| `ORCH_CALC_EVIDENCE_WINDOW` | `-7d` | how far back history is read |
| `ORCH_CALC_EVIDENCE_BUDGET_S` | `6` | wall-clock ceiling for the pass |
| `ORCH_CALC_DRY_RUN` | off | allow the dry run (the one non-read-only call) |

`GET /api/v1/health` shows what is configured, under `features`; `POST /api/describe/selftest`
shows the counts, under the `connections` and `evidence` steps.

Findings now also go into the outcome log as counts, so `tools\describe-report.py` can answer
*how many drafts in this pass duplicated a calc that already existed* — which the notes could
describe but nothing could count.

## 8b. How much of a large plant Describe sees

Two different limits, and they are worth telling apart. One decides what the engine **knows**; the
others decide what the prompt **shows**. Only the second kind costs tokens.

| Setting | Default | Was | What it limits |
| --- | --- | --- | --- |
| `ORCH_PLANT_INDEX_MAX` | 2000 | 300 | elements read into the plant index |
| `ORCH_PLANT_INDEX_READERS` | 8 | 1 (serial) | element reads in flight at once |
| `ORCH_DISPLAY_MAX_ELEMENTS` | 80 | 40 | elements the display prompt lists |
| `ORCH_DISPLAY_MAX_TAGS` | 80 | 80 | tags the display prompt lists |
| `ORCH_DISPLAY_MAX_IMAGES` | 40 | 40 | library image names shown |
| `ORCH_ASSET_MAP_LINES` | 40 | 40 | lines in the calc asset map |
| `ORCH_CONNECTION_LINES` | 30 | 30 | connections listed in either prompt |

The index cap went from 300 to 2000 because the reads are no longer serial. They were one
`await` per element, so a 300-element plant cost 300 sequential round trips and 2000 was not
worth attempting; they now run `ORCH_PLANT_INDEX_READERS` at a time, which measured **4–5× faster**
on a 600-element plant. Combined with the version-keyed cache from r17, a large plant is read once
per change rather than once a minute.

Raising what is **shown** is safer than it sounds because those lists are already ordered
best-first — the display's element list is named elements, then their children, then siblings,
then by how many request words they hit — so a higher cap shows more of a ranked list, not a
longer arbitrary one. Every cap still says out loud when it bites.

If a prompt gets too large for the model, Describe already reports `too_broad` and shrinks what it
sends; raising these lifts the ceiling, it does not remove that backstop.

## 8c. Checking that nothing else changed

Three tools, three different questions. Run them in this order after applying a patch:

| Tool | Answers | Needs |
| --- | --- | --- |
| `tools\verify-fixes.py` | did the patch land on this machine? | nothing |
| `tools\run-tests.py` | does each part of the code behave? | nothing |
| `tools\diff-test.py` | **did anything change that was not meant to?** | a copy of the pre-patch code |

The third is the one a test written beside a fix can never answer. Such a test inherits its
author's assumptions, so it checks what they already thought of; this runs the old code beside
the new one on the same inputs and reports every disagreement that is not a documented fix.

```
python-describe\python.exe tools\diff-test.py            against the oldest backup
python-describe\python.exe tools\diff-test.py --list     what it could compare against
python-describe\python.exe tools\diff-test.py --against DIR
```

It finds its reference by itself: `apply-patch.ps1` writes a `backup-<timestamp>` folder every
time it replaces a file, so the **oldest** one holds the code as it was before any of this was
applied. Point `--against` at a newer backup to compare two bundles instead. It reads that folder
and never writes to it — not even a `__pycache__`.

A module the reference does not have is named and skipped, not treated as a failure: files this
package added have no original by definition.

This is the check that caught the worst defect of the whole review — a log field cap that was
quietly turning `[{"a": 1}]` into `["{\"a\": 1}\"]`. Every test written for that cap was about
*size*, so none of them could see a *type* change.

## 9. Known limits of this QA build

- **Unsigned.** Windows warns once (see section 2). This is normal for QA.
- **One PremHist QA per PC** on the default ports. If something else uses ports 4050-4055, 4060 or
  4840 (another PremHist, for example), install with other ports: `Setup.cmd -BasePort 5050` (gives
  5050-5055, Describe 5060, OPC UA 5840). After changing ports on an existing install, delete
  `data\agent` before starting, because the agent remembers the old historian address.
- **The OPC UA chain uses security None** (local simulator only).
- **Describe quality depends on the model** (see section 1). Drafting can take a minute or more on a
  smaller GPU.
- **Local only.** The viewer is at `127.0.0.1`; other PCs can't reach it. The name `localhost` is
  not used, because it does not reach a service bound to the IPv4 loopback on every PC (see
  section 3).
- **Ollama on another PC:** `Setup.cmd -OllamaUrl http://<host>:11434`.
- **A display's `CONNECTIONS` block only covers the elements that request already grounded** (at
  most 40). It is derived from them at no extra cost rather than from a full plant index, so an
  edge to an asset the request did not mention is not shown. The block never claims to be complete.
- **Peer relations are derived, not stored.** PremHist has no connections endpoint (see 8a), so
  what Describe knows is what your attributes or `connections.json` say. Nothing writes them back.

## 10. The viewer will not open

Run these five in a PowerShell window; they tell apart the causes. Use `curl.exe`, not `curl` (in
PowerShell `curl` is an alias for something else).

```powershell
# 1. Is anything listening on 4050, and on which address?
Get-NetTCPConnection -State Listen -LocalPort 4050 |
    Select-Object LocalAddress, LocalPort, OwningProcess

# 2. Does the IPv4 loopback answer? (this is what Start PremHist health-checks)
curl.exe -sS -i http://127.0.0.1:4050/api/v1/health

# 3. Does the name answer?
curl.exe -sS -i http://localhost:4050/api/v1/health

# 4. How does the name resolve, and is a proxy in the way?
Resolve-DnsName localhost | Select-Object Name, Type, IPAddress
netsh winhttp show proxy
Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings' |
    Select-Object ProxyEnable, ProxyServer, ProxyOverride

# 5. What does PremHist think is running, and did the historian say anything?
Get-Content "$env:LOCALAPPDATA\PremHist-QA\run\pids.json"
Get-Content "$env:LOCALAPPDATA\PremHist-QA\logs\server.err.log" -Tail 30
```

| What you see | What it is | What to do |
|---|---|---|
| 2 answers, 3 does not | `localhost` does not reach the IPv4 loopback on this PC (`::1` first, or a proxy with no loopback bypass) | Use `http://127.0.0.1:4050`. Add `localhost;127.0.0.1` to the proxy bypass list if there is a proxy. |
| 1 lists no listener | The historian is not running, whatever the status table said | Read `server.err.log` (step 5), then Stop PremHist and start again |
| 1 lists a listener owned by an unexpected program | Something else holds 4050 | Stop it, or reinstall on other ports: `Setup.cmd -BasePort 5050` |
| 2 and 3 both fail but 1 lists `ph-server` | Security software or a proxy is intercepting loopback | Exempt `ph-server.exe` and the loopback addresses |
| Start PremHist said "already running" | Parts from an earlier run are still alive | Stop PremHist, then start again |

Include the output of all five when reporting it (section 7).
