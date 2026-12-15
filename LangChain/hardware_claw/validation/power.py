"""Supply-net checks for the documented board and simulation profiles."""


def supply_issues(hardware, pairs):
    """Return (code, message) pairs for rail shorts and unsatisfied supply pins."""
    parent = {}

    def find(node):
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def join(a, b):
        parent[find(a)] = find(b)

    board_pins = hardware.get("mcu", {}).get("upstream_definition", {}).get("pins", [])
    rails = {
        "GND": [f"mcu:{p}" for p in board_pins if p.startswith("GND")],
        "3.3V": [f"mcu:{p}" for p in board_pins if p.startswith("3V3")],
        "5V": [f"mcu:{p}" for p in board_pins if p == "5V"],
    }
    for pins in rails.values():
        for pin in pins[1:]:
            join(pins[0], pin)
    for a, b in pairs:
        join(a, b)
    contacts = []
    for ident, info in hardware.items():
        contact = (info.get('profile') or {}).get('simulation', {}).get('normally_open_contact')
        if contact:
            sides = [[f"{ident}:{p}" for p in side] for side in contact['terminals']]
            for side in sides:
                for alias in side[1:]:
                    join(side[0], alias)
            contacts.append(sides)
    groups = {label: {find(pin) for pin in pins} for label, pins in rails.items()}
    issues = []
    for left, right in (("GND", "3.3V"), ("GND", "5V"), ("3.3V", "5V")):
        if groups[left] & groups[right]:
            issues.append(("POWER_SHORT", f"{left}（{'、'.join(rails[left])}）与"
                           f"{right}（{'、'.join(rails[right])}）相连；移除连接两条轨的连线。"))
    gpio_nets = {find(f"mcu:{p}") for p in board_pins if p.isdecimal()}
    for sides in contacts:
        roots = [find(side[0]) for side in sides]
        attached = [{rail for rail, nets in groups.items() if root in nets} for root in roots]
        detail = " / ".join("=".join(s) for s in sides) + "（各组内常通，两组仅在操作时接通）"
        if roots[0] == roots[1]:
            issues.append(("CONTACT_BYPASSED", f"{detail}：两组已常通，移除旁路，同一信号与返回端须分属不同触点。"))
        if attached[0] and attached[1] and attached[0].isdisjoint(attached[1]):
            issues.append(("CONTACT_RAIL_SHORT", f"{detail}：闭合时将直接连接不同电源轨，移除跨轨接法。"))
        for root, rail, side in zip(roots, attached, sides):
            if root in gpio_nets and rail:
                issues.append(("CONTACT_GPIO_CLAMPED", f"{detail}：GPIO 在松开时已经经 {'='.join(side)} "
                               f"直连 {'/'.join(sorted(rail))}；移除信号触点上的电源/地线，把返回线放在另一组。"))
    for ident, info in hardware.items():
        if ident == "mcu":
            continue
        profile = info["profile"]
        sim = profile["simulation"]
        mapping = sim.get("logical_signal_to_model_pin", {})
        contact = sim.get("normally_open_contact")
        # On a ground-referenced dry contact, either terminal may be the return.
        # Internal aliases are not independent pins which must each be wired.
        interchangeable = contact and any(mapping.get('GROUND') in side for side in contact['terminals'])
        if interchangeable:
            ends = [f"{ident}:{side[0]}" for side in contact['terminals']]
            if 'SIGNAL' in mapping and not any(find(end) in gpio_nets for end in ends):
                issues.append(("CONTACT_NO_GPIO", f"{' / '.join(ends)}：此输入触点未连到板卡 GPIO。"))
        voltage = profile.get("electrical_profile", {}).get("supply_v")
        for signal in ("POWER", "GROUND"):
            if signal not in mapping:
                continue
            endpoint = f"{ident}:{mapping[signal]}"
            accepted = (("GND",) if signal == "GROUND" else ("3.3V",) if voltage == 3.3
                        else ("5V",) if voltage == 5 else ("3.3V", "5V"))
            candidates = ends if interchangeable and signal == 'GROUND' else [endpoint]
            connected = [label for label, nets in groups.items() if any(find(e) in nets for e in candidates)]
            if not any(label in accepted for label in connected):
                allowed_pins = "、".join(pin for label in accepted for pin in rails[label])
                target = "/".join(accepted)
                if allowed_pins:
                    target += f"（可用板卡端点：{allowed_pins}）"
                actual = "/".join(connected) if connected else "未连到板卡供电轨"
                issues.append(("POWER_NOT_CONNECTED", f"{endpoint}需要{target}，实际：{actual}。"))
    return issues
