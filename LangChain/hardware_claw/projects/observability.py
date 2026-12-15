"""Extract implementation hints, not test oracles, from the current project revision."""
import re
from collections import Counter


def observability(state):
    files = state["files"]
    result = {"project_version": state["version"], "source": "README.md",
              "authority": "implementation_declaration_not_runtime_evidence",
              "events": {}, "issues": []}
    literals = [literal for name, text in files.items()
                if name.endswith((".cpp", ".h", ".hpp", ".c", ".ino"))
                for literal in re.findall(r'"([^"\r\n]*)"', text)]
    rows, table, fenced = [], False, False
    for line_no, line in enumerate(files.get("README.md", "").splitlines(), 1):
        line = line.strip()
        if line.startswith(("```", "~~~")):
            fenced, table = not fenced, False
        if fenced or "|" not in line:
            table = False
            continue
        cells = [s.strip() for s in line.strip("|").split("|")]
        cells = [s[1:-1] if re.fullmatch(r"`[^`]+`", s) else s for s in cells]
        if cells == ["event", "contains", "clock_ms", "meaning"]:
            table = True
        elif table and not all(re.fullmatch(":?-{3,}:?", s) for s in cells):
            if len(cells) != 4 or not all(cells):
                result["issues"].append(f"README:{line_no}: expected four nonempty cells")
            else:
                rows.append((line_no, *cells))
    names = Counter(r[1] for r in rows)
    for line_no, name, token, clock, meaning in rows:
        if len(result["events"]) >= 32:
            result["issues"].append("event limit: 32")
            break
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,47}", name) or names[name] != 1:
            reason = "invalid or duplicate event"
        elif any(token in r[2] for r in rows if r[0] != line_no):
            reason = "ambiguous event literal"
        elif token == "-" or any(len(v) > 128 or not v.isprintable() or not any(v in s for s in literals)
                                 for v in (token, clock) if v != "-"):
            reason = "missing static source literal"
        else:
            result["events"][name] = {"contains": token, "meaning": meaning[:300],
                                      **({"clock_prefix": clock} if clock != "-" else {})}
            continue
        result["issues"].append(f"README:{line_no}: {reason}")
    result["issues"] = result["issues"][:12]
    return result
