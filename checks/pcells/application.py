# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""KLayout application entry point: load the generated technology and library."""
import json
from pathlib import Path
import sys
import pya as db

root=Path(root)
out=Path(out)
pdk=root/'build/pdk'
sys.path.insert(0,str(pdk))
from generators.pcells import zpdk45_pcells as api
from generators.pcells.tapvia import Inputs

technology=db.Technology()
technology.load(str(pdk/'libs.tech/klayout/tech/zpdk45.lyt'))
i=Inputs(pdk)
assert technology.dbu==float(i.dbu_nm/1000)
source=db.Layout();source.dbu=technology.dbu;top=source.create_cell('ALL_PURPOSES')
expected={}
for layer in i.layers.values():
    for purpose,datatype in layer['purposes'].items():
        pair=(layer['gds_layer'],datatype)
        expected[pair]=layer['name']+'_'+purpose
        top.shapes(source.layer(*pair)).insert(db.Box(0,0,100,100))
source.write(str(out/'all-purpose.gds'))
loaded=db.Layout();loaded.read(str(out/'all-purpose.gds'),technology.load_layout_options)
actual={(loaded.get_info(n).layer,loaded.get_info(n).datatype):loaded.get_info(n).name for n in loaded.layer_indexes()}
assert actual==expected
view=db.LayoutView();view.load_layer_props(str(pdk/'libs.tech/klayout/tech/zpdk45.lyp'))
seen={};iterator=view.begin_layers()
while not iterator.at_end():
    node=iterator.current();seen[(node.source_layer,node.source_datatype)]=node.name;iterator.next()
assert seen=={pair:name.rsplit('_',1)[0]+'.'+name.rsplit('_',1)[1] for pair,name in expected.items()}
# Execute the generated autorun macro through the application macro API.
macro=db.Macro(str(pdk/'libs.tech/klayout/pymacros/zpdk45.lym'))
assert macro.run()==0
assert db.Library.library_by_name('ZPDK45') is not None
count=0
for name,contract in api.contracts(pdk).items():
    ly=db.Layout();ly.dbu=technology.dbu
    cell=api.create(ly,name,{})
    assert not cell.is_empty(),name
    params=api.defaults(pdk,name,contract)
    key=next(iter(params));params[key]='invalid'
    try:api.create(ly,name,params)
    except ValueError:pass
    else:raise AssertionError('Invalid parameter accepted')
    raw=ly.create_cell(name,'ZPDK45',params)
    assert raw is not None and all(db.Region(raw.begin_shapes_rec(ly.layer(*pair))).is_empty() for pair in expected),name
    count+=1
# A changed layer map must be observed by the same reader oracle.
bad=technology.load_layout_options;bad.layer_map=db.LayerMap()
changed=db.Layout();changed.read(str(out/'all-purpose.gds'),bad)
wrong={(changed.get_info(n).layer,changed.get_info(n).datatype):changed.get_info(n).name for n in changed.layer_indexes()}
assert wrong!=expected
(out/'application.json').write_text(json.dumps(dict(layer_purposes=len(expected),families=count,negative_controls=count+1)))
