// Playwright + Chrome + ffmpeg. Synthetic video, silence and isolated mocked requests.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const {execFileSync}=require("node:child_process");
const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
const ffmpeg=(...args)=>execFileSync("ffmpeg",["-loglevel","error",...args,"pipe:1"]);
const source=["-f","lavfi","-i","testsrc2=size=320x240:rate=20"];
const video=ffmpeg(...source,"-f","lavfi","-i","anullsrc","-t","4","-c:v","libx264","-c:a","aac",
  "-movflags","frag_keyframe+empty_moov","-f","mp4");
const voice=ffmpeg("-f","lavfi","-i","anullsrc","-t","2","-c:a","libopus","-f","ogg");
const poster=ffmpeg(...source,"-frames:v","1","-f","mjpeg");
const post=(mid,source="11")=>({mid:String(mid),source,name:"Канал "+source,published:1700000000+mid,
  category:"tech",body:"",kind:"messageText"});
const note=(mid,source="11",audio=false)=>({...post(mid,source),kind:audio?"messageVoiceNote":"messageVideoNote",
  media:{mime:audio?"audio/ogg":"video/mp4",duration:audio?2:4},playback:source+"-"+mid});
const clip=mid=>({...post(mid),kind:"messageVideo",saveable:true,media:{mime:"video/mp4",width:320,height:240,poster:true},
  body:"Подпись",entities:[{offset:0,length:7,type:{"@type":"textEntityTypeTextUrl",url:"https://example.org/"}}]});
const album={...clip(4),album:"100",parts:[1,2,3,4].map(clip)};
const chats=["11","12"].map(id=>({id,name:"Канал "+id,channel:true,active:id==="11",unread:3}));
const text=mid=>({...post(mid),body:"Синтетический текст. ".repeat(180)});

async function fixture(browser,options={}){
  const page=await browser.newPage({viewport:{width:390,height:844},isMobile:true,hasTouch:true});
  page.setDefaultTimeout(5000);
  const requests=[],errors=[],queue=[];
  page.on("pageerror",e=>errors.push(e.message));
  await page.route("**/*",async route=>{
    const url=new URL(route.request().url()),path=url.pathname;
    const send=opts=>route.fulfill(opts).catch(()=>{});
    if(["/","/reader.js","/reader.css","/favicon.svg","/access.js","/access.css","/icon-180.png"].includes(path)){
      const file="news_hub/web"+(path==="/"?"/index.html":path);
      if(options.baseline&&path.startsWith("/reader.")){
        const body=execFileSync("git",["show","f163524:"+file]);
        return send({body,contentType:path.endsWith(".js")?"application/javascript":"text/css"});
      }
      return send({path:file});
    }
    if(path.startsWith("/media/")){
      const isPoster=url.searchParams.has("poster"),mid=path.split("/").pop();
      const audio=!options.failedPreview&&url.searchParams.get("playback")==="11-7";
      const body=isPoster?poster:audio?voice:video;
      const request={path,mid,isPoster,bytes:body.length,at:Date.now()};
      requests.push(request);
      if(options.timing)await wait(50+body.length/500);
      request.received=Date.now();
      if(options.failPoster&&isPoster&&mid==="4")return send({status:404});
      if(options.failedPreview&&mid==="7"&&!url.searchParams.has("playback"))return send({status:503});
      const headers={"Cache-Control":"no-store","Accept-Ranges":"bytes",
        "Content-Type":isPoster?"image/jpeg":audio?"audio/ogg":"video/mp4"};
      if(route.request().headers().range){
        headers["Content-Range"]="bytes 0-"+(body.length-1)+"/"+body.length;
        return send({status:206,headers,body});
      }
      return send({headers,body});
    }
    if(path.startsWith("/api/playback/")){
      queue.push(path);
      if(options.delay)await wait(400);
      return send({json:{next:{"5":note(7,"11",!options.failedPreview),"7":note(9)}[path.split("/").pop()]||null}});
    }
    const json={
      "/session":{session:"mock"},
      "/api/auth":{state:"ready",connection:"Ready",sources:1},
      "/api/chats":{folders:{},counts:{},total:1,chats},
      "/api/open/11":{messages:options.failedPreview?[note(5),note(7)]:[note(5),text(6),text(8)],boundary:"0",unread:3},
      "/api/open/12":{messages:[note(5,"12")],boundary:"0",unread:1},
      "/api/history/11":{messages:[]},
      "/api/history/12":{messages:[]},
      "/api/timeline":{items:[album],sources:1,threshold:.5,queued:0,topicCounts:{tech:1}},
    }[path]||{};
    return send({json});
  });
  await page.goto("http://127.0.0.1:18902/#ticket=test");
  return {page,requests,queue,errors};
}

async function measure(browser,baseline){
  const {page,requests,errors}=await fixture(browser,{baseline,timing:true});
  await page.evaluate(()=>{
    window.framesReady={};
    for(const type of ["load","loadeddata"])document.addEventListener(type,async e=>{
      const el=e.target;
      if(!el.closest?.(".album"))return;
      const mid=new URL(el.src).pathname.split("/").pop();
      if(el.tagName==="IMG")await el.decode();
      if(!(mid in framesReady))framesReady[mid]=Date.now();
    },true);
  });
  const start=Date.now();
  await page.locator("#news").click();
  await page.waitForFunction(()=>Object.keys(framesReady).length===4);
  const decoded=await page.evaluate(()=>Object.values(framesReady).map(t=>t).sort((a,b)=>a-b));
  const previews=requests.filter(r=>baseline||r.isPoster);
  assert.equal(previews.length,4);
  const elapsed=field=>previews.map(r=>r[field]-start).sort((a,b)=>a-b);
  console.log({baseline,bytes:previews[0].bytes,requests:elapsed("at"),received:elapsed("received"),
    decoded:decoded.map(t=>t-start)});
  assert.deepEqual(errors,[]);
  await page.close();
}

async function gallery(browser){
  const {page,requests,errors}=await fixture(browser,{failPoster:true});
  await page.locator("#news").click();
  await page.waitForFunction(()=>document.querySelectorAll(".album .videoPoster").length===3&&
    document.querySelectorAll(".album video")[3].readyState>=2);
  assert.equal(requests.filter(r=>r.isPoster).length,4);
  await page.waitForFunction(()=>[...document.querySelectorAll(".album video")].some(el=>el.currentTime>.5));
  const preview=page.locator(".album video").nth(await page.evaluate(()=>
    [...document.querySelectorAll(".album video")].findIndex(el=>el.currentTime>.5)));
  assert.equal(await preview.evaluate(el=>el.muted),true);
  await preview.tap();
  const player=page.locator("#canvas video");
  await player.waitFor();
  assert.equal(await player.evaluate(el=>el.muted),false);
  assert.ok(await player.evaluate(el=>el.currentTime)<.5);
  await page.waitForFunction(()=>document.querySelector("#canvas video").currentTime>.1);
  for(const [width,height] of [[390,844],[844,390]]){
    await page.setViewportSize({width,height});
    const sound=page.locator(".videoControls .noteSound");
    const a=await sound.boundingBox(),b=await page.locator("#exitMedia").boundingBox();
    const slider=await page.locator(".videoControls input").boundingBox();
    assert.ok(a.y>b.y+b.height&&a.height>=44&&a.x>=slider.x+slider.width);
    assert.ok(slider.width>=90);
    await sound.tap();
    assert.equal(await player.evaluate(el=>el.muted),width===390);
    assert.ok(await page.locator("#viewer").isVisible());
  }
  await page.locator(".videoControls select").selectOption("1.5");
  assert.equal(await player.evaluate(el=>el.playbackRate),1.5);
  const seek=page.locator(".videoControls input");
  await seek.press("Home");
  assert.ok(await player.evaluate(el=>el.currentTime)<.5);
  await page.setViewportSize({width:1200,height:800});
  const caption=page.locator("#caption a");
  assert.equal(await caption.getAttribute("href"),"https://example.org/");
  for(const action of [caption,page.locator("#saveMedia"),page.locator("#shareMedia")]){
    await action.click({trial:true});
  }
  const fullscreen=page.locator(".videoControls .fullscreen");
  await fullscreen.click();
  await page.waitForFunction(()=>document.fullscreenElement?.id==="canvas");
  await fullscreen.click();
  await page.waitForFunction(()=>!document.fullscreenElement);
  await caption.click({trial:true});
  await page.locator("#exitMedia").tap();
  assert.equal(await page.locator("#viewer").isVisible(),false);
  assert.deepEqual(errors,[]);
  await page.close();
}

async function listening(browser,lock){
  const {page,queue,errors}=await fixture(browser,{delay:lock});
  const open=async source=>{
    await page.locator('[data-cid="'+source+'"]').tap({position:{x:20,y:25}});
    await page.waitForSelector('article[data-source="'+source+'"] .tile.note');
  };
  await open(11);
  await page.waitForFunction(()=>document.querySelector(".note video").currentTime>0);
  assert.equal(await page.locator(".note video").evaluate(el=>el.muted),true);
  await page.locator(".note video").tap();
  const box=page.locator("#listening");
  await page.waitForFunction(()=>document.querySelector("#listening video").currentTime>0);
  assert.equal(await box.locator("video").evaluate(el=>el.muted),false);
  await page.locator("#scroll").evaluate(el=>el.scrollTop=el.scrollHeight);
  await page.waitForSelector("#listening:not(.inline)");
  const rect=await box.boundingBox();
  const header=await page.locator("#bar").boundingBox();
  assert.ok(rect.x>150&&rect.y>=header.y+header.height&&rect.y<=header.y+header.height+16);
  const cdp=await page.context().newCDPSession(page);
  const touch=(type,dx)=>cdp.send("Input.dispatchTouchEvent",{type,
    touchPoints:dx?[1,-1].map(id=>({id:id+1,x:rect.x+rect.width/2+id*dx,y:rect.y+rect.height/2})):[]});
  await touch("touchStart",15);
  await touch("touchMove",22);
  await touch("touchEnd");
  assert.ok((await box.boundingBox()).width>rect.width);
  const first=await box.locator("video").elementHandle();
  await page.setViewportSize({width:844,height:390});
  // setViewportSize can return before the resize event. Measure both elements
  // together on the first animation frame, before Chrome paints the new layout.
  const landscape=await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>{
    const {y,height}=document.querySelector("#listening").getBoundingClientRect();
    resolve({y,height,header:document.querySelector("#bar").getBoundingClientRect().bottom});
  })));
  assert.ok(landscape.y>=landscape.header&&landscape.y<=landscape.header+16);
  assert.ok(landscape.y+landscape.height<390&&landscape.height<220);
  await page.setViewportSize({width:390,height:844});
  await page.locator("#back").tap();
  await open(12);
  assert.equal(await first.evaluate(el=>el.isConnected&&!el.muted&&!el.paused),true);
  await box.locator(".playToggle").tap();
  assert.ok(await first.evaluate(el=>el.paused));
  await page.locator("#back").tap();
  await open(11);
  await page.locator(".note video").evaluate(el=>el.scrollIntoView({block:"center"}));
  await page.waitForSelector("#listening.inline");
  assert.equal(await page.locator(".note video").evaluate(el=>el.paused&&el.muted),true);
  await box.locator(".playToggle").tap();
  await page.locator("#back").tap();
  await open(12);
  assert.ok(await first.evaluate(el=>el.isConnected&&!el.paused));
  await first.evaluate(el=>el.currentTime=el.duration-.1);
  if(lock){
    await page.waitForFunction(()=>document.querySelector("#listening video").ended);
    await page.evaluate(()=>document.documentElement.classList.add("locked"));
    await page.waitForTimeout(600);
    assert.equal(await box.count(),0);
    assert.equal(await first.evaluate(el=>el.paused&&!el.hasAttribute("src")),true);
  }else{
    await page.waitForFunction(()=>document.querySelector("#listening audio")?.currentTime>0);
    await box.locator("audio").evaluate(el=>el.currentTime=el.duration-.1);
    await page.waitForFunction(()=>document.querySelector("#listening video")?.currentTime>0);
    await box.locator("video").evaluate(el=>el.currentTime=el.duration-.1);
    await box.waitFor({state:"detached"});
    assert.deepEqual(queue,["/api/playback/11/5","/api/playback/11/7","/api/playback/11/9"]);
  }
  assert.deepEqual(errors,[]);
  await page.close();
}

async function retryPreview(browser){
  const {page,errors}=await fixture(browser,{failedPreview:true});
  await page.locator('[data-cid="11"]').tap();
  await page.getByRole("button",{name:"Загрузить ещё раз"}).waitFor();
  await page.locator(".note video").first().tap();
  const box=page.locator("#listening");
  await page.waitForFunction(()=>document.querySelector("#listening video")?.currentTime>0);
  await box.locator("video").evaluate(el=>el.currentTime=el.duration-.1);
  await page.waitForFunction(()=>document.querySelector('#listening video[src*="11-7"]')?.currentTime>0);
  await box.locator(".stopListening").tap();
  await box.waitFor({state:"detached"});
  await page.getByRole("button",{name:"Загрузить ещё раз"}).waitFor();
  assert.deepEqual(errors,[]);
  await page.close();
}

(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{
    if(process.argv.includes("--compare"))for(let i=0;i<3;i++)for(const baseline of [true,false])
      await measure(browser,baseline);
    await gallery(browser);
    await listening(browser,false);
    await listening(browser,true);
    await retryPreview(browser);
    console.log("OK");
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
