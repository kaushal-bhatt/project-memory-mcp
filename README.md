# project-memory-mcp

An MCP server that indexes a Gradle / Spring Boot monorepo and answers questions about it from your AI tool: services, shared libraries, endpoints, entities and tables, Kafka topics, Feign clients, config properties, test coverage, call chains and change impact.

It works as a **Claude Code plugin** and as a plain **stdio MCP server** for any other MCP client (Claude Desktop, Cursor, ...). The index is built per project, on first use, and stored in `<project>/.project-memory/`.

## Tools

| Tool | What it does |
|---|---|
| `get_project_manifest()` | Project overview. Call first. |
| `get_service_detail("name")` | Endpoints, Feign clients, Kafka, DB, tests, config for one service |
| `get_library_summary("name")` | Shared library details |
| `search("query")` | Find classes, endpoints, entities, annotations |
| `get_entity_schema("Entity")` | Table columns, types, relationships |
| `list_all_endpoints()` | All API routes across services |
| `trace_endpoint("/path")` | Controller → service → repository → DB → Kafka call chain |
| `analyze_impact("name")` | What is affected if you change a class or service |
| `read_source_file("svc", "Class")` | Read the Java source |
| `recall_solution("problem")` | Look up previously saved solutions |
| `save_solution(problem, solution)` | Save a solution for next time |

## Requirements

- [`uv`](https://docs.astral.sh/uv/) on your `PATH` (it installs the Python dependencies on the fly, no venv needed).
- Internet on the **first** index run: `tree-sitter-language-pack` downloads the Java grammar (about 20 MB, once) into its cache.
- Project layout: the indexer looks for `services/<name>/build.gradle.kts` and `lib/<name>/build.gradle.kts`, and parses the `.java` files under them. Other layouts index nothing (yet).

## Install

### Claude Code (plugin)

```text
/plugin marketplace add <github-owner>/project-memory-mcp
/plugin install project-memory@project-memory-mcp
```

Open Claude Code inside the project you want indexed. The first tool call builds the index (it can take a while on a large repo); later calls are instant.

### Claude Code (no plugin)

```bash
claude mcp add project-memory -e MCP_TRANSPORT=stdio -- \
  uv run --no-config --with "mcp[cli]>=1.2.0,<2" --with tree-sitter==0.26.0 \
  --with tree-sitter-language-pack==1.13.1 --with "pyyaml>=6.0" \
  python /absolute/path/to/project-memory-mcp/scripts/mcp_server.py
```

### Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json`. Desktop has no project directory, so set `PROJECT_ROOT`:

```json
{
  "mcpServers": {
    "project-memory": {
      "command": "uv",
      "args": [
        "run", "--no-config",
        "--with", "mcp[cli]>=1.2.0,<2",
        "--with", "tree-sitter==0.26.0",
        "--with", "tree-sitter-language-pack==1.13.1",
        "--with", "pyyaml>=6.0",
        "python", "/absolute/path/to/project-memory-mcp/scripts/mcp_server.py"
      ],
      "env": {
        "MCP_TRANSPORT": "stdio",
        "PROJECT_ROOT": "/absolute/path/to/the/project"
      }
    }
  }
}
```

If Desktop cannot find `uv`, use its absolute path (`which uv`) as `command`. Quit and reopen Desktop afterwards.

### Cursor

Same `command` / `args` / `env` as above, in `.cursor/mcp.json` (project) or `~/.cursor/mcp.json` (global). Alternatively run the SSE server in Docker (see below) and point Cursor at `http://localhost:8080/sse`.

### Docker (SSE, optional)

```bash
cd docker
PROJECT_ROOT=/absolute/path/to/the/project docker compose up -d mcp-server
```

The port is published on `127.0.0.1` only. A reindexer container re-indexes when the project's git HEAD changes.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `PROJECT_ROOT` | current working directory | Project to index |
| `MEMORY_DATA_DIR` | `<PROJECT_ROOT>/.project-memory/data` | Where the index and saved solutions live |
| `MCP_TRANSPORT` | auto (`stdio` on a TTY, else `sse`) | `stdio` or `sse` |
| `MCP_HOST` / `MCP_PORT` | `127.0.0.1` / `8080` | SSE bind address (SSE only) |

Add `.project-memory/` to the `.gitignore` of every project you index. The index contains class names, endpoints and table schemas of that project.

## Re-indexing

The index is built once, then reused. After large code changes or a branch switch, rebuild it:

```bash
cd /path/to/the/project
PROJECT_ROOT="$PWD" uv run --no-config --with tree-sitter==0.26.0 \
  --with tree-sitter-language-pack==1.13.1 --with "pyyaml>=6.0" \
  python /absolute/path/to/project-memory-mcp/scripts/manifest_indexer.py
```

or delete `.project-memory/data/project-manifest.json` and the next tool call rebuilds it. Saved solutions (`conversation_memory.json`) are kept in the same folder, so back that file up if you care about it (`scripts/backup.sh`).

## Optional: semantic search

`semantic_search.py` activates only if `sentence-transformers` and `numpy` are installed. Add `--with sentence-transformers --with numpy` to the command to enable it (heavy download, off by default).
