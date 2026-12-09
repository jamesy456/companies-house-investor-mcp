import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_readme_tools_table_matches_server():
    server = (ROOT / "src" / "ch_investors" / "server.py").read_text()
    tools = set(re.findall(r"@mcp\.tool\([^\n]*\)\ndef (\w+)\(", server))
    readme = (ROOT / "README.md").read_text()
    table = set(re.findall(r"^\| `(\w+)\(", readme, re.M))
    assert tools and tools == table, f"in server only: {tools - table}; in README only: {table - tools}"
