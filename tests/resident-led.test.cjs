const test=require('node:test'),assert=require('node:assert/strict'),path=require('node:path'),fs=require('node:fs'),vm=require('node:vm'),{pathToFileURL}=require('node:url'),{createRequire}=require('node:module')
const load=file=>import(pathToFileURL(path.resolve(file)).href)
test('LED viewport threshold includes smaller displays but not ordinary phones, landscape or invalid dimensions',async()=>{
 const {isLedViewport}=await load('airi_overlay/resident-display.js')
 for(const [w,h,expected] of [[256,768,true],[192,640,true],[128,384,true],[256,769,false],[257,768,false],[390,844,false],[768,256,false],[0,768,false],[-1,2,false],[NaN,768,false]]) assert.equal(isLedViewport(w,h),expected,`${w}x${h}`)
})
test('LED Live2D frames the entire character cleanly above the QR card without changing author metadata and reverts outside exhibition view',async()=>{
 const original={document:global.document,innerWidth:global.innerWidth,innerHeight:global.innerHeight}
 try{
  global.document={body:{dataset:{cloudView:'resident'}}};global.innerWidth=256;global.innerHeight=768
  const {galleryFraming}=await load('airi_overlay/gallery-fit.js')
  const {fullBodyLedFraming}=await load('airi_overlay/resident-display.js')
  const model={internalModel:{width:1000,height:2000,settings:{json:{}},coreModel:{getDrawableCount:()=>1,getDrawableOpacity:()=>1},getDrawableVertices:()=>[0,0,1000,2000],localTransform:{apply:p=>p}}},fallback=Object.freeze({scale:9,x:400,y:-200})
  const value=galleryFraming(model,{width:248,height:768},fallback,'user-own-model')
  const expected=fullBodyLedFraming({left:0,right:1000,top:0,bottom:2000},{width:248,height:768})
  assert.notEqual(value,fallback);assert.ok(Math.abs(value.scale-expected.scale)<1e-8)
  assert.ok(value.y-1000*value.scale>=768*.09&&value.y+1000*value.scale<=768,'enlarged Live2D shows full body including shoes below top QR card')
  assert.deepEqual(model.internalModel.settings.json,{})
  global.innerWidth=1280;global.innerHeight=720;assert.equal(galleryFraming(model,{width:390,height:500},fallback,'user-own-model'),fallback)
  global.innerWidth=256;global.document.body.dataset.cloudView='settings';assert.equal(galleryFraming(model,{width:248,height:768},fallback),fallback)
 }finally{Object.assign(global,original)}
})
test('VRM LED full-body projection fits entire model above the QR card, leaves physics intact and restores on resize',async()=>{
 const ts=require(path.resolve('.vendor/airi/node_modules/typescript')),three=createRequire(path.resolve('.vendor/airi/packages/stage-ui-three/package.json'))('three')
 const exports={},doc={body:{dataset:{cloudView:'resident'}}},display=await load('airi_overlay/resident-display.js'),gesture=await load('airi_overlay/resident-gestures.js'),gaze=await load('airi_overlay/resident-gaze-state.js')
 const original={document:global.document,innerWidth:global.innerWidth,innerHeight:global.innerHeight}
 global.document=doc;global.innerWidth=256;global.innerHeight=768
 try{
  const scope={exports,require:id=>id==='three'?three:id.includes('resident-display')?display:id.includes('gaze-state')?gaze:gesture,document:doc,innerWidth:256,innerHeight:768}
  vm.runInContext(ts.transpileModule(fs.readFileSync('airi_overlay/cloud-vrm-gestures.ts','utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText,vm.createContext(scope))
  const root=new three.Group(),model=new three.Group();root.add(model);root.position.set(2,4,0);model.add(new three.Mesh(new three.BoxGeometry(1,2,.1),new three.MeshBasicMaterial()))
  const camera=new three.PerspectiveCamera(40,256/768,.01,100);camera.position.set(0,1,3);camera.lookAt(0,1,0);camera.updateMatrixWorld(true)
  const before={position:root.position.clone(),scale:root.scale.clone(),camera:camera.position.clone(),quaternion:camera.quaternion.clone()};const fit=exports.residentVrmDisplay()
  fit.update({scene:model},camera)
  assert.ok(root.position.equals(before.position)&&root.scale.equals(before.scale),'view fitting must not disturb VRM physics transforms')
  assert.equal(camera.view?.enabled,true)
  const box=new three.Box3().setFromObject(model)
  for(const x of [box.min.x,box.max.x])for(const y of [box.min.y,box.max.y])for(const z of [box.min.z,box.max.z]){const p=new three.Vector3(x,y,z).project(camera);assert.ok(Math.abs(p.x)<=1.25&&p.y>=-1.0&&p.y<=0.85,JSON.stringify(p))}
  const position=root.position.clone(),scale=root.scale.clone()
  for(let i=0;i<500;i++)fit.update({scene:model},camera)
  assert.ok(root.position.equals(position)&&root.scale.equals(scale));assert.ok(camera.position.equals(before.camera)&&camera.quaternion.equals(before.quaternion))
  global.innerWidth=1280;global.innerHeight=720;scope.innerWidth=1280;scope.innerHeight=720;fit.update({scene:model},camera)
  assert.ok(root.position.equals(before.position)&&root.scale.equals(before.scale))
  assert.equal(camera.view,null)
 }finally{Object.assign(global,original)}
})
test('VRM LED framing ignores T-pose arm width, spring colliders and remount compounding on portrait LED',async()=>{
 const ts=require(path.resolve('.vendor/airi/node_modules/typescript')),three=createRequire(path.resolve('.vendor/airi/packages/stage-ui-three/package.json'))('three')
 const exports={},doc={body:{dataset:{cloudView:'resident'}}},display=await load('airi_overlay/resident-display.js'),gesture=await load('airi_overlay/resident-gestures.js'),gaze=await load('airi_overlay/resident-gaze-state.js')
 const original={document:global.document,innerWidth:global.innerWidth,innerHeight:global.innerHeight}
 global.document=doc;global.innerWidth=360;global.innerHeight=1080
 try{
  const scope={exports,require:id=>id==='three'?three:id.includes('resident-display')?display:id.includes('gaze-state')?gaze:gesture,document:doc,innerWidth:360,innerHeight:1080}
  vm.runInContext(ts.transpileModule(fs.readFileSync('airi_overlay/cloud-vrm-gestures.ts','utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText,vm.createContext(scope))
  const model=new three.Group()
  const bodyMesh=new three.Mesh(new three.BoxGeometry(1.4,1.6,.28),new three.MeshBasicMaterial());bodyMesh.position.set(0,0.8,0)
  const colliderMesh=new three.Mesh(new three.BoxGeometry(4,2,2),new three.MeshBasicMaterial());colliderMesh.name='VRMC_springBone_collider_torso';colliderMesh.position.set(0,1,0)
  model.add(bodyMesh,colliderMesh)
  const bones={hips:new three.Object3D(),head:new three.Object3D(),leftFoot:new three.Object3D(),rightFoot:new three.Object3D()}
  bones.hips.position.set(0,0.85,0);bones.head.position.set(0,1.5,0);bones.leftFoot.position.set(-0.08,0,0);bones.rightFoot.position.set(0.08,0,0)
  model.add(bones.hips,bones.head,bones.leftFoot,bones.rightFoot);model.updateMatrixWorld(true)
  const vrm={scene:model,humanoid:{getRawBoneNode:name=>bones[name]}}
  const camera=new three.PerspectiveCamera(40,360/1080,.01,100);camera.position.set(0.08,1.15,-1.55);camera.lookAt(0,1.12,0);camera.updateMatrixWorld(true)
  const fit1=exports.residentVrmDisplay()
  fit1.update(vrm,camera)
  const view1=JSON.stringify(camera.view)
  const headP=bones.head.getWorldPosition(new three.Vector3()).project(camera)
  const footP=bones.leftFoot.getWorldPosition(new three.Vector3()).project(camera)
  const bodyFrac=(headP.y-footP.y)/2
  const topFrac=(1-headP.y)/2
  assert.ok(bodyFrac>=0.65&&bodyFrac<=0.90,`LED VRM full height ${bodyFrac} stays enlarged without T-pose shrinking`)
  assert.ok(topFrac>=0.10&&topFrac<=0.32&&footP.y>=-0.96,`head (${topFrac}) below top QR card and feet (${footP.y}) visible`)
  const fit2=exports.residentVrmDisplay()
  fit2.update(vrm,camera)
  assert.equal(JSON.stringify(camera.view),view1,'remounting residentVrmDisplay without prior restore must not compound camera zoom-out')
  global.innerWidth=1280;global.innerHeight=720;scope.innerWidth=1280;scope.innerHeight=720
  fit2.update(vrm,camera)
  assert.equal(camera.view,null)
 }finally{Object.assign(global,original)}
})
