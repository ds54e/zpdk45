# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Select technology and component declarations for a source or installed kit."""
from fnmatch import fnmatchcase
from functools import lru_cache
from importlib.util import source_from_cache
import json
import math
from pathlib import Path, PurePosixPath
import re


ROOT = Path(__file__).resolve().parents[2]
TECH_FILES = ("layers.json", "rules.json", "stack.json", "hvt.json", "thkox.json")


def version(tag):
    if not isinstance(tag, str) or not re.fullmatch(r"v?\d+\.\d+", tag):
        return None
    return tuple(map(int, tag.removeprefix("v").split(".")))


def selectable_versions(config, *, requested=None):
    """Check the requested (or active) kit against the supported releases."""
    tags = config.get("selectable_versions")
    if (not isinstance(tags, list) or len(tags) < 2
            or not all(isinstance(tag, str) and re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag)
                       for tag in tags)
            or any(version(low) >= version(high) for low, high in zip(tags, tags[1:]))):
        raise ValueError("Expected at least two canonical selectable_versions in increasing release order")
    tag = config["version"] if requested is None else requested
    if not isinstance(tag, str):
        raise ValueError("Expected a kit version string")
    if tag not in tags:
        choices = ", ".join(tags[:-1]) + f" or {tags[-1]}"
        raise ValueError(f"Kit version {tag!r} is unavailable. Select {choices}.")
    return tags


def kit_version(directory=ROOT / "tech"):
    marker = Path(directory) / "kit.json"
    if not marker.exists():
        marker = ROOT / "tech/kit.json"
    config = read(marker)
    # Installed markers contain only the projected kit's version and interface.
    if "components" in config or "selectable_versions" in config:
        selectable_versions(config)
    value = version(config["version"])
    if value is None:
        raise ValueError(f"Invalid kit version in {marker}")
    return value


def reached(tag, selected):
    value = version(tag)
    return value is not None and value <= selected


def checked_release(tag, name):
    if version(tag) is None:
        raise ValueError(f"{name}: missing or unrecognized release {tag!r}")
    return tag


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _reject_constant(token):
    raise ValueError(f"unsupported JSON constant {token!r}")


def _finite_float(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"non-finite JSON number {token!r}")
    return value


def loads_strict(text, *, source):
    """Decode JSON with finite numbers and unique keys in every object."""
    try:
        return json.loads(text, object_pairs_hook=_unique_keys,
                          parse_constant=_reject_constant, parse_float=_finite_float)
    except RecursionError as exc:
        raise ValueError('JSON nesting too deep') from exc
    except ValueError as exc:
        raise ValueError(f"{source}: invalid JSON: {exc}") from exc


def read(path):
    return loads_strict(path.read_bytes(), source=path)


THKOX_BASES = {"nfet_thkox", "pfet_thkox"}
LAYOUT_OPTION = "devices/thkox/layout_option.json"
LOADED_RANGE = "devices/thkox/loaded_range.json"
AC_RANGE = "devices/thkox/ac_range.json"
RANGE_FIELDS = {"mode", "devices"}
LAYOUT_FIELDS = {"kind", "bases", "options", "default", "unit", "source"}
SUPPLEMENT_FIELDS = RANGE_FIELDS | LAYOUT_FIELDS


def _release_path(path, *, root=None):
    location = PurePosixPath(path)
    if ".." in location.parts:
        raise ValueError(f"{path}: parent-directory segment '..' is not allowed")
    if root is not None and location.is_absolute():
        kit_root = Path(root).resolve()
        absolute = Path(location).resolve(strict=False)
        if absolute == kit_root or not absolute.is_relative_to(kit_root):
            raise ValueError(f"{path}: expected a path inside the kit root")
        return PurePosixPath(absolute.relative_to(kit_root))
    return location


def _validate_range(path, declaration):
    devices = declaration.get("devices")
    if (declaration.keys() - {"schema_version", "mode", "devices", "release"}
            or declaration.get("mode") != "loaded settled DC" or not isinstance(devices, dict)
            or devices.keys() != THKOX_BASES):
        raise ValueError(f"{path}: not a range declaration for both thick-oxide bases")
    for base, bounds in devices.items():
        if not isinstance(bounds, dict) or bounds.keys() != {"VSB_V", "VGB_V", "VDB_V"}:
            raise ValueError(f"{path}: invalid range declaration for {base}")
        for axis, interval in bounds.items():
            if (not isinstance(interval, list) or len(interval) != 2 or any(
                    type(v) not in (int, float) or (type(v) is float and not math.isfinite(v)) for v in interval)):
                raise ValueError(f"{path}: invalid {base} interval for {axis}")


def _validate_layout_option(path, declaration):
    checked_release(declaration.get("release"), path)
    if (declaration.get("kind") != "layout_option" or declaration.keys() != {
            "schema_version", "kind", "release", "bases", "default", "options", "unit", "source"}):
        raise ValueError(f"{path}: unknown or malformed layout declaration")
    bases = declaration["bases"]
    if not isinstance(bases, list) or len(bases) != len(THKOX_BASES) or not all(base in bases for base in THKOX_BASES):
        raise ValueError(f"{path}: expected both thick-oxide bases")
    if declaration["default"] != "tied" or declaration["options"] != ["separate"]:
        raise ValueError(f"{path}: unsupported body modes")
    unit = declaration["unit"]
    counts = ("wells", "transistor_islands", "contacted_taps")
    if (not isinstance(unit, dict) or unit.keys() != {*counts, "B", "parallel_connections"}
            or any(type(unit[key]) is not int or unit[key] != 1 for key in counts)
            or unit["B"] != "tap metal1" or unit["parallel_connections"] != "metal"
            or declaration["source"] != {"tied": "strapped to B", "separate": "tap wholly on S side"}):
        raise ValueError(f"{path}: unsupported layout geometry")


def device_name(path, declaration):
    """Return the electrical device name or None for a valid supplement."""
    location = _release_path(path)
    if not isinstance(declaration, dict):
        raise ValueError(f"{path}: expected a device or declaration object")
    # An absolute path can belong to a relocated kit with a different root.
    relative = PurePosixPath(*location.parts[-3:]) if location.is_absolute() else location
    if relative.as_posix() == AC_RANGE:
        if "name" in declaration or declaration.get("kind") == "layout_option":
            raise ValueError(f"{path}: expected AC range data")
        # The AC grid owns the contents. Only the declaration envelope is shared.
        if type(declaration.get("schema_version")) is not int or declaration["schema_version"] != 1:
            raise ValueError(f"{path}: not an AC range declaration with supported schema")
        return None
    keys = declaration.keys()
    if not keys & SUPPLEMENT_FIELDS:
        name = declaration.get("name")
        if relative.as_posix() in (LAYOUT_OPTION, LOADED_RANGE):
            raise ValueError(f"{path}: missing supplemental declaration")
        if name != location.stem:
            raise ValueError(f"{path}: device {name!r} differs from its filename")
        return name

    if keys & RANGE_FIELDS and keys & LAYOUT_FIELDS:
        raise ValueError(f"{path}: conflicting range and layout declarations")
    kind, canonical = ("range", LOADED_RANGE) if keys & RANGE_FIELDS else ("layout", LAYOUT_OPTION)
    if "name" in declaration:
        raise ValueError(f"{path}: matches both a device and a {kind} declaration")
    if relative.as_posix() != canonical:
        raise ValueError(f"{path}: {kind} declaration belongs only at {canonical}")
    if type(declaration.get("schema_version")) is not int or declaration["schema_version"] != 1:
        raise ValueError(f"{path}: not a {kind} declaration with supported schema")
    if kind == "range":
        _validate_range(path, declaration)
    else:
        _validate_layout_option(path, declaration)
    return None


def uses_oxide(directory, selected):
    """Resolve the reader boundary even when only the installed kit is available."""
    directory = Path(directory)
    policy = directory / "thkox.json"
    if policy.is_file():
        tag = read(policy).get("release")
    else:
        marker = directory / "kit.json"
        tag = read(marker).get("extended_reader_from") if marker.is_file() else None
        if tag is None:
            # Older installations wrote only the version into their marker.
            source = ROOT / "tech/thkox.json"
            if source.is_file():
                tag = read(source).get("release")
            elif selected == version(read(directory / "hvt.json")["release"]):
                return False
    return reached(checked_release(tag, "MOS reader"), selected)


def mos_reader(extended):
    """Trusted implementations for the installed MOS interface."""
    if extended:
        from generators.pcells import contracts, hvt_rules
    else:
        from generators.klayout.thin import contracts, hvt_rules
    return contracts, Path(hvt_rules.__file__)


class Ownership:
    """Resolve inherited declarations against the supplied technology snapshot."""

    def __init__(self, directory, layers=None):
        directory = Path(directory)
        self.root = directory.parent if (directory.parent / "devices").is_dir() else ROOT
        source = ROOT / "tech"
        marker = directory / "kit.json"
        config = read(marker) if marker.is_file() else {}
        # Installed markers carry the selected version and projected interface.
        # Their ownership declarations come from the source technology.
        reader_boundary = config.get("extended_reader_from")
        self.installed_non_mos_devices = config.get("non_mos_devices")
        if "non_mos_devices" in config and (
                not isinstance(self.installed_non_mos_devices, list) or not all(
                    isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9_]*", name)
                    for name in self.installed_non_mos_devices)):
            raise ValueError("Invalid installed non-MOS device list")
        installed = "components" not in config
        if installed:
            config = read(source / "kit.json")
        if layers is None:
            path = directory / "layers.json"
            layers = read(path if path.exists() else source / path.name)
        drawings = {row["name"]: row for row in layers["layers"]}
        self.files = {}
        self.range_data = {}
        self.inherited = {}
        self.markers = {}
        self.groups = []
        for group in (*config["components"], *config["inherited"]):
            owner = group.get("technology")
            if "min_release" in group and (owner or "release" in group
                                           and version(group["release"]) != version(group["min_release"])):
                raise ValueError(f"min_release {group['min_release']!r} conflicts with another release of its component")
            if owner and owner.endswith(".json"):
                path = directory / owner
                policy = read(path if path.exists() else source / owner)
                tag = policy["release"]
                if owner == "thkox.json" and not path.exists() and reader_boundary is not None:
                    tag = reader_boundary
                marker_name = policy.get("marker") or policy["markers"]["hvt"]
                self.markers[marker_name] = tag
                self.files["tech/" + owner] = tag
            elif owner:
                layer = drawings.get(owner)
                if layer is None and installed:
                    layer = next(row for row in read(source / "layers.json")["layers"]
                                 if row["name"] == owner)
                tag = (layer or {}).get("release")
            else:
                tag = group["min_release"] if "min_release" in group else group.get("release")
            checked_release(tag, owner or "inherited declarations")
            if group in config["components"]:
                if "max_release" in group:
                    maximum = checked_release(group["max_release"], group["label"])
                    if version(maximum) < version(tag):
                        raise ValueError(f"{group['label']}: maximum release precedes ownership")
                self.groups.append(dict(group, release=tag))
                if "range_data" in group:
                    path = group["range_data"]
                    if path != AC_RANGE or path in self.range_data or path not in group["installed"]:
                        raise ValueError(f"{path}: invalid range data registration")
                    self.range_data[path] = tag
            self.files.update((path, tag) for path in group["files"])
            for key in ("rules", "derived"):
                self.inherited.update(((key, name), tag) for name in group.get(key, ()))

        # Validate supplements before an electrical reader indexes files by name.
        for path in (self.root / "devices").rglob("*.json"):
            document = read(path)
            relative = path.relative_to(self.root).as_posix()
            if not isinstance(document, dict):
                raise ValueError(f"{relative}: expected a device or declaration object")
            if relative == AC_RANGE or "name" not in document or document.keys() & SUPPLEMENT_FIELDS:
                if (not self.includes(relative, kit_version(directory), document)
                        and installed and relative == AC_RANGE):
                    raise ValueError(f"{relative}: range declaration belongs to a later release")

    def row_release(self, kind, row, parent=None):
        key = "id" if kind == "rules" else "name"
        if not isinstance(row, dict) or not isinstance(row.get(key), str) or not row[key]:
            raise ValueError(f"Missing {key} in {kind} declaration")
        name = row[key]
        tags = []
        for field in ("release", "applies_from"):
            if field in row:
                tag = row[field]
                if kind == "layers" and tag == "v1.x":
                    tag = self.markers.get(name)
                tags.append(checked_release(tag, name))
        if len({version(tag) for tag in tags}) > 1:
            raise ValueError(f"{name}: conflicting releases {tags}")
        if tags:
            return tags[0]
        inherited = parent if parent is not None else self.inherited.get((kind, name))
        return checked_release(inherited, name)

    def includes(self, path, selected, declaration=None):
        location = _release_path(path, root=self.root)
        path = location.as_posix()
        candidates = (location, *location.parents)
        parents = [self.files[str(key)] for key in candidates if str(key) in self.files]
        if path == AC_RANGE:
            tag = self.range_data.get(path)
            if tag is None:
                if declaration is None:
                    return False
                raise ValueError(f"{path}: missing range data registration")
            parents.append(tag)
        if path == LAYOUT_OPTION and declaration is None:
            option = self.root / path
            if not option.is_file():
                return False
            declaration = read(option)
        if declaration is not None:
            if not isinstance(declaration, dict):
                raise ValueError(f"{path}: expected a device or declaration object")
            if not parents:
                checked_release(declaration.get("release"), path)
            name = device_name(path, declaration)
            if "release" in declaration:
                tag = checked_release(declaration["release"], path)
                if path == AC_RANGE and version(tag) != version(self.range_data[path]):
                    raise ValueError(f"{path}: release must match its range data owner {self.range_data[path]}")
                parents.append(tag)
            if path == LAYOUT_OPTION:
                eligible = []
                for base in declaration["bases"]:
                    relative = f"devices/thkox/{base}.json"
                    if not (self.root / relative).is_file():
                        raise ValueError(f"{path}: missing base {relative}")
                    contract = read(self.root / relative)
                    eligible.append(self.includes(relative, selected, contract))
                if not all(eligible):
                    return False
            if name is not None and self.installed_non_mos_devices is not None:
                required_count = 0 if declaration.get("spice_model") else 1
                if self.installed_non_mos_devices.count(name) != required_count:
                    raise ValueError(f"tech/kit.json: non_mos_devices disagrees with {path}")
        library = path.startswith("models/lib/") and path.endswith(".lib")
        if not parents and (library or path.startswith("generators/pcells/")):
            checked_release(None, path)
        return all(reached(tag, selected) for tag in parents)

    def body_modes(self, selected):
        option = self.root / LAYOUT_OPTION
        if option.is_file():
            declaration = read(option)
            if self.includes(LAYOUT_OPTION, selected, declaration):
                return [declaration["default"], *declaration["options"]]
        return ["tied"]

    def required_installed(self, selected, *, source=None):
        """Return mandatory installed paths for the selected release."""
        return {name for group in self.groups
                if group.get("required") and reached(group["release"], selected)
                and ("max_release" not in group or selected <= version(group["max_release"]))
                and (source is None or source in group["files"])
                for name in group["installed"]}


class Projection:
    def __init__(self, directory=ROOT / "tech", selected=None, *, overlay=None):
        directory = Path(directory)
        self.directory = overlay or directory
        self.version = kit_version(self.directory) if selected is None else selected
        self.data = {name: read(directory / name)
                     for name in TECH_FILES if name != "thkox.json"}
        if overlay is not None:
            for name in ("layers.json", "rules.json", "stack.json"):
                self.data[name] = read(overlay / name)
        policy = directory / "thkox.json"
        oxide = read(policy if policy.exists() else ROOT / "tech/thkox.json")
        if version(oxide.get("release")) is None:
            raise ValueError("Invalid oxide policy release")
        self.oxide = uses_oxide(directory, self.version)
        if self.oxide:
            if not policy.exists():
                raise FileNotFoundError(f"Missing thick-oxide policy: {policy}")
            self.data["thkox.json"] = oxide
        hvt = self.data["hvt.json"]
        if not reached(hvt["release"], self.version):
            raise ValueError("The kit version predates the high-threshold technology")
        layers = self.data["layers.json"]
        self.ownership = Ownership(self.directory, layers)
        for extension in (hvt, oxide):
            extension["rules"] = [row for row in extension["rules"] if reached(
                self.ownership.row_release("rules", row, extension["release"]), self.version)]
        excluded = {row["name"] for row in layers["layers"]
                    if not reached(self.ownership.row_release("layers", row), self.version)}
        derived = layers["derived"]
        layers["derived"] = [row for row in derived
                             if reached(self.ownership.row_release("derived", row), self.version)]
        excluded.update(row["name"] for row in derived if row not in layers["derived"])
        self.excluded_gds = {row["gds_layer"]: row["name"] for row in layers["layers"]
                             if row["name"] in excluded}
        layers["layers"] = [row for row in layers["layers"] if row["name"] not in excluded]
        if "inductor" in excluded:
            layers["description"] = layers["description"].replace("momcap and inductor", "and momcap")
        rules = self.data["rules.json"]
        self.excluded_names = excluded
        active = []
        for row in rules["rules"]:
            if not reached(self.ownership.row_release("rules", row), self.version):
                self.excluded_names.add(row["id"])
                continue
            if "severity" in row:
                row["severity"] = {tag: value for tag, value in row["severity"].items()
                                   if reached(checked_release(tag, row["id"]), self.version)}
            active.append(row)
        rules["rules"] = active
        for row in rules["rules"]:
            if row["id"] == "GRID.1":
                row["layers"] = [name for name in row["layers"] if name not in excluded]
        if not self.oxide:
            coverage = next(row for row in hvt["rules"] if row["id"] == oxide["extends"])
            expected = [oxide['marker']] if policy.exists() else []
            if coverage["excluded_layers"] != expected:
                raise ValueError("Invalid threshold coverage exclusions")
            coverage["excluded_layers"] = []
            coverage["note"] = coverage["note"].removesuffix(" Any thick-oxide intersection with a gate is refused.")

    def includes(self, path, declaration=None):
        return self.ownership.includes(path, self.version, declaration)

    @property
    def body_modes(self):
        return self.ownership.body_modes(self.version)

    @property
    def omitted(self):
        # Labeled components are described in the published limits. A component
        # with min_release has no label but its installed files are omitted too.
        # Optional development paths are still projected by includes().
        return [group for group in self.ownership.groups
                if ("label" in group or "min_release" in group) and not reached(group["release"], self.version)]


@lru_cache(maxsize=1)
def checkout_ownership():
    return Ownership(ROOT / "tech")


def ownership(directory):
    if Path(directory) == ROOT / "tech":
        return checkout_ownership()
    return Ownership(directory)


def selected_body_modes(directory):
    return ownership(directory).body_modes(kit_version(directory))


def device_contracts(root=ROOT):
    """Read the selected device contracts, excluding supplemental declarations."""
    root = Path(root)
    directory = root / "devices"
    owners = ownership(root / "tech")
    selected = kit_version(root / "tech")
    devices = {}
    for folder in (directory, directory / "hvt", directory / "thkox"):
        for path in sorted(folder.glob("*.json")):
            relative = path.relative_to(root).as_posix()
            declaration = read(path)
            if owners.includes(relative, selected, declaration):
                name = device_name(relative, declaration)
                if name is not None:
                    devices[name] = declaration
    return devices


def includes(path, selected=None, declaration=None):
    return checkout_ownership().includes(path, kit_version() if selected is None else selected, declaration)


def later_components(selected):
    return [group for group in checkout_ownership().groups if not reached(group["release"], selected)]


def module_path(path):
    if path.endswith('.pyc'):
        if '/__pycache__/' not in path:
            return str(Path(path).with_suffix('.py'))
        try:
            path = source_from_cache(path)
        except ValueError:
            pass
    return path


def later_file(path, groups):
    path = module_path(path)
    return any(fnmatchcase(path, pattern) for group in groups for pattern in group["installed"])


def installed_text(path, selected=None, *, omitted=None, root=None):
    """Project marked fragments in shared installation inputs."""
    text = ((ROOT if root is None else root) / path).read_text()
    if omitted is None:
        omitted = later_components(kit_version() if selected is None else selected)
    edits = []
    for group in omitted:
        for edit in group.get("fragments", []):
            if edit["path"] == path:
                edits.append(edit)
    return project_fragments(text, edits)


def project_fragments(text, edits):
    """Apply ordered text fragments to a source or staged installation."""
    for edit in edits:
        start = text.index(edit["start"])
        end = text.index(edit["end"], start) if "end" in edit else start + len(edit["start"])
        text = text[:start] + edit.get("replacement", "") + text[end:]
    return text
