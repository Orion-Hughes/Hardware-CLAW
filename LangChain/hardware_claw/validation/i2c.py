"""Static checks for documented Wokwi I²C addresses on actual wire nets."""
from collections import defaultdict


def address_issues(hardware, pairs):
    """Group by ordered SDA/SCL nets, not GPIO numbers, pin names or user notes."""
    devices = [(ident, sim) for ident, info in sorted(hardware.items())
               if (sim := (info.get("profile") or {}).get("simulation", {})).get("i2c")]
    if not devices:
        return []
    parent, members = {}, defaultdict(list)

    def root(node):
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def join(a, b):
        first, second = sorted((root(a), root(b)))
        parent[second] = first

    connected = set()
    for a, b in pairs:
        connected.update((a, b))
        join(a, b)
    board = hardware.get("mcu", {})
    board_pins = (board.get("upstream_definition") or {}).get("pins", [])
    rails = [[f"mcu:{p}" for p in board_pins if p.startswith(prefix)]
             for prefix in ("GND", "3V3")] + [[f"mcu:{p}" for p in board_pins if p == "5V"]]
    for rail in rails:
        for pin in rail[1:]:
            join(rail[0], pin)
    for endpoint in sorted(connected):
        members[root(endpoint)].append(endpoint)

    def describe(net):
        return next((pin for pin in members[net] if pin.startswith("mcu:")), members[net][0])

    ground_nets = {root(p) for p in rails[0]}
    supply_nets = {root(p) for rail in rails[1:] for p in rail}
    groups, issues = defaultdict(list), []
    for ident, sim in devices:
        spec, mapping = sim["i2c"], sim["logical_signal_to_model_pin"]
        sda, scl = (f"{ident}:{mapping[role]}" for role in ("I2C_SDA", "I2C_SCL"))
        if sda not in connected or scl not in connected:
            continue
        bus = root(sda), root(scl)
        address, remedy = spec["default_address"], None
        if select := spec.get("select_high"):
            pin = f"{ident}:{select['pin']}"
            power, ground = (f"{ident}:{mapping[role]}" for role in ("POWER", "GROUND"))
            low = ground_nets | {root(ground)}
            high = root(power)
            if pin in connected:
                net = root(pin)
                if net == high and net not in low:
                    address = select["high_address"]
                elif net not in low or net in supply_nets or net == high:
                    issues.append(("I2C_ADDRESS_UNRESOLVED", f"{pin}的电平无法由连线确定；将它接到{power}"
                                   f"（0x{select['high_address']:02X}）或{ground}（0x{address:02X}），并同步固件地址。"))
                    continue
            if address == spec["default_address"]:
                remedy = f"将{pin}接到{power}，固件同步用0x{select['high_address']:02X}"
            else:
                remedy = f"将{pin}接到{ground}，固件同步用0x{spec['default_address']:02X}"
        groups[(*bus, address)].append((ident, remedy))
    for (sda, scl, address), entries in sorted(groups.items()):
        if len(entries) < 2:
            continue
        instances = "、".join(ident for ident, _ in entries)
        alternatives = "；或".join(remedy for _, remedy in entries if remedy)
        # A second device may already use the alternative. The next submission is checked again.
        if alternatives:
            alternatives = f"确认目标地址空闲后，{alternatives}；或"
        issues.append(("I2C_ADDRESS_CONFLICT", f"I²C总线(SDA={describe(sda)}、SCL={describe(scl)})"
                       f"的实例{instances}使用同一地址0x{address:02X}。"
                       f"{alternatives}将其中一个器件移到另一条独立I²C总线并更新固件。"))
    return issues
