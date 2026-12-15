# OpenStudio MCP Server

**Status:** ✅ Fully Implemented
**Version:** OpenStudio 3.11.0
**Database Size:** 6.68 MB

## Overview

The OpenStudio MCP Server provides LLMs with dynamic access to:
- **OpenStudio SDK documentation** (619 classes from C++ docs)
- **Ruby gem source code** (openstudio-standards, measure gems)
- **Code generation** (Python/Ruby examples)

NECB and other building-code lookups are served by the hbix `codes` service (see `.mcp.json`).

## Quick Start

### 1. Start the MCP Server

```bash
python -m bluesky.mcp.openstudio_server
```

### 2. Configure Claude Desktop

Add to your Claude Desktop config:

```json
{
  "mcpServers": {
    "openstudio": {
      "command": "uv",
      "args": ["run", "python", "-m", "bluesky.mcp.openstudio_server"],
      "env": {
        "PYTHONPATH": "/path/to/bluesky/src"
      }
    }
  }
}
```

### 3. Use in Claude

Claude can now query OpenStudio documentation dynamically:

```
You: "Show me how to create a thermal zone in OpenStudio"
Claude: [Uses query_openstudio_classes and generate_python_example tools]
```

## Available Tools (11 total)

### OpenStudio SDK Query Tools (4)

1. **query_openstudio_classes**(pattern, namespace?, limit=50)
   - Search 619 classes by name pattern
   - Example: `query_openstudio_classes("ThermalZone")`

2. **get_class_methods**(class_name, filter?, include_inherited=false)
   - Get all methods for a class
   - Example: `get_class_methods("ThermalZone")`

3. **get_method_details**(class_name, method_name)
   - Get detailed method documentation with parameters
   - Example: `get_method_details("ThermalZone", "setName")`

4. **search_sdk_documentation**(query, search_type="all", limit=20)
   - Full-text search across all documentation
   - Example: `search_sdk_documentation("how to add HVAC")`

### Ruby Gem Tools (4)

5. **search_ruby_gem_code**(gem_name, pattern, file_pattern="*.rb")
   - Search Ruby source code with ripgrep
   - Example: `search_ruby_gem_code("openstudio-standards", "create_shape")`

6. **get_ruby_gem_structure**(gem_name, path="")
   - Get file tree of a gem
   - Example: `get_ruby_gem_structure("openstudio-standards", "lib")`

7. **read_ruby_source_file**(gem_name, file_path)
   - Read a specific Ruby file
   - Example: `read_ruby_source_file("openstudio-standards", "lib/openstudio-standards/geometry/create_shape.rb")`

8. **find_ruby_examples**(concept, gems?)
   - Find usage examples in gems
   - Example: `find_ruby_examples("NECB space types")`

### Code Generation Tools (3)

9. **generate_python_example**(operation, style="documented")
   - Generate Python OpenStudio code
   - Example: `generate_python_example("create thermal zone")`

10. **generate_ruby_example**(operation, standard?)
    - Generate Ruby openstudio-standards code
    - Example: `generate_ruby_example("create NECB building")`

11. **compare_python_ruby**(operation)
    - Show Python and Ruby equivalents side-by-side
    - Example: `compare_python_ruby("create thermal zone")`

## Database Details

### What's Indexed

**OpenStudio SDK:**
- **619 classes** from `openstudio::model` namespace
- **24,124 methods** with signatures and parameters
- **10,425 parameters** with types and names
- **Full-text search** via SQLite FTS5

### Database Location

```
src/bluesky/mcp/data/openstudio-3.11.0.db  (6.68 MB)
```

### Top Classes by Method Count

1. `CoilCoolingDXSingleSpeedThermalStorage` - 277 methods
2. `Facility` - 237 methods
3. `AirConditionerVariableRefrigerantFlow` - 234 methods
4. `RefrigerationCase` - 208 methods
5. `CoolingTowerTwoSpeed` - 186 methods

## Architecture

### File Structure

```
src/bluesky/mcp/
├── openstudio_server.py           # Main MCP server (11 tools)
├── scrapers/
│   ├── openstudio_docs_scraper.py # S3 documentation scraper
│   ├── db_builder.py              # SQLite database builder
│   └── __main__.py                # CLI for running scraper
├── data/
│   └── openstudio-3.11.0.db       # OpenStudio database (6.68 MB)
└── README.md                       # This file
```

### Database Schema

**OpenStudio SDK Database:**
```sql
-- Classes
CREATE TABLE classes (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    namespace TEXT,
    full_name TEXT NOT NULL,
    description TEXT,
    parent_class TEXT,
    doc_url TEXT
);

-- Methods
CREATE TABLE methods (
    id INTEGER PRIMARY KEY,
    class_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    signature TEXT,
    return_type TEXT,
    description TEXT,
    is_static BOOLEAN,
    is_const BOOLEAN
);

-- Method Parameters
CREATE TABLE method_params (
    id INTEGER PRIMARY KEY,
    method_id INTEGER NOT NULL,
    param_order INTEGER NOT NULL,
    param_name TEXT,
    param_type TEXT NOT NULL,
    default_value TEXT
);

-- Full-text Search
CREATE VIRTUAL TABLE search_index USING fts5(
    content_type,
    name,
    description
);
```

## Refreshing the Database

### OpenStudio SDK

To update the OpenStudio documentation database (e.g., for new versions):

```bash
python -m bluesky.mcp.scrapers --output src/bluesky/mcp/data/openstudio-3.X.0.db --version 3.X.0
```

Scraping time: ~19 seconds (50 concurrent requests to S3)

## Implementation Stats

- **Phase 1:** OpenStudio Scraper + Database Builder (~800 lines)
- **Phase 2:** MCP Server with 11 tools (~600 lines)
- **Performance:** <100ms typical query time

## Future Enhancements

1. **EnergyPlus I/O Reference** - Scrape EnergyPlus docs
2. **More code templates** - Expand code generation library
3. **HVAC system patterns** - Add air loops and plant loops API reference

### How to Add New Documentation

1. **Create a scraper** in `scrapers/new_source/` that extracts structured data and builds a SQLite database

2. **Build database**: `src/bluesky/mcp/data/new-docs.db`

3. **Add query tools** to `openstudio_server.py`:
   ```python
   @mcp.tool()
   def query_new_source(param: str):
       """Query new documentation source"""
       conn = get_new_source_connection()
       # Implementation
   ```

4. **Update README** with new tools and database details

## Testing

```bash
# Test the scraper
python -m bluesky.mcp.scrapers

# Test the server
python -m bluesky.mcp.openstudio_server

# Test a specific tool
python -c "from bluesky.mcp.openstudio_server import query_openstudio_classes; print(query_openstudio_classes('ThermalZone'))"
```

## Troubleshooting

### Database Not Found

```
FileNotFoundError: Database not found: .../openstudio-3.11.0.db
```

**Solution:** Run the scraper to build the database:

```bash
python -m bluesky.mcp.scrapers
```

### Gem Not Found

```
{"error": "Gem not found: openstudio-standards"}
```

**Solution:** Verify vendor gems are installed:

```bash
ls -la vendor/bundle/ruby/3.2.0/bundler/gems/
```

### Ripgrep Not Available

```
FileNotFoundError: [Errno 2] No such file or directory: 'rg'
```

**Solution:** Install ripgrep (usually pre-installed in devcontainer)

## References

- **Implementation Plan:** `/docs/mcp.md` (complete 600-line plan)
- **OpenStudio C++ Docs:** https://s3.amazonaws.com/openstudio-sdk-documentation/cpp/OpenStudio-3.11.0-doc/model/html/
- **FastMCP Docs:** https://gofastmcp.com
- **MCP Specification:** https://modelcontextprotocol.io

## Credits

Built with:
- **FastMCP** - MCP server framework
- **httpx** - Async HTTP client for scraping
- **BeautifulSoup4** - HTML parsing
- **SQLite** - Database and full-text search
- **ripgrep** - Fast Ruby code search

---

**Status:** ✅ Ready for use
**Last Updated:** 2025-11-06
**OpenStudio Version:** 3.11.0
