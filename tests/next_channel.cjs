// Synthetic Telegram responses only. Run with Playwright and Chrome from the repo root.
const {chromium}=require("playwright"),assert=require("node:assert/strict");
const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));

async function check(browser,width,reduced=false){
  const mobile=width<1000;
  const page=await browser.newPage({viewport:{width,height:800},hasTouch:mobile,isMobile:mobile,
    reducedMotion:reduced?"reduce":"no-preference"});
  page.setDefaultTimeout(4500);
  const errors=[],opens=[],views=[],after=[];
  let extensions=0;
  page.on("pageerror",e=>errors.push(e.message));
  const channel=(id,date)=>({id,name:"Канал "+id,avatar:"face",channel:true,unread:6,date,lastMid:"20"});
  const a=channel("10",300),b=channel("11",200),c=channel("12",100);
  b.name+=" · Новости и заметки из самых дальних уголков планеты";
  const group={id:"13",name:"Группа",group:true,unread:9,date:400};
  let nextChannels=[a,b,c],readRevision=1,latest={},changed={},available=false,rejectRead;
  const readResult=new Promise(resolve=>{rejectRead=resolve});
  const messages=(source,from,to)=>Array.from({length:to-from+1},(_,i)=>({
    mid:String(from+i),source,kind:"messageText",body:"Новости ".repeat(20),published:1700000000+i
  }));
  await page.route("**/*",async route=>{
    const url=new URL(route.request().url()),path=url.pathname,id=path.split("/")[3];
    const send=options=>route.fulfill(options).catch(()=>{});
    if(["/","/reader.js","/reader.css","/access.js","/access.css","/favicon.svg","/icon-180.png"].includes(path))
      return send({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    if(path.startsWith("/media/"))return send({path:"news_hub/web/icon-180.png"});
    let json={};
    if(path==="/session")json={session:"test"};
    if(path==="/api/auth")json={state:"ready",connection:"Ready",sources:0};
    if(path==="/api/chats"){
      if(url.searchParams.get("folder")==="unread"){
        extensions++;
        if(extensions===1)return send({status:503,json:{}});
        json={nextChannels,readRevision};
      }else json={chats:[a,c,group],nextChannels:nextChannels.slice(0,8),readRevision,counts:{main:2},folders:{},total:0};
    }
    if(path==="/api/unread"){
      await wait(45);
      json=Number(url.searchParams.get("after"))===readRevision?{readRevision,changed:{}}:
        {readRevision,changed,latest,nextChannels:nextChannels.slice(0,8),counts:{main:2}};
    }
    if(path.startsWith("/api/open/")||path.startsWith("/api/preview/")){
      if(path.startsWith("/api/open/")&&id!=="0")opens.push(id);
      json={boundary:"14",unread:6,messages:messages(id,id==="11"||Number(id)>13?20:1,id==="10"?14:20)};
    }
    if(path.startsWith("/api/history/")){
      const from=Number(url.searchParams.get("anchor"));
      json={messages:[]};
      if(url.searchParams.get("direction")==="after"){
        after.push([id,from]);
        if(id==="10"&&available&&from<Number(a.lastMid))json.messages=messages(id,from+1,Number(a.lastMid));
      }
    }
    if(path==="/api/compose")json={stamp:"test"};
    if(path.startsWith("/api/sponsors/"))json={ads:[]};
    if(path.startsWith("/api/visible/")){
      views.push(id);
      if(id==="11"&&width===390){
        await readResult;
        return send({status:409,json:{}});
      }
    }
    return send({json});
  });
  const sc=page.locator("#scroll"),button=page.locator("#nextChannel"),pull=page.locator("#channelPull");
  const bottom=async()=>{await sc.evaluate(s=>s.scrollTop=s.scrollHeight);await wait(230)};
  const geometry=()=>page.evaluate(()=>{
    const sc=document.querySelector("#scroll"),post=document.querySelector("article:last-child");
    const p=document.querySelector("#channelPull"),box=p.getBoundingClientRect(),area=sc.getBoundingClientRect();
    const last=post.getBoundingClientRect();
    return {realScroll:[sc.scrollTop,sc.scrollHeight,sc.clientHeight],offset:last.bottom-area.bottom,
      gap:box.top-last.bottom,top:box.top,post: last.bottom,left:box.left,width:box.width,
      bottom:box.bottom,composer:document.querySelector("#composer").getBoundingClientRect().top,
      progress:Number(getComputedStyle(p).getPropertyValue("--progress"))};
  });
  await page.goto("http://127.0.0.1:18902/#ticket=test");
  await page.locator('[data-cid="10"]').click();
  await page.locator("#composer").waitFor();
  await page.locator('article[data-mid="14"]').waitFor({state:"attached"});
  const area=await sc.boundingBox(),x=Math.round(area.x+area.width/2),y=Math.round(area.y+area.height*.75);
  const cdp=await page.context().newCDPSession(page);
  const touch=(type,d=0)=>cdp.send("Input.dispatchTouchEvent",{
    type:"touch"+type,touchPoints:["End","Cancel"].includes(type)?[]:[{x,y:y-d}]
  });
  const move=async d=>{await touch("Move",d);await wait(45)};
  const swipe=async()=>{await touch("Start");await move(26);await move(104)};
  const wheel=async delta=>{await page.mouse.wheel(0,delta);await wait(45)};
  try{
    await bottom();
    assert.equal(after.length,1,"the stale lastMid must not cause a busy loop");
    assert.equal(await button.isVisible(),false);
    if(mobile){await swipe();await touch("End")}else{await page.mouse.move(x,y);await wheel(200)}
    await wait(240);
    assert.deepEqual(opens,["10"]);
    available=true;a.lastMid="21";latest={"10":{lastMid:"21"}};changed={"10":7};readRevision++;
    await page.locator('article[data-mid="21"]').waitFor({state:"attached"});
    await bottom();
    await button.waitFor();
    await button.locator("img.loaded").waitFor();
    assert.equal(await button.locator("b").innerText(),b.name);
    assert.ok((await button.getAttribute("title")).includes(b.name));
    assert.equal(await button.getAttribute("title"),await button.getAttribute("aria-label"));
    await button.locator(".avatar").evaluate(el=>window.firstAvatar=el);
    changed={};latest={};readRevision++;
    await wait(220);
    assert.ok(await button.locator(".avatar").evaluate(el=>window.firstAvatar===el));
    const br=await button.boundingBox(),point={x:br.x+br.width/2,y:br.y+br.height/2};
    if(mobile)await cdp.send("Input.dispatchTouchEvent",{type:"touchStart",touchPoints:[point]});
    else{await page.mouse.move(point.x,point.y);await page.mouse.down()}
    nextChannels=[a,c];readRevision++;
    await page.waitForFunction(()=>document.querySelector("#nextChannel").ariaLabel.includes("12"));
    if(mobile)await touch("End");else await page.mouse.up();
    await wait(200);
    assert.deepEqual(opens,["10"],"a changed target cannot be opened on button release");
    nextChannels=[a,b,c];readRevision++;
    await page.waitForFunction(()=>document.querySelector("#nextChannel").ariaLabel.includes("11"));
    if(!mobile)await page.mouse.move(x,y);
    await sc.evaluate(s=>s.scrollTop=0);
    if(mobile){await swipe();await touch("End")}else{
      await wheel(3800);for(const delta of [290,150,60,25])await wheel(delta);
    }
    await wait(260);
    assert.deepEqual(opens,["10"],"no jump from ordinary scrolling or inertia");
    await bottom();
    const rest=await geometry();
    if(mobile){
      await touch("Start");await move(45);
      await pull.locator("img.loaded").waitFor();
      const progress=await geometry();
      await move(104);
      await page.locator("#channelPull.ready").waitFor();
      const ready=await geometry();
      assert.equal(progress.progress,.5);assert.equal(ready.progress,1);
      assert.equal(progress.left,ready.left);assert.equal(progress.width,ready.width);
      for(const g of [progress,ready]){
        assert.deepEqual(g.realScroll,rest.realScroll);
        assert.equal(g.offset,rest.offset);
        assert.ok(g.post<rest.post&&g.gap>=8&&g.bottom<=g.composer);
      }
      assert.equal(await pull.locator("b").innerText(),b.name);
      assert.ok(!views.includes(b.id)&&!opens.includes(b.id));
      await move(40);await touch("End");
      for(let i=0;i<5;i++){
        const g=await geometry();
        assert.ok(g.gap>=8);assert.deepEqual(g.realScroll,rest.realScroll);
        await wait(50);
      }
      await wait(100);
      assert.equal((await geometry()).post,rest.post);
      assert.deepEqual(opens,["10"]);
      await swipe();await touch("Cancel");await wait(300);
      assert.deepEqual(opens,["10"]);
      await swipe();
      nextChannels=[a,c];latest={};changed={"11":6};readRevision++;
      await page.waitForFunction(()=>document.querySelector("#nextChannel").ariaLabel.includes("12"));
      await touch("End");await wait(300);
      assert.deepEqual(opens,["10"],"a channel moved to the archive cancels the pull");
      nextChannels=[a,b,c];readRevision++;
      await page.waitForFunction(()=>document.querySelector("#nextChannel").ariaLabel.includes("11"));
      await swipe();
      a.lastMid="22";latest={"10":{lastMid:"22"}};changed={"10":8};readRevision++;
      await page.locator('article[data-mid="22"]').waitFor({state:"attached"});
      await touch("End");await wait(300);
      assert.deepEqual(opens,["10"],"a new post in the current channel cancels the pull");
      await bottom();await swipe();await touch("End");
    }else{
      await wheel(50);await wheel(55);
      assert.ok(await page.locator("#channelPull.ready").isVisible());
      assert.ok((await geometry()).gap>=8);
    }
    await page.locator('article[data-source="11"]').waitFor();
    assert.deepEqual(opens,["10","11"]);
    await button.waitFor();
    assert.equal(await pull.isVisible(),false);
    assert.ok((await geometry()).gap>=8,"no leftover preview on the newly opened short channel");
    await button.focus();await page.keyboard.press("Enter");
    await page.locator('article[data-source="12"]').first().waitFor();
    await bottom();
    assert.deepEqual(opens,["10","11","12"]);
    assert.equal(await button.isVisible(),false,"delayed read acknowledgements cannot create a loop");
    if(width===390){
      assert.ok(views.includes("11"));
      rejectRead();
      await button.waitFor();
      assert.equal(await button.locator("b").innerText(),b.name);
    }
    if(!mobile){
      nextChannels=[a,b,c,...Array.from({length:6},(_,i)=>channel(String(14+i),90-i))];
      readRevision++;
      for(const next of nextChannels.slice(3)){
        await button.waitFor();
        assert.equal(await button.locator("b").innerText(),next.name);
        await button.click();
        await page.locator('article[data-source="'+next.id+'"]').waitFor();
      }
      await wait(180);
      assert.equal(extensions,2,"a transient 503 needs exactly one retry at the same revision");
      assert.equal(await button.isVisible(),false);
      assert.deepEqual(opens,nextChannels.map(row=>row.id));
    }
    if(width<=760)await page.locator("#back").click();
    await page.locator('[data-cid="13"]').click();
    await page.locator('article[data-source="13"]').first().waitFor();
    await bottom();
    assert.equal(await button.isVisible(),false);
    await page.locator("#news").click();await wait(120);
    assert.equal(await button.isVisible(),false);
    assert.deepEqual(errors,[]);
    console.log({width,reduced,opens});
  }finally{await page.close()}
}
(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{for(const width of [390,820,1366])await check(browser,width,width===820)}
  finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
