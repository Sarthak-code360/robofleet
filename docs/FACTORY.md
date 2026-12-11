# Autonomous factory

The central model (Qwen3.8-27B) is the factory's brain. People ask it for work in plain English. It starts the right
machine, watches the job, and when the job needs something physical done, such as collecting a finished print, it
picks the best robot and sends that robot the task. Each robot's own local AI/controller does the physical work.

```
 user: "print the rocket nose cone"
        │
        ▼
 ┌──────────────────────────────┐   checks every decision in code
 │  Factory brain (robofleet)   │── model picks machine + file ──► PRINTER-1 (Bambu A1)
 │  central Qwen3.8-27B         │◄─ watches progress ──────────────┘
 │                              │
 │  print done → "collect part" │── model picks robot by distance,
 │  task                        │   battery, workload (checked; rules as fallback)
 └──────────────┬───────────────┘
   heartbeat ▲  │ task / instructions
             │  ▼
   RBT-001 … RBT-010  ──► robot's local VLA / controller does the pick-and-place
```

This follows the multi-robot architecture: robots send their state (identity, location, battery, task status) to
the central model, and the central model sends task instructions back. The parts map as follows:

| Architecture | robofleet |
|---|---|
| Central vision-language model | `robofleet factory serve` with Qwen as `VLM_BASE_URL` |
| Observation tokens + metadata from robots | robot heartbeats: zone, battery, status (+ any extra fields) |
| Task instructions to robots | the task in the heartbeat reply (`instruction`, `from_zone`, `to_zone`) |
| Robot's own VLA model | the command `robofleet robot run --exec` starts per task (e.g. SO-101 `run_fast.sh`) |
| Description file interface | the factory file (`examples/rocket_factory/factory.json`) |
| Developer APIs | the HTTP API below, and the Python SDK |

## Demo: rocket manufacturing factory

**What it shows:** a full build of a sounding rocket, run by the factory on its own.

| Stage | Station (zone) | Makes |
|---|---|---|
| 1 | Bambu Lab A1 3D printer (Print Bay) | nose cone, 4 fins, avionics bay |
| 1 | CNC Mill (CNC Machining) | engine mount, nozzle insert |
| 1 | Robotic Welder (Welding Bay) | fuel tank |
| 1 | Composite Layup Cell (Composite Shop) | body tube |
| 2 | Final Assembly Station (Final Assembly) | the assembled rocket, once all its stage-1 parts have arrived |
| 3 | Paint Booth | paint and livery |
| 4 | Quality Inspection (Quality Lab) | inspection, then the rocket goes to the Shipping Dock |

Robots carry each finished part to the next station: stage-1 parts go to Final Assembly, and so on. The product is
defined once in the factory file (`products` → "Sounding Rocket"), so "make 2 rockets" knows everything a rocket
needs.

### 1. Try it in simulation (no printer, no robots, no model)

```sh
robofleet factory serve --config examples/rocket_factory/factory.json --simulate-machines --simulate-robots --offline
```

Open **http://localhost:8080**. On **Production**, type "Sounding Rocket" as the product (the parts fill in
automatically), set the target and press **Run Factory**. Or, on the **Overview**, tell StarForge AI "make 2
rockets" or "print a rocket fin".

### 2. With Qwen as the brain

Start the model first (see [MODEL_SETUP.md](MODEL_SETUP.md)), then drop `--offline`:

```sh
export VLM_BASE_URL=http://localhost:8000/v1 VLM_MODEL=qwen VLM_THINKING=off
robofleet factory serve --config examples/rocket_factory/factory.json --simulate-machines
```

Qwen now decides which machine and file match the request and which robot collects the part. Every decision is
checked in code, so a made-up file, a busy machine, or a robot with too little battery is rejected. If the model
fails or is unreachable, keyword matching and the nearest-robot rules take over, so the factory keeps working.

On a 24 GB Mac each decision takes from a few seconds to about a minute, depending on how many robots are online.
Set `"dispatch": "rules"` in the factory file to let only the requests go through the model.

### 3. With the real printer

1. Set up the printer and `config/printer.json` ([PRINTER_SETUP.md](PRINTER_SETUP.md)).
2. Export sliced files with clear names into `prints/`, e.g. `rocket_nose_cone.gcode.3mf`,
   `rocket_fin.gcode.3mf`. The model chooses by file name.
3. Run without `--simulate-machines`:
   ```sh
   robofleet factory serve --config examples/rocket_factory/factory.json
   ```
4. Request, check the bed is clear, then confirm (`robofleet factory confirm JOB-0001` or **Review & Start** in the dashboard).

The factory watches the printer every 10 s (`poll_seconds`) and creates the collect task when it reports `FINISH`.

### 4. With a real robot

Run one agent per robot, on the robot's computer or next to it. The agent sends heartbeats and runs a command for
each task. The command gets the task's text, so the robot's own model can carry it out:

```sh
# on the robot's computer, inside the so101-vlm-agent folder
export ROBOFLEET_SERVER=http://<factory-computer-ip>:8080
robofleet robot run --id RBT-001 --name "Humanoid 01" --zone "Final Assembly" \
  --exec 'bash real/run_fast.sh {instruction}'
```

- Placeholders: `{instruction}`, `{from_zone}`, `{to_zone}`, `{task_id}`, `{document}` (local path of the work
  instruction PDF, or empty). Values are shell-quoted for you.
- Exit code 0 means done, anything else means failed. The task's result shows in the dashboard.
- Start the factory with `--host 0.0.0.0` so robots on the network can reach it, and set a token (see Security).
- Simulated and real robots can run together. Any robot ID that sends a heartbeat joins the factory, even if it is
  not listed in the factory file.

## StarForge AI: the AI worker

The factory has its own AI worker, **StarForge AI** (the name is set by `assistant_name` in the factory file). It
runs on the central model (Qwen3.8-27B), but the dashboard only shows the StarForge name. Use the **StarForge AI**
card on the Overview and type what you need in plain words:

| You type | What happens |
|---|---|
| `print a rocket fin` | A free machine that has that file starts right away. When it finishes, the best robot collects the part. |
| `print the cap on PRINTER-2, RBT-003 delivers it` | Uses that machine and that robot. You can also pick them in the Machine and Robot menus under the message box. |
| `make 2 rockets` | Starts a production run of 10 units (see Production runs). |
| `move the aluminium sheets from Raw Materials to CNC Machining` | A robot task. |
| `what's the factory status?` · `which robots are available?` | An answer from the live factory data. |

The paperclip attaches a process PDF to the task, and the robot receives it. Progress of everything started from
the chat (print started, finished, robot assigned, picked up, delivered) is posted back as updates.

The AI worker also raises **alerts**: no machine is connected ("add a machine"), no machine has the file, every
suitable machine is busy, no robot can collect a finished part ("add a robot"), or a part has waited longer than
`robot_wait_alert_s` (default 90 s) for a robot.

Every choice the model makes is checked in code: the machine must exist, have the file, be idle, and not still
hold its previous part. If the model is offline, simple keyword matching keeps the chat working ("limited mode").

API: `POST /api/chat` `{"text", "machine_id"?, "robot_id"?, "document_id"?}`. The conversation is in `/api/state`
under `chat`.

## Machines

robofleet knows these stationary machines (`robofleet/factory/catalog.py`). **3D printers (Bambu Lab) are live**;
every other type runs as a realistic simulation until a real driver is added.

| Category | Machines |
|---|---|
| Additive | 3D printer (FDM) — **live**, resin 3D printer (SLA/MSLA) |
| Machining | CNC machine, CNC milling machine, CNC router, CNC lathe, lathe, drilling machine, surface grinder, wire EDM, band saw |
| Cutting | CO2 laser cutter / engraver, fiber laser, CNC plasma cutter, waterjet, sheet metal shear |
| Forming | press brake, hydraulic / stamping press, injection moulding machine, vacuum former, composite layup cell |
| Joining | spot welder (battery packs), welding robot (MIG/TIG), SMT pick-and-place, reflow oven |
| Assembly, finishing, quality, logistics | assembly station, heat-treatment furnace, paint / powder-coat booth, inspection / CMM, packaging station |

Each type lists the inputs a job needs: the print file for a 3D printer; G-code and material for a CNC; cut file,
material and thickness for a laser; pack layout, cell and nickel strip for a spot welder; and so on. Its stage
sets the build order: 1 make parts, 2 assemble, 3 finish, 4 inspect, 5 pack.

**Production with chosen machines.** In Production, step 4: enter the product and target quantity, then add
machines one by one. Each machine shows its inputs. For the 3D printer, choose or upload the `.gcode.3mf`.
If the factory has no machine of a chosen type yet, a simulated one is added automatically. Run Factory then makes
the target quantity: the live printer prints for real, and the robots (simulated) collect and deliver the parts.

API: `POST /api/runs` with `{"name", "target", "steps": [{"type" or "machine_id", "inputs": {...}}]}`;
`POST /api/machines/ensure` `{"type"}` returns a machine of that type, creating a simulated one if needed.

## Personalising StarForge AI

Add instructions to the factory file. They are added to StarForge's instructions on every message:

```json
"assistant_name": "StarForge AI",
"assistant_instructions": [
  "You work for a small rocket workshop. The Bambu Lab A1 is the only real (live) machine.",
  "Our printer uses PLA. Prints larger than 256 x 256 x 256 mm do not fit.",
  "Answer in plain words for people who are not engineers."
]
```

StarForge already receives the live factory state on every message: each machine with its type, whether it is
live or simulated, its state and files, and the robots and production runs.

**Printing from the chat.** "print a duck": if no file matches, StarForge reports each printer (idle, busy with
progress, offline, or holding a part) and asks for the model. Attach the sliced `.gcode.3mf` with 📎 (it is stored
on the printer) and send. If the printer is connected and free, it prints right away; otherwise StarForge says why.

## Activity: the robot episode viewer

The **Activity** tab shows one recorded robot episode on one screen, like a control-room wall, in the Starforge
look: robot cameras (head and wrist), the 3D robot model, the synchronized sensor timeline, joint states, gripper
force and tactile pads, the workflow, and the microphone, all on one playback clock (play, scrub, speed, A–B loop,
frame step; keys: space, ← →, `,` `.`, J/L, F for full screen, Esc to shrink an expanded panel). Pick any episode
at the top right.

The robot is the **Humanoid v1.1** (`src/robofleet/factory/static/models/humanoid.glb`). To update it from a new CAD
export:

```sh
pip install numpy trimesh fast-simplification
python scripts/humanoid_to_glb.py "Humanoid v1.1.obj" src/robofleet/factory/static/models/humanoid.glb 300000
```

The script splits the model into head, upper arms, forearms and hands by position and hangs them on shoulder,
elbow and wrist joints. Add `--debug-colours` to check the split.

## Operations dashboard

`robofleet factory serve` serves the dashboard at `http://<host>:8080/`.

| Tab | What you can do |
|---|---|
| Production | The page that opens first. **Set up once, then Run Factory**: (1) the workflow/process PDF, (2) the robots and (3) machines that are registered, (4) product name, target quantity, parts per unit and delivery zone. The right side tracks the run: progress, units produced against the target, throughput, time remaining, per-part counts and live activity. Pause, resume or stop at any time. |
| Overview | Robots ready, machines working, robot battery; the **StarForge AI** chat (type what you need, pick a machine or robot, attach a PDF); the Live card (parts delivered today, each machine's state, robots on the move); the factory floor. |
| Settings | Robots, Machines, Zones and Documents. Add robots (one or many, simulated or real) and machines (simulated or Bambu Lab) with a name and a location; technical fields are under "More options". **Click a machine** to see its print files, **upload a new file from your computer** (a sliced `.gcode.3mf`), press **Print** on any file, or delete uploaded files. |
| Activity | Updates (everything that happened, filterable) and Jobs (machine jobs and robot tasks). |

**Production runs.** A run makes `target` units of a product, each needing a set of parts (job files and how
many of each). While the run is active, the factory keeps every free machine busy with the part that is most
needed. A machine counts as free only after the robot has collected its previous part, so nothing piles up on a
print bed. Each finished part becomes a robot task with the process PDF attached, and a unit counts as produced
once all its parts are delivered. The run completes at the target. Three failed jobs in a row pause it.
If you tick no parts, the model picks them from the product name; without a model, file-name matching is used.
With real machines, "Operator approves every machine start" is on by default, so a person confirms the bed is
clear before each print.

```sh
curl -X POST localhost:8080/api/runs -d '{"name": "Actuator Assembly", "target": 12,
  "parts": {"rocket_nose_cone.gcode.3mf": 1, "rocket_fin.gcode.3mf": 1, "avionics_bay.gcode.3mf": 1},
  "document_id": "DOC-001", "approve_each_job": false}'
```

**Robot connections.** A *digital twin* robot is simulated inside the server, which is good for demos and for
planning. An *edge agent* is a real robot. Run the agent on or next to it; the dashboard shows the exact command:

```sh
robofleet robot run --server http://<factory-ip>:8080 --id RBT-011 --exec 'bash real/run_fast.sh {instruction}'
```

**Work instruction PDFs.** A PDF attached to a work order travels with the robot task. The agent downloads it to
`~/.robofleet/documents/` before running the task, and `{document}` in the `--exec` command is its local path, for
example `--exec 'python my_robot.py --task {instruction} --sop {document}'`. The model is told the document's name.

**Saved data.** Robots, machines and zones added in the dashboard, and uploaded documents, are kept in `--data-dir`
(default `data/`; it is git-ignored). Printer access codes are stored there (file mode 600) and never sent back to
the browser. Robots and machines from the factory file are shown as *factory file* and can only be removed there.

## The factory file

```json
{
  "name": "Rocket Manufacturing Factory",
  "type": "rocket manufacturing factory (sounding rockets)",
  "assistant_name": "StarForge AI",
  "zones": {"Print Bay": {"x": 0, "y": 0}, "Final Assembly": {"x": 10, "y": 10}, "Shipping Dock": {"x": 30, "y": 20},
            "Charging Dock": {"x": 10, "y": 20}},
  "chargers": ["Charging Dock"],
  "default_output_zone": "Shipping Dock",
  "rules": {"battery_reserve_pct": 20, "charge_threshold_pct": 25, "max_queued_tasks_per_robot": 1, "task_battery_cost": 5},
  "require_confirmation": false,
  "dispatch": "model",
  "robot_timeout_s": 15,
  "products": {
    "Sounding Rocket": {"parts": {"rocket_nose_cone.gcode.3mf": 1, "rocket_fin.gcode.3mf": 4,
                                  "rocket_final_assembly": 1}}
  },
  "machines": [
    {"id": "PRINTER-1", "name": "Bambu Lab A1", "type": "3d_printer", "driver": "bambu", "zone": "Print Bay",
     "config": "../../config/printer.json", "prints_dir": "../../prints", "poll_seconds": 10,
     "print_seconds": 20, "files": ["rocket_nose_cone.gcode.3mf", "rocket_fin.gcode.3mf"]},
    {"id": "ASSY-1", "name": "Final Assembly Station", "type": "assembly_station", "driver": "simulated",
     "zone": "Final Assembly", "cycle_seconds": 30, "files": ["rocket_final_assembly"]}
  ],
  "robots": [{"id": "RBT-001", "name": "Humanoid 01", "kind": "humanoid", "model": "Humanoid v1.1", "home_zone": "Final Assembly"}]
}
```

| Key | Meaning |
|---|---|
| `type` | The factory theme, e.g. rocket factory or welding factory. The model reads it. |
| `zones` | Named places with x/y positions in metres. Robot distances are computed from these. |
| `assistant_name` | The AI worker's name in the dashboard and chat (default "StarForge AI"). |
| `require_confirmation` | `false` (the example): machines start on their own, fully autonomous. `true`: a person approves every machine start (Review & Start). |
| `robot_wait_alert_s` | Alert when a finished part has waited this long for a robot (default 90). |
| `dispatch` | `model` (Qwen chooses robots, checked in code) or `rules` (nearest suitable robot, fastest). |
| `robot_timeout_s` | A robot with no heartbeat for this long goes `offline`, and its task goes back in the queue. |
| `showcase` | Optional 3D model on the Overview: `{"model": "../../model/rocket_assembly.glb", "title": "...", "caption": "..."}`. Use `.glb`; convert big CAD exports (OBJ/STEP) first, and keep them under ~20 MB. |
| `products` | The catalog: what one unit of each product needs (`parts`: job file → quantity). Used by Production and by "make 2 rockets". |
| `machines[].type` | `3d_printer`, `cnc_machine`, `welding_station`, `composite_cell` (stage 1), `assembly_station` (2), `paint_booth` (3), `inspection_station` (4). A later stage starts only when the unit's earlier-stage parts are delivered. `stage` overrides it. |
| `machines[].driver` | `bambu` (real 3D printer) or `simulated` (any type). `files` are the jobs it can do; `print_seconds` / `cycle_seconds` is the simulated time. |
| `robots` | Known robots. Optional: robots can also join by sending heartbeats. |

To set up a different factory, copy the file, rename the zones and add your machines and robots.

### Adding new kinds of machines

Machines share one small interface (`robofleet/factory/machines.py`): `describe()`, `list_files()`, `start(file)`
and `poll()`. A CNC, welding or soldering station needs a driver class that implements those four methods and an
entry in `DRIVERS`. The brain, checker, dispatch and dashboard work with it unchanged.

## HTTP API

| Method and path | Body | Returns |
|---|---|---|
| `GET /` | | dashboard |
| `GET /api/state` | | factory, zones, machines, robots, jobs, tasks, documents, machine history, events |
| `POST /api/requests` | `{"text", "document_id"?, "deliver_to"?, "priority"?: "normal"\|"urgent"}` | `{"ok", "summary", "job" or "task", "choice", "model"}` |
| `POST /api/jobs/<id>/confirm` | `{}` | the job |
| `POST /api/jobs/<id>/cancel` | `{}` | the job (only while awaiting approval) |
| `POST /api/robots` | `{"id"?, "name", "kind", "model", "home_zone", "payload_kg", "capabilities", "connection": "simulated"\|"agent", "battery", "count"}` | `{"robots": [...]}` |
| `DELETE /api/robots/<id>` | | the robot |
| `POST /api/robots/<id>/heartbeat` | `{"zone", "battery", "status": "idle"\|"busy"\|"charging"\|"fault", ...}` | `{"task": {...} or null, "messages": [...]}` |
| `POST /api/tasks/<id>/complete` | `{"robot_id", "ok": true, "note": ""}` | the task |
| `GET /api/machines/<id>/files` | | the machine's print files (name, size, date, deletable) |
| `POST /api/machines/<id>/files` | raw `.gcode.3mf` body, header `X-Filename` (max 500 MB) | the stored file |
| `DELETE /api/machines/<id>/files/<name>` | | removes an uploaded file |
| `POST /api/machines/<id>/print` | `{"file", "robot_id"?}` | the job: prints now, a robot collects the part |
| `POST /api/machines` | `{"id", "name", "type", "driver": "simulated"\|"bambu", "zone", ...}` (simulated: `files`, `print_seconds`; bambu: `ip`, `serial`, `access_code`, `use_ams`, `prints_dir`) | the machine (without the access code) |
| `DELETE /api/machines/<id>` | | the machine |
| `POST /api/zones` | `{"name", "x", "y"}` | the zone |
| `POST /api/runs` | `{"name", "target", "parts"?: {file: qty}, "description"?, "document_id"?, "deliver_to"?, "approve_each_job"?}` | the run with live counts |
| `POST /api/runs/<id>/pause` · `resume` · `stop` | `{}` | the run |
| `POST /api/documents` | raw PDF body, header `X-Filename` | `{"id", "name", "size", "uploaded"}` |
| `GET /api/documents/<id>` | | the PDF (`?token=` works too) |
| `DELETE /api/documents/<id>` | | the document |

A task sent to a robot looks like this:

```json
{"id": "TASK-0002", "type": "pick_and_place", "from_zone": "Print Bay", "to_zone": "Final Assembly",
 "instruction": "Collect the finished part 'rocket_nose_cone.gcode.3mf' from PRINTER-1 at Print Bay and place it in Final Assembly. Follow the work instruction 'Rocket Assembly Process.pdf'.",
 "job_id": "JOB-0001", "priority": "normal", "battery_cost": 5,
 "document": {"id": "DOC-001", "name": "Rocket Assembly Process.pdf", "url": "/api/documents/DOC-001"}}
```

Each task is delivered once, in the next heartbeat after it is assigned. A robot that stops sending heartbeats loses
the task to another robot after `robot_timeout_s`.

Job states: `awaiting_confirmation` → `starting` → `running` → `done` → `delivered` (or `failed` / `delivery_failed` / `cancelled`).
Task states: `pending` → `assigned` → `in_progress` → `done` (or `failed`).

## Python

```python
from robofleet import ModelClient
from robofleet.factory import load_factory, serve

factory = load_factory("examples/rocket_factory/factory.json", ModelClient.from_env(), simulate_machines=True,
                       data_dir="data")
factory.add_robots({"name": "Mobile Manipulator", "home_zone": "Robot Park", "connection": "simulated", "count": 5})
doc = factory.add_document("Gear SOP.pdf", open("gear_sop.pdf", "rb").read())
result = factory.submit_request("print a rocket fin", document_id=doc["id"], priority="urgent")
factory.confirm_job(result["job"]["id"])
serve(factory, host="0.0.0.0", port=8080, token="change-me")
```

## Security

- The factory API starts machines and moves robots. Keep it on a private network or VPN.
- When robots connect over the network, start it with a token: `robofleet factory serve ... --host 0.0.0.0 --token <long random string>`.
  Robots and the CLI read the token from `ROBOFLEET_TOKEN`, and the dashboard from `http://host:8080/#token=<token>`.
- The example runs fully autonomously (`require_confirmation: false`). A machine is never started while it still
  holds its previous part, and the Bambu driver checks that the printer is idle and error-free before each print.
  Set `require_confirmation: true` if a person must check the bed before every print.
- The model's choices are always checked in code before anything happens. Do not bypass the checker.
