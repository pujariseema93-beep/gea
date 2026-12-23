# Gea

**A workspace with rooms you can trust.**

Spaces for different parts of your life, apps that run sandboxed, and permissions that are
enforced by something other than good intentions. Local-first, offline-capable, AGPL.

> Earlier versions of this README called Gea a "web OS". It isn't one — there is no app store,
> no third-party apps, no window manager in the browser. What it does have is a boundary that is
> real and visible, which is rarer and more useful. The name stays; the overclaim doesn't.

---

## Start here — what's in this repository

Three generations of the same idea. Only the first two are current.

| File | What it is | Status |
|---|---|---|
| **`Gea.html`** | **The app.** One self-contained file: spaces, sandboxed apps, grants, audit, search, files, backup. | **current** |
| **`gea_agent.py`** | **The host.** Stdlib Python: system stats, Android bridge, phone bridge. | **current** |
| `index.html` + `spacesd.py` | The first desktop shell and its local service. Kept for reference; it still works. | earlier |
| `test_spacesd.py` | 28 assertions for `spacesd.py`. | earlier |
| `LICENSE` | AGPL-3.0. | — |

If you only open one thing, open `Gea.html`.

---

## The app: `Gea.html`

A single file with no dependencies and no build step. Open it in a browser and it runs; there is
nothing to install.

**On a phone**, tap it in a file manager or open `file:///sdcard/Download/Gea.html` in Chrome.
Some Android file previewers open `.html` without running scripts, in which case you get a static
page and no cards — the file prints a notice saying so. Use a browser.

**With a host**, open it from the agent instead (`http://<host>:8790`), which turns on real files,
system stats, and the Android and Phone panels.

### What's in it

- **Spaces** — Work, Personal, Lab. Separate files, separate grants, separate audit trail.
- **Apps** — Notes, Files, Assistant, Clock, System, Phone, Android. Each one requests specific
  permissions, and you see them before you install.
- **Drawer and search** — all apps in one sheet; search apps and files together.
- **History** — every allow and every refusal, grouped by day.
- **Files** — browse, read, create and delete inside the current space.
- **Backup** — export everything to a JSON file, import it into a later version.

### Permissions

Every capability is off unless granted, per space, at install time. Revoking takes effect on the
next call.

| Permission | Grants |
|---|---|
| `fs.list` / `fs.read` / `fs.write` / `fs.delete` | file access, inside one space only |
| `ai.chat` | send prompts to the model with your key |
| `ui.notify` | show a notification |
| `sys.read` | read CPU, memory, disk, temperatures, process names |
| `android.list` / `android.launch` / `android.surface` | the host's Waydroid subsystem |
| `phone.notifications` / `phone.apps` / `phone.screen` | the phone endpoint |

**There is no permission to kill a process, change a setting, or run a command.** Those endpoints
do not exist in the agent, so they cannot be granted by mistake.

---

## The host: `gea_agent.py`

```sh
python3 gea_agent.py --port 8790                    # serve the API
python3 gea_agent.py --port 8790 --ui Gea.html      # and the app too
python3 gea_agent.py --host 0.0.0.0 --port 8790 --ui Gea.html   # reachable from your phone
```

Stdlib only. Binds loopback by default.

| Endpoint | What it does |
|---|---|
| `GET /api/sys/snapshot` | CPU, memory, disk, temps, top processes — **read-only** |
| `GET /api/status` | agent health; whether Waydroid is present and running |
| `GET /api/apps` | Android packages, via Waydroid |
| `POST /api/launch` | start an Android app |
| `GET /api/frame` | one PNG of the Android session |
| `GET /api/audit` | what the agent has done |

### The read-only guarantee

`grep -E "sys\.kill|os\.kill|proc\.terminate" gea_agent.py` returns nothing. There is no code path
that ends a process, changes a setting or stops a service — not a disabled one, none at all.

This follows Argus, the Windows task manager whose MCP interface lets a local AI read processes,
performance and history but never change anything. Same conclusion, reached separately: **the
assistant gets a narrow read surface, never a switch that changes the machine.**

---

## The earlier desktop shell

`index.html` + `spacesd.py` are the first version: a browser shell talking to a small local
service that keeps real files in per-space directories.

```sh
python3 spacesd.py --ui index.html
```

Then open <http://127.0.0.1:8471>. Endpoints: `/api/state`, `/api/fs`, `/api/write`,
`/api/policy`, `/api/audit`.

It still works. It is not where new work happens.

---

## What the code enforces

**Off unless granted.** A write in a space without the `files` grant is refused with 403, the file
is not created, and the refusal is written to the audit log. A refusal that leaves no trace is
indistinguishable from a bug.

**A path cannot leave its space.** Absolute paths and any parent-directory segment are refused
outright; a resolved-path containment check backs that up. An earlier version silently re-rooted
them inside the space, which is contained but hides caller bugs — an API boundary should refuse a
nonsense path, not quietly reinterpret it.

**Apps cannot reach past the broker.** Web apps run in an iframe with `sandbox="allow-scripts"` and
no `allow-same-origin`, so they sit at a null origin: no access to the shell's DOM, globals or
storage. Every call is a `postMessage` RPC checked against the grant the **host** stored at
install. The manifest is never consulted at runtime, so an app cannot widen its own scope by
editing anything it controls.

---

## Not here yet, on purpose

**Authentication.** The agent has none. Run it with `--host 0.0.0.0` on a shared network and
anyone on that network can read your spaces, write files and read the audit log. A pairing token
is designed and not built. Until it exists, treat the agent as local-only.

**No shell execution.** No way to run a command from the UI or from an app.

**No network egress policy.** The `network` grant is recorded but not enforced at the kernel level.

**No multi-user, no sync.** Spaces are per-browser (or per-host). Export and import are how data
moves between devices.

Each of these should arrive with its policy check already written rather than bolted on afterwards.

---

## Tests

```sh
python3 test_spacesd.py     # 28 assertions for the earlier service
```

Run by `.github/workflows/ci.yml` on two Python versions, alongside checks that the shell is
genuinely self-contained, that its JS parses, and that its tags balance.

The agent's `/api/sys/snapshot` and `/api/phone/*` contracts were tested during development
against a live server and a mock; those tests are not committed yet. That is a gap, stated rather
than hidden.

---

## Credit

The idea of a browser-native OS with separated workspaces was inspired by
**[WarmWind OS](https://warmwind.com/)**, which does something related and quite different: a
custom Linux distribution server-side, streaming a desktop to the browser over Wayland and VNC,
sold per work-hour.

Gea takes the opposite trade-off on purpose. No streaming, no server, no account — a native web
shell talking to a local service. That's what makes free, offline and private possible here, and
it's also what it can't do: it runs web-shaped things, not arbitrary desktop applications.

The read-only AI interface follows **[Argus](https://github.com/Ray-lea/Argus)**, which reached the
same conclusion for its MCP access on Windows.

No code was taken from either. The inspiration is the idea, and it's credited because that's cheap
and honest.

---

## Licence

**GNU Affero General Public License v3.0** — see [LICENSE](LICENSE).

AGPL means: use it, change it, self-host it, ship it — but if you run a modified version as a
network service, you have to publish your changes. That's deliberate. The whole point of this
project is that it stays yours and stays open, including against the business model of streaming
other people's computers back to them.

Contributions are accepted under AGPL-3.0. By opening a pull request you agree your contribution
is licensed under the same terms.


