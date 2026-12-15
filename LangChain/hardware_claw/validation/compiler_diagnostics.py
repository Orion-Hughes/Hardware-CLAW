"""Application-only quality gate for compiler-proven constant value changes.

Not a C++ parser: let the pinned compiler evaluate macros, types and constants.
Do not promote ordinary runtime conversions or diagnostics in dependency code.
"""
import re

POLICY = {
    "id": "application-lossy-constants-v1",
    "build_unflags": "-w",
    "build_src_flags": "-Wconversion -fdiagnostics-color=never",
}
DIAGNOSTIC = re.compile(
    r"^(?P<path>.+?):(?P<line>\d+):(?:(?P<column>\d+):)?\s*"
    r"(?P<kind>warning|(?:fatal\s+)?error|note):\s*(?P<message>.+)$"
)
VALUE_CHANGE = re.compile(
    r"changes value from|overflow in (?:implicit )?constant conversion|"
    r"large integer implicitly truncated", re.I
)


def application_position(match, work, files):
    path = match["path"].replace("\\", "/").removeprefix("./")
    root = work.resolve().as_posix().rstrip("/") + "/"
    if path.lower().startswith(root.lower()):
        path = path[len(root):]
    if (path in files and path.startswith(("src/", "include/", "lib/"))
            and path.lower().endswith((".c", ".cpp", ".h", ".hpp", ".ino"))):
        return f"{path}:{match['line']}:{match['column'] or '1'}"
    return None


def application_errors(text, work, files):
    """Preserve actionable GCC locations, including application macro call sites."""
    found, primary = [], None
    for raw in text.splitlines():
        match = DIAGNOSTIC.match(raw)
        if not match:
            # GCC source excerpts/markers belong to the current diagnostic; a
            # new unindented compiler/build message ends that context.
            if raw and not raw[0].isspace():
                primary = None
            continue
        position = application_position(match, work, files)
        if match["kind"].endswith("error"):
            primary = match.group(0)
            if position:
                found.append(f"{position}: error: {match['message']}")
        elif match["kind"] == "warning":
            primary = None
        elif position and primary and match["message"].startswith(
                ("in expansion of macro ", "in definition of macro ")):
            found.append(f"{position}: error: [COMPILER_MACRO_CONTEXT] {match['message']}; {primary}")
    return list(dict.fromkeys(found))


def lossy_constants(text, work, files):
    """Return repair diagnostics without changing the retained raw compiler log."""
    found = []
    for raw in text.splitlines():
        match = DIAGNOSTIC.match(raw)
        if not match or match["kind"] != "warning" or not VALUE_CHANGE.search(match["message"]):
            continue
        if not re.search(r"\[-W(?:conversion|overflow)\]\s*$", match["message"]):
            continue
        if position := application_position(match, work, files):
            found.append(f"{position}: error: [LOSSY_CONSTANT] {match['message']}")
    return list(dict.fromkeys(found))
