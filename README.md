# HWF Studio (硬件工坊)

KiCad 10 hardware-design workspace for [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) (`dsh`).

HWF Studio keeps hardware design facts in a `hw/` folder next to your KiCad project, gives the
DeepSeek Harness agent tools to read and update them, and adds a **硬件工坊** entry in the DSH
sidebar that opens a local workbench: schematic annotations, PCB preferences / regions / guides,
AI prompt files, the task mailbox, and reviewable PCB changes with DRC checks.

![Schematic unit annotation](docs/screenshots/units.png)

## What it does

- **Sidebar workspace** — a local HTTP page (`http://127.0.0.1:8766/`) embedded in the DSH panel.
  KiCad renders the canvases via `kicad-cli`; schematic pins, hierarchical sheet pins and labels
  are clickable connection points.
- **Unit annotations** — critical signals, loops, power pins, layout/route notes per unit.
- **DB-backed design facts** — project and PCB preferences, regions and guides drawn on the board,
  schematic-authoritative netlist checks, and auto-filled unit candidates.
- **Prompt studio** — preview / edit / save per-scope prompts (`sch`/`pcb` × `global`/`unit`/`custom`)
  and a `prompt.rewrite` task type for AI rewrites.
- **Task mailbox** — writes `hw/tasks/req-*.json`; the host plugin delivers them to the Session bound
  to the project and (when `autoClaim` is enabled) never re-delivers an already accepted task.
- **Reviewable PCB changes** — an agent writes `hw/changes/<id>/preview.kicad_pcb` + `diff.json`;
  the board canvas highlights added tracks/vias in pink, shows before/after DRC, and lets a human
  accept or reject the change. Only the accepted preview is written back to the real board.
- **Checks** — `kicad-cli` ERC/DRC summaries, schematic-vs-PCB netlist comparison.
- **Agent skill** — `hardware-design-sop`: a seven-step hardware workflow, file contract, and review gates.
- **12 host tools** — project create/status, memory read/write, unit list/update, prompt build, task
  create/list, binding, ERC, DRC.

## Requirements

- Windows (the Studio helpers and KiCad auto-detection are Windows-first);
- KiCad **10** installed locally (provides `kicad-cli.exe` and a bundled Python 3.11);
- DeepSeek Harness, tested with 0.2.2-rc.5 and newer;
- Optional: network access once, if you want the live-KiCad IPC environment
  (`kicad-python` / kiPy). Without it, the Studio uses file-based board parsing.

## Install

### 1. Add the plugin to DeepSeek Harness

From the DSH shell (Web profile):

```sh
dsh plugin --profile web add github:YugosStiano/dsh-hwforge
```

On DSH Desktop use **Plugins** and add the same source (`github:YugosStiano/dsh-hwforge`), or
download a release and install from the local directory. Restart DSH after enabling it.

### 2. Optional: KiCad IPC environment

The Studio starts automatically using KiCad's bundled Python. To enable live-KiCad IPC (moving
components in an open KiCad window, refilling zones there), run once:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

This creates `%LOCALAPPDATA%\HWF\venv` from KiCad's Python and installs `kicad-python==0.9.3`
(needs internet). The plugin picks that environment up automatically.

### 3. Open a project

In the sidebar click **硬件工坊**, then **打开** and pick the folder that contains your
`.kicad_pro` / `.kicad_sch` / `.kicad_pcb` files (or **新建** to create a fresh HWF workspace).

## Using it

1. Annotate units in **单元标注** — click any pin on the schematic canvas to add it to a signal,
   loop, or power-pin row. Annotations are merged into per-unit prompts.
2. In **PCB 偏好**, add board-level rules (thickness, layer count, stack-up, power layers, copper
   weight). **区域与指引** stores board polygons and routing guides drawn on the canvas.
3. In **提示词**, choose target (`原理图`/`PCB`) and scope, preview the generated prompt, edit it if
   needed and save, or send a `prompt.rewrite` task to the bound Session.
4. Bind a Session from the header: **绑定智能体** installs the soul into `hw/agents/hwf-agent.md`,
   records the session id in `hw/hw.json`, and copies a start prompt to your clipboard.
5. In the Session, the agent uses the project tools. When it produces a PCB change it writes a
   preview board and diff under `hw/changes/`. Back in **区域与指引**, click **最新更改**: added
   routes and vias are highlighted, the DRC gate is shown, and **接收更改 / 拒绝更改** decides whether
   the preview is written back.

## Project data contract

```
<kicad project>/
├─ *.kicad_sch, *.kicad_pcb, *.kicad_pro
└─ hw/
   ├─ hw.json                 # name, binding, workflow, project preferences
   ├─ memory/                 # 6 design-fact files (requirements, solution, selection, BOM, block diagram, review log)
   ├─ units/<id>/unit.json    # signals, loops, power pins, notes
   ├─ pcb/layout.json         # PCB preferences, regions, guides, scope
   ├─ prompts/                # sch|pcb-*.md generated / edited prompts
   ├─ tasks/                  # req-*.json task mailbox
   ├─ changes/<id>/           # preview.kicad_pcb, diff.json, DRC reports
   ├─ agents/hwf-agent.md     # agent soul
   └─ cache/, backup/, events.jsonl
```

The full workflow lives in the bundled skill `hardware-design-sop` (`skill/hardware-design-sop/SKILL.md`).

## Configuration

Plugin config (`cordis.patch.yml` row `hwforge`):

| Field | Default | Meaning |
|---|---|---|
| `projectRoots` | `[]` | Extra project roots to watch for mailbox tasks (the current project is always registered) |
| `pollMs` | `1000` | Task mailbox poll interval |
| `autoClaim` | `true` | Automatically deliver pending tasks to the bound Session |
| `maxAttempts` | `3` | Delivery attempts before a task is marked `blocked` |
| `kicadCliPath` | `''` | Explicit `kicad-cli.exe`; empty = auto-detect under `C:`/`D:` `Program Files\KiCad\*` |

Studio server settings (environment variables):

| Variable | Default | Meaning |
|---|---|---|
| `HWF_STUDIO_HOST` | `127.0.0.1` | Bind address. Set `0.0.0.0` to expose the UI to your LAN (no authentication — use only on a trusted network). |
| `HWF_STUDIO_PORT` | `8766` | Local HTTP port |
| `HWF_KICAD_CLI`, `HWF_KICAD_EXE` | auto | Override KiCad binaries |
| `HWF_PYTHON` | auto | Override the Python used by Studio |

## Privacy and security

- Everything runs locally. No telemetry or network calls are made by the plugin itself; the only
  optional download is `install.ps1` installing `kicad-python` from PyPI.
- The Studio web UI listens on `127.0.0.1` by default. LAN exposure is opt-in and unauthenticated.
- The plugin reads/writes files under the chosen project and `%LOCALAPPDATA%\HWF` (plus the
  `~/.dsh/hwforge` registry/cache for the mailbox watcher) through the normal DSH permissions.
- Like any DSH plugin it runs with your user permissions; review the code before installing.

## Development

```
dsh-hwforge/
├─ index.js, client.js, src/, skill/, templates/, locale/, docs/   # DSH bundle
├─ plugin/
│  ├─ hwforge/            # Python package: studio (HTTP + UI), pcb (parsers, router, prompts), flow
│  ├─ agents/hwf-agent.md # soul installed by the Studio binding action
│  └─ requirements.txt    # optional kicad-python
├─ install.ps1            # optional IPC venv
└─ LICENSE                # MIT
```

- The Python Studio only needs the standard library for file-based features (KiCad's Python or any
  Python 3.11+). `kicad-python` is only required for live IPC.
- Node ≥ 20 for the bundle. No build step.
- Quick checks:
  `node --check index.js && node --check client.js`;
  `python -m py_compile plugin/hwforge/studio/server.py`.

## License

MIT © 2026 YugosStiano
