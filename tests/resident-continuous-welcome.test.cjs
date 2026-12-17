const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),{pathToFileURL}=require('node:url'),{createRequire}=require('node:module')
const load=file=>import(pathToFileURL(path.resolve(file)).href)

test('brief welcome stays bounded and layers only onto arms, preserving conversational head and lips',async()=>{
 const {continuousWelcomeBody,continuousWelcomeLive2d}=await load('airi_overlay/resident-gestures.js')
 for(let now=0;now<=28000;now+=100){
  const pose=continuousWelcomeBody(now),gentle=continuousWelcomeBody(now,true),live=continuousWelcomeLive2d(now)
  if(now>3600)assert.ok(Math.max(Math.abs(pose.leftLowerArm[2]),Math.abs(pose.rightLowerArm[2]))<15)
  assert.ok(Object.values(pose).flat().every(n=>Number.isFinite(n)&&Math.abs(n)<=150))
  assert.ok(Math.abs(gentle.rightHand[0])<=Math.abs(pose.rightHand[0]))
  assert.ok(!Object.keys(pose).some(k=>/head|spine|chest|eye|mouth/i.test(k)))
  assert.ok(Object.keys(live).every(k=>/^Param(?:Arm|Hand|Shoulder)/.test(k)))
 }
 assert.notDeepEqual(continuousWelcomeBody(0),continuousWelcomeBody(2800))
 assert.equal(continuousWelcomeBody(NaN),undefined)
})

test('native VRM varies arm poses, rests while listening, and restores hidden or reduced-motion authored poses without drift',async()=>{
 const ts=require(path.resolve('.vendor/airi/node_modules/typescript')),three=createRequire(path.resolve('.vendor/airi/packages/stage-ui-three/package.json'))('three')
 const gesture=await load('airi_overlay/resident-gestures.js'),display=await load('airi_overlay/resident-display.js'),gaze=await load('airi_overlay/resident-gaze-state.js')
 let now=1200;const exports={},media={matches:false},doc={hidden:false,body:{dataset:{cloudView:'resident'}}}
 const scope={exports,require:id=>id==='three'?three:id.includes('resident-display')?display:id.includes('gaze-state')?gaze:gesture,document:doc,matchMedia:()=>media,performance:{now:()=>now}}
 const previous=global.document;global.document=doc
 try{
  vm.runInContext(ts.transpileModule(fs.readFileSync('airi_overlay/cloud-vrm-gestures.ts','utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText,vm.createContext(scope))
  const names=['head','chest','spine','leftShoulder','rightShoulder','leftUpperArm','rightUpperArm','leftLowerArm','rightLowerArm','leftHand','rightHand'],bones=Object.fromEntries(names.map(n=>[n,new three.Object3D()]))
  // Real models start from an authored arms-down pose, not identity. The
  // welcome pose must remain the same and restore that original on exit.
  bones.rightUpperArm.quaternion.setFromEuler(new three.Euler(.1, .2, 1.1))
  bones.leftUpperArm.quaternion.setFromEuler(new three.Euler(.1, -.2, -1.1))
  const baseline=Object.fromEntries(names.map(n=>[n,bones[n].quaternion.clone()]))
  const expressions={}
  const vrm={humanoid:{getNormalizedBoneNode:n=>bones[n]},expressionManager:{expressionMap:{happy:{},blinkLeft:{},blinkRight:{}},setValue:(k,v)=>{expressions[k]=v}}},run=()=>{for(let i=0;i<100;i++)motion.update(vrm,1/60)},motion=exports.residentVrmGesture()
  motion.update(vrm,1/60);now+=1200;run();assert.ok(bones.rightLowerArm.quaternion.angleTo(new three.Quaternion())>.1,'no active dialogue must still wave')
  const angles=gesture.continuousWelcomeBody(1200).rightUpperArm.map(n=>n*Math.PI/180)
  assert.ok(bones.rightUpperArm.quaternion.angleTo(new three.Quaternion().setFromEuler(new three.Euler(...angles)))<1e-5,'authored idle must not push waving hands out of the close-up')
  const first=bones.rightUpperArm.quaternion.clone();for(let i=0;i<1000;i++)motion.update(vrm,1/60);assert.ok(first.angleTo(bones.rightUpperArm.quaternion)<1e-5)
  for(const kind of ['speaking','listen','care']){
   now+=1100;scope.__NEIGHBOUR_RESIDENT_GESTURE__={kind,start:now-650,duration:2600,continuous:kind==='speaking'};run()
   assert.ok(Number.isFinite(bones.rightHand.quaternion.w)&&Number.isFinite(bones.leftHand.quaternion.w));if(kind==='care'||kind==='listen')assert.ok(bones.rightHand.quaternion.angleTo(new three.Quaternion())<.001)
   assert.ok(bones.head.quaternion.angleTo(new three.Quaternion())>.0001,kind+' retains conversational head motion')
  }
  media.matches=true;motion.update(vrm,1/60);assert.ok(names.every(n=>bones[n].quaternion.angleTo(baseline[n])<1e-5))
  assert.equal(expressions.happy||0,0,'reduced motion resets mascot smile')
  media.matches=false;delete scope.__NEIGHBOUR_RESIDENT_GESTURE__;run();doc.hidden=true;motion.update(vrm,1/60);assert.ok(names.every(n=>bones[n].quaternion.angleTo(baseline[n])<1e-5))
 }finally{global.document=previous}
})

test('LED exhibition mode fits full body and drives VRM and Live2D smile + blink expressions, restoring cleanly',async()=>{
 const {fullBodyLedFraming,isLedExhibitionViewport}=await load('airi_overlay/resident-display.js')
 const previous={document:global.document,innerWidth:global.innerWidth,innerHeight:global.innerHeight}
 try{
  global.document={body:{dataset:{cloudView:'resident'}}}
  for(const [w,h,expected] of [[128,384,true],[256,768,true],[512,1536,true],[800,2400,true],[390,844,false],[768,1024,false],[1280,720,false]]){
   global.innerWidth=w;global.innerHeight=h
   assert.equal(isLedExhibitionViewport(),expected,`${w}x${h}`)
  }
  const full=fullBodyLedFraming({left:-50,right:50,top:-100,bottom:100},{width:256,height:768})
  assert.ok(full&&-100*full.scale+full.y>=768*.09&&100*full.scale+full.y<=768,'enlarged LED framing shows full body below top QR card')
  global.document.body.dataset.cloudView='settings';assert.equal(isLedExhibitionViewport(),false)
 }finally{Object.assign(global,previous)}

 const ts=require(path.resolve('.vendor/airi/node_modules/typescript')),gesture=await load('airi_overlay/resident-gestures.js'),gaze=await load('airi_overlay/resident-gaze-state.js')
 let now=3200;const exports={},media={matches:false},doc={hidden:false,body:{dataset:{cloudView:'resident'}}}
 const scope={exports,require:id=>id.includes('gaze-state')?gaze:gesture,matchMedia:()=>media,document:doc,innerWidth:256,innerHeight:768,parent:global,performance:{now:()=>now}}
 vm.runInContext(ts.transpileModule(fs.readFileSync('airi_overlay/cloud-gestures.ts','utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText,vm.createContext(scope))
 const ids=['ParamArmRA','ParamHandR','ParamEyeLSmile','ParamMouthForm','ParamEyeLOpen'],values={ParamArmRA:.1,ParamHandR:0,ParamEyeLSmile:0,ParamMouthForm:0,ParamEyeLOpen:1}
 const model={getModel:()=>({parameters:{ids,minimumValues:[-1,-1,0,-1,0],maximumValues:[1,1,1,1,1]}}),getParameterValueById:k=>values[k],setParameterValueById:(k,v)=>{values[k]=v}}
 const ctx={model,modelParameters:{value:Object.freeze({})}},plugin=exports.residentGesturePlugin()
 const oldInner={doc:global.document,w:global.innerWidth,h:global.innerHeight,p:global.parent}
 global.document=doc;global.innerWidth=256;global.innerHeight=768;global.parent=global
 try{
  for(let i=0;i<30;i++){now=3150+i*10;plugin(ctx)}
  assert.ok(values.ParamEyeLSmile>0.1,'Live2D mascot smiles in LED mode')
  assert.ok(values.ParamEyeLOpen<0.95,'Live2D mascot blinks in LED mode')
  media.matches=true;plugin(ctx)
  assert.ok(Math.abs(values.ParamEyeLOpen-1)<1e-6,'reduced motion restores open eyes')
 }finally{global.document=oldInner.doc;global.innerWidth=oldInner.w;global.innerHeight=oldInner.h;global.parent=oldInner.p}
})

test('Live2D arm rig greets gently, restores reduced motion, and never writes nonexistent arms',async()=>{
 const ts=require(path.resolve('.vendor/airi/node_modules/typescript')),gesture=await load('airi_overlay/resident-gestures.js'),gaze=await load('airi_overlay/resident-gaze-state.js')
 let now=1300;const exports={},media={matches:false},doc={hidden:false,body:{dataset:{cloudView:'resident'}}}
 const scope={exports,require:id=>id.includes('gaze-state')?gaze:gesture,matchMedia:()=>media,document:doc,performance:{now:()=>now}}
 vm.runInContext(ts.transpileModule(fs.readFileSync('airi_overlay/cloud-gestures.ts','utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText,vm.createContext(scope))
 const ids=['ParamArmRA','ParamHandR'],values={ParamArmRA:.1,ParamHandR:0},writes=[]
 const model={getModel:()=>({parameters:{ids,minimumValues:[-1,-1],maximumValues:[1,1]}}),getParameterValueById:k=>values[k]||0,setParameterValueById:(k,v)=>{values[k]=v;writes.push(k)}}
 const ctx={model,modelParameters:{value:Object.freeze({})}},plugin=exports.residentGesturePlugin()
 plugin(ctx);now+=1300;plugin(ctx);const arm=values.ParamArmRA;assert.notEqual(arm,.1)
 for(let i=0;i<1000;i++){now+=16;plugin(ctx)};assert.ok(Math.abs(values.ParamArmRA-.1)<1e-6)
 scope.__NEIGHBOUR_RESIDENT_GESTURE__={kind:'speaking',start:now-1300,duration:2600,continuous:true};for(let i=0;i<30;i++){now+=16;plugin(ctx)};assert.ok(Math.abs(values.ParamArmRA-.1)<.16)
 assert.equal(writes.includes('ParamArmLA'),false);assert.ok(Object.values(values).every(Number.isFinite))
 media.matches=true;plugin(ctx);assert.ok(Math.abs(values.ParamArmRA-.1)<1e-7)
})

test('LED exhibition full-body framing keeps entire Live2D geometry inside canvas above QR card without altering model metadata',async()=>{
 const {galleryFraming}=await load('airi_overlay/gallery-fit.js')
 const previous={document:global.document,innerWidth:global.innerWidth,innerHeight:global.innerHeight}
 try{
  global.document={body:{dataset:{cloudView:'resident'}}};global.innerWidth=256;global.innerHeight=768
  const vertices=[[100,0,300,0,300,500,100,500],[0,800,1000,800,1000,2000,0,2000]]
  const model={internalModel:{width:1000,height:2000,settings:{json:{}},coreModel:{getDrawableCount:()=>2,getDrawableOpacity:()=>1},getDrawableVertices:i=>vertices[i],localTransform:{apply:p=>p}}}
  const fit=galleryFraming(model,{width:256,height:768},{scale:1,x:0,y:0},'unaltered-model')
  const minX=(0-500)*fit.scale+fit.x,maxX=(1000-500)*fit.scale+fit.x
  const minY=(0-1000)*fit.scale+fit.y,maxY=(2000-1000)*fit.scale+fit.y
  assert.ok(minY>=768*.09&&maxY<=768&&(maxX-minX)>256*1.05,'enlarged Live2D stays below top QR card with full feet visible')
  assert.deepEqual(model.internalModel.settings.json,{})
 }finally{Object.assign(global,previous)}
})

test('isMascotLedMode detects narrow portrait and stretched LED displays only, never phones desktop or staff',async()=>{
 const {isMascotLedMode}=await load('airi_overlay/resident-gestures.js')
 const previous={document:global.document,innerWidth:global.innerWidth,innerHeight:global.innerHeight,parent:global.parent}
 try{
  global.document={body:{dataset:{cloudView:'resident'}}}
  global.parent=global
  for(const [w,h,expected] of [[256,768,true],[360,1080,true],[288,864,true],[390,844,false],[768,1024,false],[1280,720,false]]){
   global.innerWidth=w;global.innerHeight=h
   assert.equal(isMascotLedMode(),expected,`${w}x${h}`)
  }
  global.innerWidth=1920;global.innerHeight=1080
  global.parent={document:{body:{hasAttribute:name=>name==='data-led-stretch'}}}
  assert.equal(isMascotLedMode(),true,'parent stretch attribute enables mascot wave for custom ratios')
  global.document.body.dataset.cloudView='settings'
  assert.equal(isMascotLedMode(),false,'staff settings never enables mascot wave')
 }finally{Object.assign(global,previous)}
})

test('isFriendlyResidentMode enables smiling/waving for desktop, mobile and LED resident views, never staff settings',async()=>{
 const {isFriendlyResidentMode}=await load('airi_overlay/resident-gestures.js')
 const previous={document:global.document,innerWidth:global.innerWidth,innerHeight:global.innerHeight}
 try{
  for(const [w,h] of [[1280,720],[390,844],[256,768]]){
   global.innerWidth=w;global.innerHeight=h
   global.document={body:{dataset:{cloudView:'resident'}}}
   assert.equal(isFriendlyResidentMode(),true,`${w}x${h} resident enables friendly smiling/waving`)
  }
  global.document={body:{dataset:{cloudView:'settings'}}}
  assert.equal(isFriendlyResidentMode(),false,'staff settings never enables friendly smiling/waving')
  global.document={body:{dataset:{}}}
  assert.equal(isFriendlyResidentMode(),false,'missing cloudView does not enable friendly smiling/waving')
 }finally{Object.assign(global,previous)}
})
