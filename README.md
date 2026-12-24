# smc2kit

Command-line tool for reading and writing Omron Sysmac Studio `.smc2` projects. It works directly on the project file contents without relying on the Sysmac Studio UI, making it well suited to tasks that are slow to do by hand, such as bulk code changes, finding variable references and comparing versions.

Depends only on the Python 3.8+ standard library; no third-party packages need to be installed.

## What it can do

| Feature | Command |
|---|---|
| Unpack the project and export all POU source code / variable tables / task assignments | `parse` |
| Find who uses a variable or FB, where it is called, and whether it is read or written | `xref` |
| Compare the differences between two projects | `snapshot` |
| Change the value of an existing parameter field | `patch param` |
| Change controller settings (IP synced in four places / OPC UA / FINS / CIP / FTP / SNMP) | `patch setting` |
| Rename I/O-mapped variables, sync all references and delete the build cache | `patch io` |
| Create an empty Program / Function Block / Function shell, optionally assigned to an existing task | `patch newpou` |
| Create STRUCT / ENUM / UNION data types | `patch dtype` |
| Write ST code into an existing POU | `patch code` |
| Add variables to an existing variable table, with automatic Ord assignment for VAR_INPUT/OUTPUT | `patch vars` |

## What it cannot do

- Create tasks or change task assignments
- Download to the PLC or perform online edits
- Change module models / add or remove modules / rebuild PDOs
- Modify ladder diagram bodies (ladder is shown read-only)
- Add new module models to the ESI device library

## Installation

1. Install Python 3.8 or later, ticking `Add Python to PATH` during installation
2. Download this repository and go into its folder
3. Verify:

```bash
python smc2kit.py --help
```

## Quick start

```bash
# 1. Unpack first to see what the project contains
python smc2kit.py parse "project.smc2" _parsed

# 2. Find where a variable is written
python smc2kit.py xref "Chop_Status" --out _parsed --write-only

# 3. Change a setting (the IP is synced in four places)
python smc2kit.py patch setting "project.smc2" --out "project_new.smc2" --ip 192.168.0.50

# 4. Create a new program and assign it to a task (task names differ per project; run parse first and check "Task distribution")
python smc2kit.py patch newpou "project_new.smc2" --out "project_new2.smc2" \
  --name TestPrg --kind program --task <your_task_name>

# 5. Compare to confirm only the expected files were changed
python smc2kit.py snapshot "project.smc2" "project_new2.smc2"
```

For full usage, see [使用说明.md](使用说明.md) (user guide).

## Safety rules

- **The original project is never overwritten**: every write command requires a new file name via `--out`, and it cannot be the same as the source project (the same path would truncate the source file, so the tool refuses it).
- After writing, entries are automatically compared one by one; any change other than to the target files raises an error and aborts.
- It is recommended to save a baseline with `snapshot` before making changes.

## Common pitfalls

These were found through actual testing: they compile without errors but don't work correctly. See chapter 7 of the user guide for details:

1. When assigning to a task, `IniFileTrackingId` must be 32 characters, lowercase, without dashes. With dashes it compiles, but the program does not show up in the task tree.
2. Enum member names are unique across the whole project; generic words like `Idle` / `Run` / `Stop` easily clash with existing variables or struct members.
3. Changing the IP requires syncing four places; changing only the one shown in the UI causes connection failures at runtime.
4. After changing symbols, the build cache (`NexBuildResults` / `NexBuildVerifierGroup`) must be deleted; renaming inside the cache does not work.
5. `VAR_OUTPUT` must be written under the `VAR_INPUT` group header, marked inline with `G=VAR_OUTPUT`.
6. FB / Function inputs and outputs must have `Ord`, otherwise the argument order gets mixed up.
7. ARRAY types must use lowercase `byte` / `bool`.
8. Creating a POU also generates four xml files (including `DebugProgramSetting`), but **does not write `NextTransferInformation`**; after compiling in Sysmac, you need to do a full transfer configuration once.
9. `NTP=PublicationOnly` in the global header is only needed for host/HMI interface variables; don't add it to normal variables (it is only added with `--ntp`).
10. The `--task` name differs per project; copying the example verbatim gives "Task entity not found".

## Directory

```
smc2kit.py           The tool itself
Instructions.md          Full usage guide
SKILL.md             Skill description for AI assistants (optional)
```

## License

MIT
