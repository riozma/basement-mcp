# basement-mcp

An [MCP](https://modelcontextprotocol.io) server that lets Claude (or any other MCP client) drive
[BASEMENT v4](https://basement.ethz.ch), the hydraulic simulation software of ETH Zurich (VAW).

Ask in plain language, for example *"Copy the channel example, set the Strickler value to 25,
run it and tell me the mean water depth"*, and Claude edits the input files, runs BASEMENT and
reads the results.

> Student project, not affiliated with ETH Zurich or the BASEMENT team.
> Tool descriptions and messages are in German.

## Status and how this was made

- The code was written with [Claude](https://claude.ai) (Anthropic) as an AI assistant,
  in a learning project on how to build an MCP server. It was reviewed and run by a human,
  but not systematically tested.
- It has only been checked on **two small example models** (a straight channel and a channel with
  a bridge pier and floodplain) with BASEMENT 4.3.0 on one Windows laptop. Mac and Linux are untested.
- The result tools compute water depth, velocity and Froude number themselves from the HDF5 output.
  Check important numbers against BASEMENT's own output or in QGIS/ParaView before you rely on them.
- This repository does not contain BASEMENT itself. Install BASEMENT from its official website and
  follow its license terms.

Bug reports and pull requests are welcome.

## Requirements

- BASEMENT 4.x installed (tested with 4.3.0 on Windows)
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- Claude Desktop (or another MCP client)

## Installation

### Option A: straight from GitHub (no clone)

Add this to `claude_desktop_config.json`
(Claude Desktop: *Settings > Developer > Edit Config*):

```json
{
  "mcpServers": {
    "basement": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/riozma/basement-mcp", "basement-mcp"],
      "env": {
        "BASEMENT_PROJECTS": "C:\\Users\\<you>\\basement-projects"
      }
    }
  }
}
```

Fully quit Claude Desktop (also from the system tray) and start it again.

### Option B: clone and let the installer write the config

```
git clone https://github.com/riozma/basement-mcp
cd basement-mcp
uv sync
uv run basement-mcp install
```

The installer finds the config file, makes a backup, adds the `basement` entry and leaves all
other servers alone. Useful options:

| Option | Purpose |
| --- | --- |
| `--config PATH` | Config file, if several or none are found |
| `--projects DIRS` | Project folders (separate several with `;` on Windows) |
| `--basement-bin DIR` | BASEMENT `bin` folder, if it is not found automatically |
| `--from-git URL` | Write an `uvx` entry (Option A) instead of using the clone |

## Settings

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `BASEMENT_BIN` | auto: `PATH`, then `Program Files\BASEMENT*\bin` | Folder with `BMv4_setup`, `BMv4_simulation`, `BMv4_results` |
| `BASEMENT_PROJECTS` | `~/basement-projects` | Folders with projects. Every subfolder containing a `model.json` is a project. New projects go into the first folder. |

## Tools

| Group | Tools |
| --- | --- |
| Projects and files | `basement_version`, `list_projects`, `list_templates`, `create_project`, `list_files`, `read_file`, `write_file` (with backup), `set_parameter` |
| Mesh | `mesh_info` (.2dm: nodes, elements, materials, node strings, extent) |
| Running | `run_setup`, `run_simulation` (background), `simulation_status`, `stop_simulation`, `running_simulations`, `stop_all_simulations`, `export_results`, `run_all`, `read_log` |
| Results | `results_info`, `list_result_variables`, `summarize_results`, `results_at_point`, `nodestring_results` |

Result variables: `water_surface`, `water_depth`, `bottom_elevation`, `spec_discharge`, `q_x`, `q_y`,
`flow_velocity_abs`, `froude`, `friction`. Depth, velocity and Froude number are computed from the
stored water surface and specific discharge.

### Background runs

`BMv4_simulation` starts a child process (for example the OpenMP binary) that does the actual work.
The server therefore
- stops a run together with all its child processes (`taskkill /T` on Windows, process group on Linux),
- remembers the PID in `run_status.json`, so `simulation_status` and `stop_simulation` still work
  after Claude Desktop (and with it the server) was restarted,
- warns in `run_simulation` when other BASEMENT runs are already using the CPU,
- lists every BASEMENT process on the machine with `running_simulations`, including orphaned ones,
  and can end all of them with `stop_all_simulations`.

## First test

1. In Claude: *"Which BASEMENT version is installed?"*
2. *"Create a project kanal from the template kanal and run it."*
   The template is a straight channel, 100 m × 10 m, slope 0.5 %, Strickler 30, Q = 10 m³/s.
3. *"What are the mean water depth and Froude number at the end?"* (expected roughly h ≈ 0.63 m, Fr ≈ 0.64)

## Troubleshooting

- Server missing in Claude Desktop: check the log `mcp-server-basement.log`
  (Claude Desktop: *Settings > Developer > Open Logs Folder*). Newer Windows versions may keep the
  config under `%LOCALAPPDATA%\Claude-Data\<id>\`; the installer checks there too.
- `BASEMENT nicht gefunden`: set `BASEMENT_BIN` to the `bin` folder.
- Test the server without Claude: `uv run mcp dev src/basement_mcp/server.py` (MCP Inspector, needs Node ≥ 22).
- Never use `print()` in the server: stdout is the channel to the client. Log to stderr.

## Notes on BASEMENT input learned the hard way

- `.2dm` meshes need the line `NUM_MATERIALS_PER_ELEM 1` right after `MESH2D`.
- A dry start with `minimum_water_depth` 0.01 gave a *MASS BALANCE PROBLEM*; 0.002 works.
- Put an inflow boundary only across the main channel, not across a dry floodplain.

## License

MIT


## Live progress page

`python -m basement_mcp.progress_monitor <projects folder> [port]` serves a small
auto-refreshing page on http://localhost:8765 that lists every project with
a `simulation.log`: state, progress bar, simulated time, real-time speed (RTS) and
a rough time left. `/json` returns the same data as JSON. It only reads the log and
`run_status.json`, so it also works while Claude is not running.
