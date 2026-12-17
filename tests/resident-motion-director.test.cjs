const test=require('node:test'),assert=require('node:assert/strict'),path=require('node:path'),{pathToFileURL}=require('node:url')
const load=()=>import(pathToFileURL(path.resolve('airi_overlay/resident-gestures.js')).href)
test('idle greets briefly then really rests; invitation intervals vary and do not force left/right alternation',async()=>{
 const {createResidentMotionDirector}=await load(),d=createResidentMotionDirector();let rest=0,wave=0,last='rest',sides=[]
 for(let t=0;t<240000;t+=100){const p=d.update(t);if(p.action==='rest')rest++;if(p.action==='wave'){wave++;if(last!=='wave')sides.push(p.side)}last=p.action}
 assert.ok(rest>1900,'at least 79% quiet rest');assert.ok(wave<260,'short invitations, not perpetual waves');assert.ok(sides.includes('left')&&sides.includes('right'));assert.ok(sides.some((x,i)=>i&&x===sides[i-1]),'dominant hand can repeat naturally')
})
test('listening suppresses attention-seeking; concern stays calm after audio stops until a new visitor',async()=>{
 const {createResidentMotionDirector}=await load(),d=createResidentMotionDirector();d.update(0)
 for(let t=1000;t<15000;t+=100)assert.equal(d.update(t,{kind:'listen',start:1000,duration:1700,continuous:true},true).action,'rest')
 assert.equal(d.update(15000,{kind:'care',start:15000,duration:3300,continuous:true}).kind,'care')
 for(let t=16000;t<65000;t+=100){const p=d.update(t);assert.equal(p.kind,'care');assert.equal(p.action,'rest')}
 assert.equal(d.update(66000,{kind:'greeting',start:66000,duration:3200}).kind,'greeting')
 assert.equal(d.update(67000,{kind:'greeting',start:66000,duration:3200}).action,'wave')
})
test('explanations use brief presenting gestures and pauses, without greeting waves; finite smooth arm targets',async()=>{
 const {createResidentMotionDirector,continuousWelcomeBody}=await load(),d=createResidentMotionDirector(),seen=new Set();d.update(0)
 let prev
 for(let t=4000;t<40000;t+=16){const p=d.update(t,{kind:'explain',start:4000,duration:3600,continuous:true},true);seen.add(p.action);assert.notEqual(p.action,'wave');const b=continuousWelcomeBody(t,false,'0',p);assert.ok(Object.values(b).flat().every(x=>Number.isFinite(x)&&Math.abs(x)<=150));if(prev)assert.ok(Math.max(...Object.keys(b).flatMap(k=>b[k].map((x,i)=>Math.abs(x-prev[k][i]))))<8,'no limb snaps');prev=b}
 assert.ok(seen.has('rest')&&seen.has('offer')&&seen.has('beat'))
})
test('LED mascot mode continuously alternates left/right greeting waves when idle, while staying calm during care and listen',async()=>{
 const {createResidentMotionDirector,continuousWelcomeBody,residentAmbientOffsets}=await load()
 const d=createResidentMotionDirector()
 let rightWaves=0,leftWaves=0,prev
 const turnXs=[]
 for(let t=0;t<30000;t+=16){
  const p=d.update(t,undefined,false,true)
  if(p.action==='wave'){
   if(p.side==='right')rightWaves++
   if(p.side==='left')leftWaves++
   const amb=residentAmbientOffsets(t,'idle',false,true,p)
   turnXs.push(amb.x)
   assert.equal(residentAmbientOffsets(t,'idle',true,true,p).x,0,'direct gaze centers head x')
  }
  const b=continuousWelcomeBody(t,false,'0',p)
  assert.ok(b.rightUpperArm[2]<=5&&b.leftUpperArm[2]>=-5,'never raises both arms over head')
  if(prev)assert.ok(Math.max(...Object.keys(b).flatMap(k=>b[k].map((x,i)=>Math.abs(x-prev[k][i]))))<8,'smooth mascot waving')
  prev=b
 }
 assert.ok(rightWaves>200&&leftWaves>200,'alternates left and right mascot waving continuously')
 assert.ok(Math.min(...turnXs)<-8&&Math.max(...turnXs)>8,'turns toward both sides')
 assert.equal(d.update(30100,{kind:'listen',start:30050,duration:1700,continuous:true},true,true).action,'rest')
 assert.equal(d.update(32000,{kind:'care',start:32000,duration:3300,continuous:true},false,true).kind,'care')
 assert.equal(d.update(36000,undefined,false,true).action,'rest')
})

test('mascotFaceOffsets provides warm smile, blinks and wink in mascot mode, and turns off in care or normal view',async()=>{
 const {mascotFaceOffsets}=await load()
 assert.equal(mascotFaceOffsets(100,'idle',false,{action:'wave',side:'right',amount:1}),undefined)
 assert.equal(mascotFaceOffsets(100,'care',true,{action:'wave',side:'right',amount:1}),undefined)
 const peak=mascotFaceOffsets(1600,'idle',true,{action:'wave',side:'right',amount:1})
 assert.ok(peak.smile>=0.65&&peak.blinkRight>0.7&&peak.blinkLeft<0.1,'wink during wave peak')
 const blink=mascotFaceOffsets(3210,'idle',true,{action:'rest',side:'right',amount:0})
 assert.ok(blink.smile>=0.35&&blink.blinkLeft>0.7&&blink.blinkRight>0.7,'periodic blink while smiling')
})

test('friendly resident mode keeps smiling and waving alongside active pointer gaze while staying calm in listen/care',async()=>{
 const {createResidentMotionDirector,mascotFaceOffsets,residentAmbientOffsets}=await load()
 const d=createResidentMotionDirector()
 let rightWaves=0,leftWaves=0
 for(let t=0;t<12000;t+=100){
  const p=d.update(t,undefined,true,true)
  const face=mascotFaceOffsets(t,p.kind,true,p)
  assert.ok(face&&face.smile>=0.38,'keeps smiling during idle even with pointer gaze')
  if(p.action==='wave'){
   if(p.side==='right')rightWaves++
   if(p.side==='left')leftWaves++
   assert.equal(residentAmbientOffsets(t,'idle',true,true,p).x,0,'ambient head x yields to pointer gaze')
  }
 }
 assert.ok(rightWaves>10&&leftWaves>10,'waves with both hands during idle even when pointer gaze is active')
 const listenPlan=d.update(12100,{kind:'listen',start:12050,duration:1700,continuous:true},true,true)
 assert.equal(listenPlan.action,'rest','listening pauses waving')
 const carePlan=d.update(13000,{kind:'care',start:13000,duration:3300,continuous:true},true,true)
 assert.equal(carePlan.kind,'care')
 assert.equal(mascotFaceOffsets(13000,carePlan.kind,true,carePlan),undefined,'care disables smile/wink')
})
