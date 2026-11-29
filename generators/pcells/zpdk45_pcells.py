# zpdk45 project code (Apache-2.0), run by KLayout.
# KLayout is a separate GPL program used by the PDK, not distributed with it.
"""Thin KLayout PCells over the contract-validated rectangle generators.

Importing this module requires only Python. Call register(pya_or_db, root),
where root is directory D (generators/pcells, tech, devices). Numeric defaults
are the resolved contract minima; enum defaults are the first contract choice.
For coupled stacks, the default top is the first connection of default bottom.
Use create for synchronous ValueError diagnostics: KLayout itself catches
produce_impl errors and leaves an empty raw variant.
MOS drawn_m/dummies are layout-only off/on choices declared in mos.py;
they default to off and are never added to electrical device contracts.
"""
from fractions import Fraction
import json
from pathlib import Path

from . import passive, tapvia
from .contracts import load_contracts
from .mos import LAYOUT_OPTIONS, MOS_DEVICES, mos as generate_mos
from . import thkox

_registration = None


def contracts(root):
    """Resolve symbolic parameter references without copying a contract axis."""
    root = Path(root)
    devices = {p.stem: json.loads(p.read_text()) for p in sorted((root / 'devices').glob('*.json'))}

    def resolve(device, key, seen=()):
        identity = (device, key)
        if identity in seen:
            raise ValueError('Cyclic device parameter reference')
        spec = devices[device]['parameters'][key]
        if 'reference' in spec:
            ref = spec['reference']
            return resolve(ref['device'], ref['parameter'], seen + (identity,))
        return dict(spec)

    documents = {name: dict(doc, parameters={k: resolve(name, k) for k in doc['parameters']})
                 for name, doc in devices.items()}
    if (root / 'devices/hvt').is_dir():
        documents.update((name, doc) for name, doc in load_contracts(root).items()
                         if doc['threshold'] == 'hvt')
    documents.update(thkox.contracts(root))
    return documents


def resolver(root, device, parameters):
    if device == 'cap_mom':
        return passive.PassiveInputs(root, parameters['bottom'], parameters['top'])
    if device in ('dio_np', 'dio_pn'):
        return passive.DiodeInputs(root)
    return tapvia.Inputs(root)


def defaults(root, device, contract):
    parameters = {k: s.get('default', s['values'][0]) for k, s in contract['parameters'].items()
                  if s['type'] == 'enum'}
    for key, spec in contract['parameters'].items():
        if spec['type'] != 'enum':
            # Top must be chosen before resolving MOM's stack-dependent length.
            value = spec.get('default', spec['min'])
            if key == 'top' and 'connections' in contract:
                value = contract['connections'][parameters['bottom']][0]
            inputs = resolver(root, device, parameters) if device != 'cap_mom' or 'top' in parameters else tapvia.Inputs(root)
            number = inputs.resolve(value)
            parameters[key] = int(number) if spec['type'] == 'integer' else float(number)
    if device in MOS_DEVICES:
        parameters.update({key: choices[0] for key, choices in LAYOUT_OPTIONS.items()})
    return parameters


def parameter_specs(device, contract):
    """PCell controls include MOS layout choices without changing contracts."""
    result = dict(contract['parameters'])
    if device in MOS_DEVICES:
        result.update({key: dict(type='enum', unit=None, values=list(choices))
                       for key, choices in LAYOUT_OPTIONS.items()})
    return result


def geometry(root, device, parameters):
    """Select a generator; it validates parameters and constructs the geometry."""
    if device in MOS_DEVICES:
        value = generate_mos(device, root=root, **parameters)
    elif device in ('tap', 'via_stack', 'guard_ring'):
        value = tapvia.generate(device, root=root, **parameters)
    elif device in thkox.DEVICES:
        value = thkox.thkox(device, root=root, **parameters)
    elif device == 'ind_spiral':
        from .inductor import ind_spiral
        value = ind_spiral(root=root, **parameters)
    else:
        try:
            api = getattr(passive, device)
        except AttributeError:
            raise ValueError('Unknown device') from None
        value = api(root=root, **parameters)
    return tuple(value.rectangles if hasattr(value, 'rectangles') else value)


def check_dbu(layout, root):
    if layout.dbu != float(tapvia.Inputs(root).dbu_nm / 1000):
        raise ValueError('Layout DBU differs from technology DBU')


def register(db, root):
    """Register ZPDK45 using either injected pya or klayout.db; return the library."""
    root = Path(root).resolve()
    documents = contracts(root)

    class Declaration(db.PCellDeclarationHelper):
        def __init__(self, device, contract):
            super().__init__()
            self.device = device
            specifications = parameter_specs(device, contract)
            self.parameter_names = tuple(specifications)
            types = {'enum': self.TypeString, 'integer': self.TypeInt, 'number': self.TypeDouble}
            initial = defaults(root, device, contract)
            for key, spec in specifications.items():
                declaration = self.param(key, types[spec['type']], key, default=initial[key])
                for choice in spec.get('values', []):
                    declaration.add_choice(choice, choice)

        def display_text_impl(self):
            return self.device

        def produce_impl(self):
            check_dbu(self.layout, root)
            parameters = {k: getattr(self, k) for k in self.parameter_names}
            # Generate fully before inserting anything: a refusal is always empty.
            rectangles = geometry(root, self.device, parameters)
            for r in rectangles:
                self.cell.shapes(self.layout.layer(r.layer, r.datatype)).insert(db.Box(r.x1, r.y1, r.x2, r.y2))

    class ZPDK45(db.Library):
        def __init__(self):
            super().__init__()
            self.description = 'Predictive ZPDK45 contract PCells'
            self.layout().dbu = float(tapvia.Inputs(root).dbu_nm / 1000)
            # The helper installs parameter descriptors on type(self). Each
            # device needs its own class because contract positions differ.
            # Keep the base declaration inventory compatible with base kits.
            # Both groups register in the same KLayout library.
            self.declarations = {}
            for name, doc in documents.items():
                if name in thkox.DEVICES:
                    declaration = thkox.declaration(Declaration, name, doc)
                else:
                    declaration = type(name + 'PCell', (Declaration,), {})(name, doc)
                    if doc.get('threshold') != 'hvt':
                        self.declarations[name] = declaration
                self.layout().register_pcell(name, declaration)
            self.register('ZPDK45')

    library = ZPDK45()
    global _registration
    _registration = (db, root, documents, library)
    return library


def create(layout, device, params):
    """Create a variant, with synchronous generator validation before native calls.

    Omitted parameters use the declared defaults; unknown keys are refused.
    Registration is explicit and is replaced only by another call to register.
    """
    if _registration is None:
        raise ValueError('Register ZPDK45 before creating a cell')
    _, root, documents, _ = _registration
    if device not in documents:
        raise ValueError('Unknown device')
    check_dbu(layout, root)
    contract = documents[device]
    specifications = parameter_specs(device, contract)
    if set(params) - set(specifications):
        raise ValueError('Unknown parameter')
    parameters = dict(defaults(root, device, contract), **params)
    geometry(root, device, parameters)
    # KLayout treats Fraction as a string. Convert only after exact validation,
    # keeping the declared units for the native production callback.
    for key, value in parameters.items():
        if isinstance(value, Fraction):
            parameters[key] = int(value) if specifications[key]['type'] == 'integer' else float(value)
    cell = layout.create_cell(device, 'ZPDK45', parameters)
    if cell is None:
        raise ValueError('KLayout did not create the requested PCell')
    return cell
