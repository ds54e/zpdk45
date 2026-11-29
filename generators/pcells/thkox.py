"""One isolated thick-oxide MOS unit with a source-side contacted body."""

from dataclasses import replace
from importlib.util import find_spec
import json
from pathlib import Path
from types import MappingProxyType

from .mos import MOSGeometry, mos
from .tapvia import Inputs, ROOT, tap

DEVICES = ("nfet_thkox", "pfet_thkox")


def body_modes(root):
    """Relocated cells consume the installer's projection without version logic."""
    tech = Path(root) / "tech"
    marker = json.loads((tech / "kit.json").read_text())
    if "components" in marker and find_spec("generators.klayout") is not None:
        from generators.klayout.release import selected_body_modes
        return selected_body_modes(tech)
    # A bare input directory without the projection reader, like an older kit,
    # has only the frozen tied interface unless the installer selected an option.
    modes = marker.get("thkox_body_modes", ["tied"])
    if modes not in (["tied"], ["tied", "separate"]):
        raise ValueError(
            f"tech/kit.json: thkox_body_modes: expected ['tied'] or ['tied', 'separate'], got {modes!r}"
        )
    return modes


def _read(root, device):
    return json.loads((Path(root) / "devices/thkox" / (device + ".json")).read_text())


def _bounded(spec):
    # Keep the numeric choices for KLayout. The shared numeric resolver also
    # uses bounds, so supply them from the same list.
    choices = spec["values"]
    return dict(spec, min=choices[0], max=choices[-1])


def contracts(root):
    """Read the selected layout controls without changing the device bases."""
    tech = Path(root) / "tech"
    if not (tech / "thkox.json").is_file():
        return {}
    modes = body_modes(root)
    documents = {}
    for device in DEVICES:
        doc = _read(root, device)
        parameters = doc["parameters"]
        parameters["L"] = _bounded(parameters["L"])
        parameters["body"] = dict(type="enum", unit=None, values=modes)
        parameters["dummies"] = dict(type="enum", unit=None, values=["off"])
        documents[device] = doc
    return documents


def declaration(base, device, contract):
    """Create a device-specific declaration with a hidden fixed-off guard."""
    class ThickOxideDeclaration(base):
        def param(self, name, *args, **kwargs):
            parameter = super().param(name, *args, **kwargs)
            if name == "dummies":
                parameter.hidden = True
            return parameter

    return ThickOxideDeclaration(device, contract)


def thkox(device, *, W, L, NF, M, body="tied", dummies="off", root=ROOT):
    """Draw one unit with metal1 D/G/S/B access and an optional S/B strap."""
    if device not in DEVICES:
        raise ValueError(f"Unknown thick-oxide MOS device: {device}")
    if type(body) is not str or body not in body_modes(root):
        raise ValueError(f"Invalid body: {body!r}")
    if type(dummies) is not str or dummies != "off":
        raise ValueError(f"Invalid dummies: {dummies!r}")
    contract = _read(root, device)
    spec = contract["parameters"]["L"]
    contract["parameters"]["L"] = _bounded(spec)
    inputs = Inputs(root)
    dimensions = dict(W=W, L=L, NF=NF, M=M)
    p = inputs.validate_parameters(contract, dimensions)
    if p["L"] * inputs.dbu_nm not in spec["values"]:
        raise ValueError("L is not a supported discrete length")

    layout = contract["layout"]
    well = layout["well"]
    kind, = (kind for kind in ("ptap", "ntap") if inputs.tap_layers(kind) ==
             {"well": well, "implant": layout["tap_implant"]})
    channel = mos(device.replace("_thkox", "_core"), root=root, **dimensions)
    omitted = {inputs.layers[name]["gds_layer"] for name in (well, "vtg")}
    rectangles = [r for r in channel.rectangles if r.layer not in omitted]
    active = next(r for r in rectangles if r.layer == inputs.layers["active"]["gds_layer"])
    gate = next(r for r in rectangles if r.layer == inputs.layers["poly"]["gds_layer"])

    tech = json.loads((Path(root) / "tech/thkox.json").read_text())
    marker_rules = {r["id"]: r for r in tech["rules"]}
    enclosure = inputs.rule_dbu(marker_rules["PRJ.THKOX.3"])
    minimum = inputs.rule_dbu(marker_rules["PRJ.THKOX.1"])
    marker = inputs.rectangle(tech["marker"], (gate.x1 - enclosure, active.y1 - enclosure,
                              max(gate.x2 + enclosure, gate.x1 - enclosure + minimum),
                              max(active.y2 + enclosure, active.y1 - enclosure + minimum)))

    # Place a one-contact tap left of S. Leave room for the S/D implant
    # overhang and for the facing edges of both metal1 landings.
    size = inputs.resolve({"tap_minimum": True})
    stack = tap(kind=kind, W=size, L=size, root=root)
    tap_active = next(r for r in stack if r.layer == active.layer)
    source, = channel.terminals["S"]
    tap_pad = next(r for r in stack if r.layer == source.layer)
    implant = next(r for r in rectangles if r.layer == inputs.layers[layout["channel_implant"]]["gds_layer"])
    dx = int(min(active.x1 - inputs.rule("ACTIVE.2") - tap_active.x2,
                 implant.x1 - inputs.rule("IMPLANT.4") - tap_active.x2,
                 source.x1 - inputs.rule("METAL1.2") - tap_pad.x2))
    local_tap = [replace(r, x1=r.x1 + dx, x2=r.x2 + dx)
                 for r in stack if r.layer not in omitted]
    body_pad = next(r for r in local_tap if r.layer == source.layer)

    # Both actives and the entire marker belong to one local well.
    margin = inputs.rule("ACTIVE.3")
    well_min = inputs.rule("WELL.4")
    left = min(tap_active.x1 + dx - margin, marker.x1)
    bottom = min(active.y1 - margin, marker.y1)
    body_well = inputs.rectangle(well, (left, bottom,
                                max(active.x2 + margin, marker.x2, left + well_min),
                                max(active.y2 + margin, marker.y2, bottom + well_min)))
    rectangles.extend((body_well, marker, *local_tap))
    if body == "tied":
        y = max(source.y1, body_pad.y1)
        rectangles.append(inputs.rectangle("metal1", (body_pad.x1, y, source.x2,
                                            y + inputs.rule("METAL1.1"))))
    terminals = dict(channel.terminals, B=(body_pad,))
    return MOSGeometry(tuple(rectangles), MappingProxyType(terminals))
