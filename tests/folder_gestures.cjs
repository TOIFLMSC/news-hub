// Run from the repository root with Playwright and Chrome. All requests use synthetic data.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));

async function check(browser,width,height){
  const horizontal=width<=760;
  const page=await browser.newPage({viewport:{width,height},hasTouch:true,isMobile:true});
  page.setDefaultTimeout(4000);
  const errors=[];
  page.on("pageerror",error=>errors.push(error.message));
  const folders=Object.fromEntries(Array.from({length:26},(_,i)=>[i+1,"Группа "+(i+1)]));
  await page.route("**/*",route=>{
    const path=new URL(route.request().url()).pathname;
    if(["/","/reader.js","/reader.css","/access.js","/access.css","/favicon.svg","/icon-180.png"].includes(path))
      return route.fulfill({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    const json={
      "/session":{session:"mock"},
      "/api/auth":{state:"ready",connection:"Ready",sources:0},
      "/api/chats":{folders,counts:{"3":14},chats:[],total:0}
    }[path]||{};
    return route.fulfill({json});
  });
  const rail=page.locator("#folders");
  const row=id=>rail.locator(`[data-folder="${id}"]`);
  const state=()=>rail.evaluate(node=>({
    order:[...node.children].map(b=>b.dataset.folder),
    active:node.querySelector(".selected")?.dataset.folder,
    saved:localStorage.getItem("hub.folders"),
    scroll:Math.max(node.scrollTop,node.scrollLeft),
    ghost:!!document.querySelector(".folderGhost,.moving")
  }));
  const center=async locator=>{
    const r=await locator.boundingBox();
    return {x:r.x+r.width/2,y:r.y+r.height/2};
  };
  const session=await page.context().newCDPSession(page);
  const touch=(type,...touchPoints)=>session.send("Input.dispatchTouchEvent",{type,touchPoints});
  const offset=(p,n,cross=0)=>({x:p.x+(horizontal?n:cross),y:p.y+(horizontal?cross:n)});
  const button=id=>horizontal?row(id):row(id).locator(".folderIcon");
  await page.goto("http://127.0.0.1:18902/#ticket=mock");
  await row("main").waitFor();
  const original=await state();
  assert.equal(original.active,"main");
  assert.equal(original.saved,null);
  const unchanged=async()=>{
    const current=await state();
    assert.equal(current.ghost,false);
    assert.equal(current.saved,null,"swipe or cancelled drag persisted a folder order");
    assert.deepEqual(current.order,original.order);
    assert.equal(current.active,original.active);
    return current.scroll;
  };
  async function swipe(target,sign,delay){
    const at=await center(target);
    const start=(await state()).scroll;
    await touch("touchStart",at);
    if(delay)await sleep(delay);
    for(let i=1;i<=8;i++){
      await touch("touchMove",offset(at,i*sign*14));
      await sleep(18);
    }
    // Pause before lift to avoid relying on a particular inertial scroll distance.
    await sleep(110);
    await touch("touchEnd");
    await sleep(100);
    const result=await state();
    console.log({width,sign,delay,scroll:Math.round(result.scroll-start),saved:!!result.saved});
    assert.ok((start-result.scroll)*sign>40,"finger movement must scroll the folder rail");
    await unchanged();
  }
  await swipe(button(horizontal?"1":"3"),-1,0);
  await swipe(horizontal?row("1"):row("3").locator("span").last(),1,0);
  await swipe(horizontal?row("1"):row("3").locator(".folderCount"),-1,300);
  await swipe(button(horizontal?"1":"3"),1,0);

  const at=await center(button("main"));
  // Cross the insertion midpoint, even when Chrome rounds fractional coordinates.
  const to=offset(await center(button("1")),12);
  await touch("touchStart",at);
  await touch("touchMove",offset(at,6,7));
  await sleep(525);
  assert.equal((await state()).ghost,false,"diagonal motion must cancel the hold");
  await touch("touchEnd");
  await sleep(70);
  await unchanged();
  await touch("touchStart",await center(button("1")));
  await sleep(525);
  assert.ok((await state()).ghost,"stationary hold should lift the folder");
  await touch("touchEnd");
  await sleep(55);
  await unchanged();
  await touch("touchStart",at);
  await sleep(525);
  await touch("touchMove",to);
  await sleep(90);
  assert.notDeepEqual((await state()).order,original.order);
  await touch("touchCancel");
  await sleep(70);
  await unchanged();

  await touch("touchStart",at);
  await sleep(525);
  await touch("touchMove",to);
  await sleep(90);
  await touch("touchStart",to,offset(at,0,40));
  await sleep(65);
  await unchanged();
  await touch("touchEnd");
  await sleep(65);
  await unchanged();

  await touch("touchStart",at);
  await touch("touchMove",offset(at,2,2));
  await sleep(525);
  await touch("touchMove",to);
  await sleep(90);
  await touch("touchEnd");
  await sleep(50);
  const moved=await state();
  assert.deepEqual(moved.order.slice(0,3),["active","1","main"]);
  assert.deepEqual(JSON.parse(moved.saved),moved.order);
  assert.equal(moved.active,"main");
  assert.equal(moved.ghost,false);
  await row("1").tap();
  await page.waitForSelector('#folders [data-folder="1"].selected');
  await page.reload();
  await row("main").waitFor();
  assert.deepEqual((await state()).order,moved.order);
  await row("main").press(horizontal?"Alt+ArrowLeft":"Alt+ArrowUp");
  assert.deepEqual((await state()).order,original.order);
  const a=await center(horizontal?row("main"):row("main").locator("span").last());
  const b=offset(await center(button("1")),12);
  await page.mouse.move(a.x,a.y);
  await page.mouse.down();
  await page.mouse.move(b.x,b.y,{steps:6});
  await sleep(70);
  await page.mouse.up();
  assert.deepEqual((await state()).order,moved.order);
  if(width===820){
    // Release beyond the last rendered position, before another animation frame.
    const from=await center(button("main")),end=offset(await center(button("3")),12);
    await page.mouse.move(from.x,from.y);
    await page.mouse.down();
    await page.mouse.move(from.x,from.y+12);
    await session.send("Input.dispatchMouseEvent",{type:"mouseReleased",...end,button:"left",clickCount:1});
    const dropped=await state();
    assert.deepEqual(dropped.order.slice(0,5),["active","1","2","3","main"]);
    assert.deepEqual(JSON.parse(dropped.saved),dropped.order);
  }
  assert.deepEqual(errors,[]);
  await page.close();
  console.log("OK",width,height);
}

(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{
    for(const [w,h] of [[820,1024],[390,844],[1180,820],[760,650],[761,650]])await check(browser,w,h);
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
